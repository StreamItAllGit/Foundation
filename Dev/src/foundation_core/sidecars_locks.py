# @module: foundation_core.sidecars_locks
# @purpose: .hklock sentinel interop delegating verification, guarded reclamation, and atomic acquisition to
#           PidSentinelLock, plus temporary/partial filename filtering.
# @depends-on: contextlib, os, pathlib, socket, threading, typing, ._lock_guard, .locks
# @exports: DirectoryHkLock, has_active_foreign_lock_in_directory, is_active_foreign_hklock,
#           is_temporary_or_partial_filename, release_directory_hklock, try_acquire_directory_hklock

from __future__ import annotations

import os
import socket
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any, Self

from ._lock_guard import stale_reclaim_guard
from .locks import PidSentinelLock, _non_empty_str, _parse_pid, reclaim_stale_lock

_DEFAULT_STALE_MAX_AGE_SECONDS: float = 5400.0
_MAX_TRACKED_SENTINELS: int = 256
_ACQUIRED_SENTINELS_LOCK: threading.Lock = threading.Lock()
_ACQUIRED_SENTINELS: dict[Path, PidSentinelLock] = {}


def _canonical_lock_path(lock_path: str | Path) -> Path:
    candidate = Path(lock_path)
    return candidate.parent.resolve() / candidate.name


def _path_is_missing(path: Path) -> bool:
    try:
        return not os.path.lexists(path)
    except OSError:
        return False


def _is_local_self_pid(envelope: dict[str, Any] | None) -> bool:
    if envelope is None:
        return False

    host_name = _non_empty_str(envelope.get("hostName"))
    if host_name is None or host_name.lower() != socket.gethostname().lower():
        return False

    return _parse_pid(envelope.get("pid")) == os.getpid()


def _register_acquired_sentinel(sentinel: PidSentinelLock) -> None:
    canonical_path = _canonical_lock_path(sentinel.lock_path)
    with _ACQUIRED_SENTINELS_LOCK:
        if len(_ACQUIRED_SENTINELS) >= _MAX_TRACKED_SENTINELS:
            stale_keys = [tracked_path for tracked_path in _ACQUIRED_SENTINELS if _path_is_missing(tracked_path)]
            for stale_key in stale_keys:
                _ACQUIRED_SENTINELS.pop(stale_key, None)

        _ACQUIRED_SENTINELS[canonical_path] = sentinel


def is_temporary_or_partial_filename(file_name_or_path: str | Path | None) -> bool:
    if not file_name_or_path:
        return False

    file_name = Path(file_name_or_path).name
    lower_name = file_name.lower()
    return (
        lower_name.endswith((".hklock", ".stale_guard", ".part", ".tmp", ".crdownload"))
        or ".partial_" in lower_name
        or file_name.startswith("~$")
    )


def is_active_foreign_hklock(
    lock_path: str | Path,
    *,
    stale_max_age_seconds: float = _DEFAULT_STALE_MAX_AGE_SECONDS,
) -> tuple[bool, str, dict[str, Any] | None]:
    path = Path(lock_path)
    active, envelope = PidSentinelLock.inspect_lock(
        path,
        fail_closed_on_corrupt=True,
        stale_max_age_seconds=stale_max_age_seconds,
        ignore_self=True,
    )
    if not active:
        return (False, "", envelope)

    if envelope is None:
        return (True, f"Active .hklock sentinel '{path.name}' present.", None)

    host_name = _non_empty_str(envelope.get("hostName"))
    if host_name is None:
        return (True, f"Active .hklock sentinel '{path.name}' present.", envelope)

    process_id = _parse_pid(envelope.get("pid"))
    if process_id is not None:
        return (True, f"Active directory lock held by {host_name} (PID {process_id}).", envelope)

    return (True, f"Active .hklock sentinel '{path.name}' present.", envelope)


def _iter_lock_check_dirs(directory_path: Path) -> list[Path]:
    resolved_directory = directory_path.resolve()
    directories = [resolved_directory]
    parent_directory = resolved_directory.parent
    if parent_directory != resolved_directory and parent_directory.exists():
        directories.append(parent_directory)

    return directories


def has_active_foreign_lock_in_directory(
    directory_path: str | Path | None,
    *,
    honor_hk_locks: bool = True,
) -> tuple[bool, str, dict[str, Any] | None]:
    if not honor_hk_locks or not directory_path:
        return (False, "", None)

    root_directory = Path(directory_path).resolve()
    if not root_directory.is_dir():
        return (False, "", None)

    for search_directory in _iter_lock_check_dirs(root_directory):
        with suppress(OSError):
            for lock_file in search_directory.glob("*.hklock"):
                active, reason, envelope = is_active_foreign_hklock(lock_file)
                if active:
                    return (True, reason, envelope)

    return (False, "", None)


def _find_blocking_foreign_lock(root_directory: Path, self_lock_path: Path | None = None) -> tuple[bool, str]:
    canonical_self_lock = _canonical_lock_path(self_lock_path) if self_lock_path is not None else None
    for search_directory in _iter_lock_check_dirs(root_directory):
        with suppress(OSError):
            for existing_lock in search_directory.glob("*.hklock"):
                if canonical_self_lock is not None and _canonical_lock_path(existing_lock) == canonical_self_lock:
                    continue

                active, reason, _ = is_active_foreign_hklock(existing_lock)
                if active:
                    return (True, reason)

                if reclaim_stale_lock(
                    existing_lock,
                    fail_closed_on_corrupt=True,
                    stale_max_age_seconds=_DEFAULT_STALE_MAX_AGE_SECONDS,
                    ignore_self=False,
                ):
                    continue

                active_retry, reason_retry, _ = is_active_foreign_hklock(existing_lock)
                if active_retry:
                    return (True, reason_retry)

                if _path_is_missing(existing_lock):
                    continue

                held_including_self, envelope = PidSentinelLock.inspect_lock(
                    existing_lock,
                    fail_closed_on_corrupt=True,
                    stale_max_age_seconds=_DEFAULT_STALE_MAX_AGE_SECONDS,
                    ignore_self=False,
                )
                if held_including_self and _is_local_self_pid(envelope):
                    continue

                return (True, f"Unable to reclaim lock sentinel '{existing_lock.name}'.")

    return (False, "")


def try_acquire_directory_hklock(
    directory_path: str | Path,
    app_slug: str,
    *,
    honor_hk_locks: bool = True,
    lease_seconds: float = 300.0,
    operation: str = "sidecar-mutation",
) -> tuple[bool, Path | None, str | None]:
    if not honor_hk_locks or not directory_path:
        return (True, None, None)

    root_directory = Path(directory_path).resolve()
    if not root_directory.is_dir():
        return (True, None, None)

    blocked_before, reason_before = _find_blocking_foreign_lock(root_directory)
    if blocked_before:
        return (False, None, reason_before)

    clean_slug = (app_slug or "app").strip().lower() or "app"
    lock_filename = f".{clean_slug}_{os.getpid()}.hklock"
    sentinel = PidSentinelLock(
        root_directory,
        app_id=clean_slug,
        operation=operation,
        lock_filename=lock_filename,
        lease_seconds=lease_seconds,
        lock_type="directory-mutation",
    )
    if not sentinel.acquire():
        return (False, None, f"Contention acquiring '{lock_filename}' in '{root_directory}'.")

    try:
        blocked_after, reason_after = _find_blocking_foreign_lock(root_directory, self_lock_path=sentinel.lock_path)
    except BaseException:
        sentinel.release()
        raise

    if blocked_after:
        sentinel.release()
        return (False, None, reason_after)

    _register_acquired_sentinel(sentinel)
    return (True, sentinel.lock_path, None)


def release_directory_hklock(
    lock_path: str | Path | None,
    *,
    require_self_owner: bool = False,
) -> None:
    if lock_path is None:
        return

    target_path = Path(lock_path)
    if not target_path.name or target_path.name in (".", ".."):
        return

    canonical_path = _canonical_lock_path(target_path)
    with _ACQUIRED_SENTINELS_LOCK:
        registered_sentinel = _ACQUIRED_SENTINELS.pop(canonical_path, None)

    if require_self_owner:
        if registered_sentinel is not None:
            registered_sentinel.release()
        return

    for _ in range(3):
        with stale_reclaim_guard(target_path) as guard_acquired:
            if not guard_acquired:
                continue

            with suppress(OSError):
                target_path.unlink(missing_ok=True)
            break


class DirectoryHkLock:
    def __init__(self, directory_path: str | Path, app_slug: str, *, honor_hk_locks: bool = True) -> None:
        self.directory_path = Path(directory_path)
        self.app_slug = app_slug
        self.honor_hk_locks = honor_hk_locks
        self.lock_path: Path | None = None

    def __enter__(self) -> Self:
        acquired, lock_path, reason = try_acquire_directory_hklock(
            self.directory_path,
            self.app_slug,
            honor_hk_locks=self.honor_hk_locks,
        )
        if not acquired:
            raise RuntimeError(reason or f"Directory '{self.directory_path}' is locked.")

        self.lock_path = lock_path
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        release_directory_hklock(self.lock_path, require_self_owner=True)
        self.lock_path = None
