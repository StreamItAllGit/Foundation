# @module: foundation_core._lock_guard
# @purpose: Cross-process OS lock guard and rename-aside stale-lock reclamation helper.
# @depends-on: collections.abc, contextlib, errno, fcntl/msvcrt, os, pathlib, time, typing
# @exports: stale_reclaim_guard, reclaim_stale_unlocked, reclaim_stale_lock

from __future__ import annotations

import errno
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt as _msvcrt
else:
    import fcntl as _fcntl

_GUARD_OPEN_FLAGS: int = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_RETRYABLE_NT_ERRNOS: frozenset[int] = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK})
_RETRYABLE_POSIX_ERRNOS: frozenset[int] = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK})
_RETRYABLE_WINERRORS: frozenset[int] = frozenset({5, 32, 33})
_EOPNOTSUPP: int | None = getattr(errno, "EOPNOTSUPP", None)
_LINK_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code for code in (errno.EPERM, errno.ENOSYS, _EOPNOTSUPP) if code is not None
)


def _is_retryable_os_error(exc: OSError) -> bool:
    if isinstance(exc, BlockingIOError):
        return True

    if os.name == "nt":
        return getattr(exc, "winerror", None) in _RETRYABLE_WINERRORS or exc.errno in _RETRYABLE_NT_ERRNOS

    return exc.errno in _RETRYABLE_POSIX_ERRNOS


def _guard_lock_op(fd: int, lock: bool) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_NBLCK if lock else _msvcrt.LK_UNLCK, 1)
        return

    _fcntl.flock(fd, (_fcntl.LOCK_EX | _fcntl.LOCK_NB) if lock else _fcntl.LOCK_UN)


def _close_guard_handle(fh: Any, locked: bool) -> None:
    if locked:
        with suppress(OSError):
            _guard_lock_op(fh.fileno(), False)

    with suppress(OSError):
        fh.close()


def _verify_posix_guard_identity(fd: int, guard_path: Path) -> None:
    if os.name == "nt":
        return

    try:
        fd_st = os.fstat(fd)
        path_st = os.lstat(guard_path)
    except FileNotFoundError as exc:
        raise BlockingIOError("Guard file was unlinked during acquisition.") from exc

    if fd_st.st_ino != path_st.st_ino or fd_st.st_dev != path_st.st_dev:
        raise BlockingIOError("Guard file was replaced during acquisition.")


@contextmanager
def stale_reclaim_guard(lock_path: Path, timeout_seconds: float = 2.0) -> Iterator[bool]:
    guard_path = lock_path.with_name(f"{lock_path.name}.stale_guard")
    deadline = time.monotonic() + max(0.1, timeout_seconds)
    fh: Any = None
    locked = False
    try:
        try:
            guard_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            yield False
            return

        while True:
            cand: Any = None
            try:
                fd = os.open(guard_path, _GUARD_OPEN_FLAGS, 0o600)
                try:
                    cand = os.fdopen(fd, "r+b", buffering=0)
                except Exception:
                    os.close(fd)
                    raise

                _guard_lock_op(cand.fileno(), True)
                locked = True
                _verify_posix_guard_identity(cand.fileno(), guard_path)
                fh = cand
                break
            except OSError as exc:
                if cand is not None:
                    _close_guard_handle(cand, locked)
                    locked = False

                if isinstance(exc, FileNotFoundError) and not guard_path.parent.exists():
                    with suppress(OSError):
                        guard_path.parent.mkdir(parents=True, exist_ok=True)
                elif not _is_retryable_os_error(exc):
                    yield False
                    return

                if time.monotonic() >= deadline:
                    yield False
                    return

                time.sleep(0.005)
            except BaseException:
                if cand is not None:
                    _close_guard_handle(cand, locked)
                    locked = False

                raise

        yield True
    finally:
        if fh is not None:
            _close_guard_handle(fh, locked)
            # POSIX flock locks inodes (unlinking breaks mutual exclusion); NT locks stay pinned via share flags.
            if os.name == "nt":
                with suppress(OSError):
                    guard_path.unlink(missing_ok=True)


def _copy_create_exclusive(src: Path, dst: Path) -> None:
    if os.path.islink(src):
        raise OSError(errno.ELOOP, "Refusing to copy symlink lock tombstone.")

    data = src.read_bytes()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(dst, flags, 0o600)
    try:
        fh = os.fdopen(fd, "wb")
    except Exception:
        os.close(fd)
        raise

    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        with suppress(OSError):
            dst.unlink(missing_ok=True)
        raise


def _restore_lock_nondestructive(tombstone: Path, lock_path: Path) -> bool:
    delay = 0.005
    for idx in range(5):
        try:
            if os.name == "nt":
                os.rename(tombstone, lock_path)
            else:
                os.link(tombstone, lock_path)
                with suppress(OSError):
                    tombstone.unlink(missing_ok=True)
            return True
        except FileExistsError:
            with suppress(OSError):
                tombstone.unlink(missing_ok=True)
            return True
        except OSError as exc:
            if os.name != "nt" and exc.errno in _LINK_UNSUPPORTED_ERRNOS:
                try:
                    _copy_create_exclusive(tombstone, lock_path)
                except FileExistsError:
                    pass
                except OSError:
                    return False

                with suppress(OSError):
                    tombstone.unlink(missing_ok=True)
                return True

            if not _is_retryable_os_error(exc) or idx == 4:
                return False

            time.sleep(delay)
            delay *= 2

    return False


def reclaim_stale_unlocked(
    lock_path: Path,
    inspect_fn: Callable[..., tuple[bool, Any]],
    *,
    fail_closed_on_corrupt: bool = False,
    stale_max_age_seconds: float | None = None,
    ignore_self: bool = False,
) -> bool:
    if not os.path.lexists(lock_path):
        return True

    held, _ = inspect_fn(
        lock_path,
        fail_closed_on_corrupt=fail_closed_on_corrupt,
        stale_max_age_seconds=stale_max_age_seconds,
        ignore_self=ignore_self,
    )
    if held:
        return False

    tombstone = lock_path.with_name(f"{lock_path.name}.stale.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        os.rename(lock_path, tombstone)
    except FileNotFoundError:
        return True
    except OSError:
        return False

    try:
        held_after, _ = inspect_fn(
            tombstone,
            fail_closed_on_corrupt=fail_closed_on_corrupt,
            stale_max_age_seconds=stale_max_age_seconds,
            ignore_self=ignore_self,
        )
    except BaseException:
        _restore_lock_nondestructive(tombstone, lock_path)
        raise

    if held_after:
        _restore_lock_nondestructive(tombstone, lock_path)
        return False

    with suppress(OSError):
        tombstone.unlink(missing_ok=True)

    return True


def reclaim_stale_lock(
    lock_path: str | Path,
    inspect_fn: Callable[..., tuple[bool, Any]],
    *,
    fail_closed_on_corrupt: bool = False,
    stale_max_age_seconds: float | None = None,
    ignore_self: bool = False,
    timeout_seconds: float = 2.0,
) -> bool:
    path = Path(lock_path)
    with stale_reclaim_guard(path, timeout_seconds=timeout_seconds) as acquired:
        if not acquired:
            return False

        return reclaim_stale_unlocked(
            path,
            inspect_fn,
            fail_closed_on_corrupt=fail_closed_on_corrupt,
            stale_max_age_seconds=stale_max_age_seconds,
            ignore_self=ignore_self,
        )
