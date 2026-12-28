# @module: foundation_core._io
# @purpose: Shared internal atomic file I/O, JSON parsing, and env helpers.
# @depends-on: collections.abc, contextlib, json, os, pathlib, shutil, stat, time, typing
# @exports: TRUTHY_VALUES, lookup_env_ci, try_read_json_dict, atomic_write_bytes, atomic_write_text, atomic_write_json

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import IO, Any

TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_TEMP_OPEN_FLAGS: int = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_READ_NOFOLLOW_FLAGS: int = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def lookup_env_ci(env: Mapping[str, str | None], key: str) -> str | None:
    upper = key.upper()
    return next(
        (v.strip() for k, v in env.items() if k.upper() == upper and isinstance(v, str) and v.strip()),
        None,
    )


def try_read_json_dict(path: Path, *, encoding: str = "utf-8-sig") -> dict[str, Any] | None:
    with suppress(OSError, ValueError, TypeError):
        parsed = json.loads(path.read_text(encoding=encoding))
        return parsed if isinstance(parsed, dict) else None

    return None


def _open_temp_sibling(path: Path, *, mode: int) -> tuple[Path, int]:
    for _ in range(8):
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        try:
            return tmp, os.open(tmp, _TEMP_OPEN_FLAGS, mode)
        except FileExistsError:
            continue

    raise FileExistsError(f"Unable to allocate unique temp file beside '{path}'.")


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    delay = 0.005
    for idx in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            winerr = getattr(exc, "winerror", None)
            if os.name != "nt" or winerr not in (5, 32) or idx == attempts - 1:
                raise

            time.sleep(delay)
            delay *= 2


def _fsync_dir_best_effort(directory: Path) -> None:
    if os.name == "nt":
        return

    with suppress(OSError):
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _write_temp_and_replace(dst: Path, write_fn: Callable[[IO[bytes]], None], *, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    open_mode = 0o666 if mode is None else mode
    if mode is None and os.name != "nt":
        with suppress(OSError):
            st = os.lstat(dst)
            if stat.S_ISREG(st.st_mode):
                open_mode = stat.S_IMODE(st.st_mode)

    tmp, fd = _open_temp_sibling(dst, mode=open_mode)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise

        with fh:
            write_fn(fh)
            fh.flush()
            os.fsync(fh.fileno())

        _replace_with_retry(tmp, dst)
        _fsync_dir_best_effort(dst.parent)
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def _backup_regular_file_best_effort(src: Path, backup_path: Path, *, mode: int | None = None) -> None:
    with suppress(OSError):
        src_fd = os.open(src, _READ_NOFOLLOW_FLAGS)
        try:
            if not stat.S_ISREG(os.fstat(src_fd).st_mode):
                os.close(src_fd)
                return

            src_fh = os.fdopen(src_fd, "rb")
        except Exception:
            os.close(src_fd)
            raise

        with src_fh:
            _write_temp_and_replace(backup_path, lambda dst_fh: shutil.copyfileobj(src_fh, dst_fh), mode=mode)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    backup_path: Path | None = None,
    mode: int | None = None,
) -> None:
    if backup_path is not None:
        _backup_regular_file_best_effort(path, backup_path, mode=mode)

    _write_temp_and_replace(path, lambda fh: fh.write(data), mode=mode)


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    backup_path: Path | None = None,
    mode: int | None = None,
) -> None:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    atomic_write_bytes(path, normalized.encode(encoding), backup_path=backup_path, mode=mode)


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    ensure_ascii: bool = False,
    backup_path: Path | None = None,
    mode: int | None = None,
) -> None:
    text = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii) + "\n"
    atomic_write_text(path, text, backup_path=backup_path, mode=mode)
