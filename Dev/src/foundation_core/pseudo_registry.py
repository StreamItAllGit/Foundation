# @module: foundation_core.pseudo_registry
# @purpose: Cross-process atomic JSON pseudo-registry (HKCU/HKLM/HKCR) with PID-safe lock envelopes and OS locks.
# @depends-on: collections.abc, contextlib, datetime, enum, errno, fcntl/msvcrt, json, math, os, pathlib, re, socket,
#              stat, threading, time, typing, ._io, ._lock_guard, .locks, .sandbox_seam
# @exports: REGISTRY_HIVE_SCHEMA_URI, REGISTRY_HIVE_SCHEMA_VERSION, JsonHivePlatformRegistry, PlatformRegistryHive,
#           PlatformRegistryValueKind

from __future__ import annotations

import errno
import json
import math
import os
import re
import socket
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from ._io import atomic_write_json
from ._lock_guard import _is_retryable_os_error, _verify_posix_guard_identity
from .locks import PidSentinelLock, _non_empty_str, _parse_pid, build_lock_envelope, utc_iso_ms
from .sandbox_seam import SandboxResolution, resolve_sandbox_environment

if os.name == "nt":
    import msvcrt as _msvcrt
else:
    import fcntl as _fcntl

REGISTRY_HIVE_SCHEMA_URI: str = "https://schemas.local/registry-hive.v1.json"
REGISTRY_HIVE_SCHEMA_VERSION: int = 1
_VALID_HIVES: tuple[str, ...] = ("HKCU", "HKLM", "HKCR")
_SPLIT_SEPARATOR_RE = re.compile(r"[\\/]+")
_INPROC_GUARD = threading.Lock()
_INPROC_LOCKS: dict[Path, threading.Lock] = {}
_NOFOLLOW_BINARY: int = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_LOCK_OPEN_FLAGS: int = os.O_RDWR | os.O_CREAT | _NOFOLLOW_BINARY
_READ_NOFOLLOW_FLAGS: int = os.O_RDONLY | _NOFOLLOW_BINARY
_MAX_HIVE_BYTES: int = 64 * 1024 * 1024
_DWORD_MIN, _DWORD_MAX = -0x80000000, 0xFFFFFFFF
_QWORD_MIN, _QWORD_MAX = -0x8000000000000000, 0xFFFFFFFFFFFFFFFF


class PlatformRegistryHive(StrEnum):
    CURRENT_USER, LOCAL_MACHINE, CLASSES_ROOT = "HKCU", "HKLM", "HKCR"


class PlatformRegistryValueKind(StrEnum):
    STRING, EXPAND_STRING, MULTI_STRING = "REG_SZ", "REG_EXPAND_SZ", "REG_MULTI_SZ"
    DWORD, QWORD, BINARY = "REG_DWORD", "REG_QWORD", "REG_BINARY"


_HIVE_MAP: dict[str, str] = {
    "HKCU": "HKCU",
    "HKEYCURRENTUSER": "HKCU",
    "CURRENTUSER": "HKCU",
    "HKLM": "HKLM",
    "HKEYLOCALMACHINE": "HKLM",
    "LOCALMACHINE": "HKLM",
    "HKCR": "HKCR",
    "HKEYCLASSESROOT": "HKCR",
    "CLASSESROOT": "HKCR",
}
_KIND_MAP: dict[str, str] = {kind.name.replace("_", ""): kind.value for kind in PlatformRegistryValueKind} | {
    kind.value.replace("_", ""): kind.value for kind in PlatformRegistryValueKind
}


def _normalize_target(hive: str | PlatformRegistryHive, subkey: str) -> tuple[str, str]:
    hive_name = _HIVE_MAP.get(str(hive).strip().upper().replace("_", ""))
    if hive_name is None:
        raise ValueError(f"Unsupported registry hive '{hive}'. Expected HKCU, HKLM, or HKCR.")

    if not isinstance(subkey, str):
        raise TypeError(f"Registry subkey must be a string, got {type(subkey).__name__}.")

    parts = [segment for segment in _SPLIT_SEPARATOR_RE.split(subkey.strip()) if segment]
    if parts and _HIVE_MAP.get(parts[0].upper().replace("_", "")) == hive_name:
        parts = parts[1:]

    return hive_name, "\\".join(parts)


def _encode_value(value: Any, kind: str | PlatformRegistryValueKind | None) -> tuple[str, Any]:
    is_strict_int = isinstance(value, int) and not isinstance(value, bool)
    if kind is not None:
        normalized_kind = _KIND_MAP.get(str(kind).strip().upper().replace("_", ""), "")
    elif isinstance(value, str):
        normalized_kind = "REG_SZ"
    elif isinstance(value, (bytes, bytearray, memoryview)):
        normalized_kind = "REG_BINARY"
    elif isinstance(value, (list, tuple)):
        normalized_kind = "REG_MULTI_SZ"
    elif is_strict_int:
        normalized_kind = "REG_DWORD" if _DWORD_MIN <= value <= _DWORD_MAX else "REG_QWORD"
    else:
        normalized_kind = ""

    if normalized_kind in ("REG_SZ", "REG_EXPAND_SZ") and isinstance(value, str):
        return normalized_kind, value

    if normalized_kind == "REG_MULTI_SZ" and isinstance(value, (list, tuple)):
        if all(isinstance(item, str) for item in value):
            return normalized_kind, list(value)
    elif (
        normalized_kind == "REG_DWORD"
        and is_strict_int
        and _DWORD_MIN <= value <= _DWORD_MAX
        or normalized_kind == "REG_QWORD"
        and is_strict_int
        and _QWORD_MIN <= value <= _QWORD_MAX
    ):
        return normalized_kind, int(value)
    elif normalized_kind == "REG_BINARY" and isinstance(value, (bytes, bytearray, memoryview, str)):
        return normalized_kind, (bytes.fromhex(value.strip()) if isinstance(value, str) else bytes(value)).hex()

    raise ValueError(f"Invalid registryValueKind/type: kind={kind!r}, type={type(value).__name__}")


def _os_lock_op(descriptor: int, lock: bool) -> None:
    if os.name == "nt":
        os.lseek(descriptor, 0x40000000, os.SEEK_SET)
        _msvcrt.locking(descriptor, _msvcrt.LK_NBLCK if lock else _msvcrt.LK_UNLCK, 1)
        return

    _fcntl.flock(descriptor, (_fcntl.LOCK_EX | _fcntl.LOCK_NB) if lock else _fcntl.LOCK_UN)


def _close_lock_handle(file_handle: Any, is_locked: bool) -> None:
    try:
        if is_locked:
            with suppress(OSError):
                _os_lock_op(file_handle.fileno(), False)
    finally:
        with suppress(OSError):
            file_handle.close()


def _is_lock_held_by_other(lock_path: Path) -> bool:
    is_held, envelope = PidSentinelLock.inspect_lock(lock_path)
    if not is_held or envelope is None:
        return False

    holder_host = _non_empty_str(envelope.get("hostName"))
    if holder_host is not None and holder_host.lower() != socket.gethostname().lower():
        return True

    holder_pid = _parse_pid(envelope.get("pid"))
    return holder_pid is None or holder_pid != os.getpid()


def _is_valid_hive_doc(parsed: Any) -> bool:
    return (
        isinstance(parsed, dict)
        and isinstance((raw_hives := parsed.get("registryHives")), dict)
        and all(
            raw_hives.get(hive_name) is None or isinstance(raw_hives.get(hive_name), dict) for hive_name in _VALID_HIVES
        )
    )


def _find_key_ci(mapping: dict[str, Any], target: str) -> str | None:
    return target if target in mapping else next((key for key in mapping if key.lower() == target.lower()), None)


def _get_value_map(hive_map: dict[str, Any], normalized_subkey: str) -> dict[str, Any] | None:
    existing_key = _find_key_ci(hive_map, normalized_subkey)
    value_map = hive_map.get(existing_key) if existing_key is not None else None
    return value_map if isinstance(value_map, dict) else None


def _read_json_file_nofollow(path: Path) -> tuple[str, Any, str | None]:
    try:
        link_stat = os.lstat(path)
        if not stat.S_ISREG(link_stat.st_mode):
            return ("nonregular", None, "not a regular file")

        descriptor = os.open(path, _READ_NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return ("missing", None, None)
    except OSError as error:
        return ("error", None, str(error))

    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise

    try:
        with stream:
            file_stat = os.fstat(stream.fileno())
            if not stat.S_ISREG(file_stat.st_mode):
                return ("nonregular", None, "not a regular file")

            same_inode = file_stat.st_ino == link_stat.st_ino and file_stat.st_dev == link_stat.st_dev
            if file_stat.st_ino != 0 and link_stat.st_ino != 0 and not same_inode:
                return ("error", None, "file changed while opening")

            raw_bytes = stream.read(_MAX_HIVE_BYTES + 1)
    except OSError as error:
        return ("error", None, str(error))

    if len(raw_bytes) > _MAX_HIVE_BYTES:
        return ("corrupt", None, f"exceeds {_MAX_HIVE_BYTES} bytes")

    try:
        return ("ok", json.loads(raw_bytes.decode("utf-8-sig")), None)
    except (json.JSONDecodeError, ValueError, RecursionError) as error:
        return ("corrupt", None, str(error))


class JsonHivePlatformRegistry:
    def __init__(
        self,
        hive_path: str | Path,
        sandbox_root: str | Path | None = None,
        lock_path: str | Path | None = None,
        app_id: str = "foundation_core",
        lock_timeout_seconds: float = 10.0,
    ) -> None:
        if isinstance(lock_timeout_seconds, bool) or not math.isfinite(float(lock_timeout_seconds)):
            raise ValueError(f"lock_timeout_seconds must be a finite number, got {lock_timeout_seconds!r}.")

        self.hive_path = Path(os.path.abspath(str(hive_path)))
        parent_dir = self.hive_path.parent
        default_root = parent_dir.parent if parent_dir.name.lower() == "registry" else parent_dir
        self.sandbox_root = Path(os.path.abspath(str(sandbox_root))) if sandbox_root is not None else default_root
        default_lock = self.sandbox_root / "locks" / "registry.hive.lock"
        self.lock_path = Path(os.path.abspath(str(lock_path))) if lock_path is not None else default_lock
        self.app_id, self.lock_timeout_seconds = app_id, max(0.5, float(lock_timeout_seconds))
        self._inproc_key = Path(os.path.normcase(os.path.realpath(str(self.lock_path))))
        self._bak_path = self.hive_path.with_name(f"{self.hive_path.name}.bak")

    @classmethod
    def from_sandbox(
        cls,
        resolution: SandboxResolution | None = None,
        app_id: str = "foundation_core",
    ) -> JsonHivePlatformRegistry:
        resolved = resolution if resolution is not None else resolve_sandbox_environment()
        if not resolved.is_sandbox_active or resolved.registry_hive_path is None:
            raise RuntimeError("Stage 2 sandbox is not active; cannot bind JsonHivePlatformRegistry.")

        return cls(resolved.registry_hive_path, resolved.sandbox_root, resolved.registry_lock_path, app_id)

    def _try_lock_file_once(self, operation: str) -> Any:
        try:
            existing_stat = os.lstat(self.lock_path)
        except OSError:
            existing_stat = None

        if existing_stat is not None and not stat.S_ISREG(existing_stat.st_mode):
            error_code = errno.ELOOP if stat.S_ISLNK(existing_stat.st_mode) else errno.EISDIR
            raise OSError(error_code, f"Refusing to lock non-regular file '{self.lock_path}'.")

        descriptor = os.open(self.lock_path, _LOCK_OPEN_FLAGS, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError(errno.EINVAL, f"Refusing to lock non-regular file '{self.lock_path}'.")

            file_handle = os.fdopen(descriptor, "r+b")
        except BaseException:
            os.close(descriptor)
            raise

        is_locked = False
        try:
            _os_lock_op(file_handle.fileno(), True)
            is_locked = True
            _verify_posix_guard_identity(file_handle.fileno(), self.lock_path)
            if os.fstat(file_handle.fileno()).st_size > 0 and _is_lock_held_by_other(self.lock_path):
                raise BlockingIOError("Active external holder.")

            envelope = build_lock_envelope(
                app_id=self.app_id,
                target_path=self.hive_path.parent,
                operation=operation,
                lease_seconds=900.0,
                lock_type="directory-mutation",
                version="0.6.0",
            )
            file_handle.seek(0)
            file_handle.write((json.dumps(envelope, indent=2) + "\n").encode("utf-8"))
            file_handle.truncate()
            file_handle.flush()
            return file_handle
        except BaseException:
            _close_lock_handle(file_handle, is_locked)
            raise

    @contextmanager
    def _acquire_lock(self, operation: str) -> Iterator[None]:
        with _INPROC_GUARD:
            process_lock = _INPROC_LOCKS.setdefault(self._inproc_key, threading.Lock())

        if not process_lock.acquire(timeout=self.lock_timeout_seconds):
            raise TimeoutError(f"Timed out waiting for in-process lock '{self.lock_path}'.")

        file_handle: Any = None
        try:
            deadline, backoff = time.monotonic() + self.lock_timeout_seconds, 0.002
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            while True:
                if not _is_lock_held_by_other(self.lock_path):
                    try:
                        file_handle = self._try_lock_file_once(operation)
                        break
                    except OSError as error:
                        if isinstance(error, FileNotFoundError) and not self.lock_path.parent.exists():
                            with suppress(OSError):
                                self.lock_path.parent.mkdir(parents=True, exist_ok=True)
                        elif not _is_retryable_os_error(error):
                            raise

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out acquiring '{self.lock_path}'.")

                time.sleep(min(backoff, max(0.001, remaining)) + ((time.monotonic_ns() % 5) * 0.0005))
                backoff = min(0.15, backoff * 1.5)

            yield
        finally:
            if file_handle is not None:
                try:
                    with suppress(OSError):
                        file_handle.seek(0)
                        file_handle.truncate(0)
                        file_handle.flush()
                finally:
                    try:
                        _close_lock_handle(file_handle, True)
                    finally:
                        if os.name == "nt":
                            with suppress(OSError):
                                self.lock_path.unlink(missing_ok=True)

            process_lock.release()

    def _hive_file_exists_regular(self) -> bool:
        try:
            primary_stat = os.lstat(self.hive_path)
        except FileNotFoundError:
            return False

        if not stat.S_ISREG(primary_stat.st_mode):
            raise RuntimeError(f"Pseudo-registry hive path '{self.hive_path}' is not a regular file.")

        return True

    def _normalize_doc(self, raw_document: dict[str, Any] | None = None, *, copy_hives: bool = True) -> dict[str, Any]:
        source = raw_document or {}
        raw_hives, raw_version = source.get("registryHives"), source.get("schemaVersion")
        hives = {
            hive_name: (
                (dict(entry) if copy_hives else entry)
                if isinstance(raw_hives, dict) and isinstance((entry := raw_hives.get(hive_name)), dict)
                else {}
            )
            for hive_name in _VALID_HIVES
        }
        valid_version = isinstance(raw_version, int) and not isinstance(raw_version, bool) and raw_version > 0
        return {
            "$schema": str(source.get("$schema") or REGISTRY_HIVE_SCHEMA_URI),
            "schemaVersion": raw_version if valid_version else REGISTRY_HIVE_SCHEMA_VERSION,
            "sandboxRoot": str(source.get("sandboxRoot") or self.sandbox_root),
            "updatedAtUtc": str(source.get("updatedAtUtc") or utc_iso_ms()),
            "registryHives": hives,
        }

    def _read_doc_with_status_unlocked(self, *, copy_hives: bool = True) -> tuple[dict[str, Any], bool]:
        has_existing, corrupt_paths, errors = False, [], []
        for candidate in (self.hive_path, self._bak_path):
            status, parsed, error_message = _read_json_file_nofollow(candidate)
            if status == "missing":
                continue

            if status == "nonregular" and candidate == self.hive_path:
                raise RuntimeError(f"Pseudo-registry hive path '{self.hive_path}' is not a regular file.")

            has_existing = True
            if status == "ok" and _is_valid_hive_doc(parsed):
                return self._normalize_doc(parsed, copy_hives=copy_hives), candidate == self.hive_path

            if status in ("corrupt", "ok"):
                corrupt_paths.append(candidate)
                errors.append(f"{candidate.name}: {error_message or 'invalid registryHives schema'}")
            else:
                errors.append(f"{candidate.name}: {error_message or 'unreadable file'}")

        if not has_existing:
            return self._normalize_doc(), False

        if corrupt_paths:
            stamp = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.{os.getpid()}.{time.monotonic_ns()}"
            for corrupt_path in corrupt_paths:
                with suppress(OSError):
                    os.replace(corrupt_path, corrupt_path.with_name(f"{corrupt_path.name}.corrupt.{stamp}"))

            raise RuntimeError(
                f"Failed to read pseudo-registry hive and backup ({'; '.join(errors)}); quarantined corrupt file(s)."
            )

        raise RuntimeError(f"Failed to read pseudo-registry hive and backup ({'; '.join(errors)}).")

    def _write_doc_unlocked(self, document: dict[str, Any], *, backup: bool = True) -> Path:
        normalized = self._normalize_doc(document, copy_hives=False) | {
            "sandboxRoot": str(self.sandbox_root),
            "updatedAtUtc": utc_iso_ms(),
        }
        atomic_write_json(self.hive_path, normalized, backup_path=self._bak_path if backup else None, mode=0o600)
        return self.hive_path

    def _read_hive(self, hive: str | PlatformRegistryHive, subkey: str) -> tuple[str, dict[str, Any]]:
        hive_name, normalized_subkey = _normalize_target(hive, subkey)
        with self._acquire_lock("registry-read"):
            document, _ = self._read_doc_with_status_unlocked(copy_hives=False)
            return normalized_subkey, document["registryHives"][hive_name]

    @contextmanager
    def _edit_hive(
        self,
        operation: str,
        hive: str | PlatformRegistryHive,
        subkey: str,
    ) -> Iterator[tuple[str, dict[str, Any], list[bool]]]:
        hive_name, normalized_subkey = _normalize_target(hive, subkey)
        with self._acquire_lock(operation):
            document, is_primary_healthy = self._read_doc_with_status_unlocked()
            dirty = [False]
            yield normalized_subkey, document["registryHives"][hive_name], dirty
            if dirty[0]:
                self._write_doc_unlocked(document, backup=is_primary_healthy)

    def ensure_initialized(self) -> Path:
        with self._acquire_lock("registry-init"):
            if self._hive_file_exists_regular():
                return self.hive_path

            return self._write_doc_unlocked(self._normalize_doc(), backup=False)

    def load_document(self) -> dict[str, Any]:
        with self._acquire_lock("registry-read"):
            return self._read_doc_with_status_unlocked()[0]

    def seed_from_baseline(self, baseline_path: str | Path, overwrite: bool = False) -> Path:
        status, parsed, error_message = _read_json_file_nofollow(Path(os.path.abspath(str(baseline_path))))
        if status != "ok" or not isinstance(parsed, dict):
            detail = f": {error_message}" if error_message else ""
            raise ValueError(f"Baseline registry must be a valid regular JSON object file{detail}.")

        if parsed.get("registryHives") is not None and not _is_valid_hive_doc(parsed):
            raise ValueError("Baseline registry 'registryHives' must be an object mapping hives to objects.")

        with self._acquire_lock("registry-seed"):
            primary_exists = self._hive_file_exists_regular()
            if primary_exists and not overwrite:
                return self.hive_path

            if primary_exists:
                primary_status, primary_doc, _ = _read_json_file_nofollow(self.hive_path)
                should_backup = primary_status == "ok" and _is_valid_hive_doc(primary_doc)
            else:
                should_backup = False

            return self._write_doc_unlocked(parsed, backup=should_backup)

    def key_exists(self, hive: str | PlatformRegistryHive, subkey: str) -> bool:
        normalized_subkey, hive_map = self._read_hive(hive, subkey)
        prefix = f"{normalized_subkey.lower()}\\" if normalized_subkey else ""
        return _find_key_ci(hive_map, normalized_subkey) is not None or (
            bool(hive_map) if not prefix else any(key.lower().startswith(prefix) for key in hive_map)
        )

    def ensure_key(self, hive: str | PlatformRegistryHive, subkey: str) -> None:
        with self._edit_hive("registry-ensure-key", hive, subkey) as (normalized_subkey, hive_map, dirty):
            if _find_key_ci(hive_map, normalized_subkey) is None:
                hive_map[normalized_subkey], dirty[0] = {}, True

    def get_value_entry(
        self,
        hive: str | PlatformRegistryHive,
        subkey: str,
        value_name: str = "",
    ) -> dict[str, Any] | None:
        normalized_subkey, hive_map = self._read_hive(hive, subkey)
        value_map = _get_value_map(hive_map, normalized_subkey)
        value_key = _find_key_ci(value_map, value_name or "") if value_map is not None else None
        if value_map is not None and value_key is not None and isinstance(value_map[value_key], dict):
            return dict(value_map[value_key])

        return None

    def get_value(
        self,
        hive: str | PlatformRegistryHive,
        subkey: str,
        value_name: str = "",
        default: Any = None,
    ) -> Any:
        entry = self.get_value_entry(hive, subkey, value_name)
        if entry is None:
            return default

        data = entry.get("registryValueData")
        is_binary = str(entry.get("registryValueKind", "")).upper() == "REG_BINARY"
        return bytes.fromhex(data) if is_binary and isinstance(data, str) else data

    def set_value(
        self,
        hive: str | PlatformRegistryHive,
        subkey: str,
        value_name: str,
        value: Any,
        kind: str | PlatformRegistryValueKind | None = None,
    ) -> None:
        value_key, (normalized_kind, encoded) = value_name or "", _encode_value(value, kind)
        with self._edit_hive("registry-set-value", hive, subkey) as (normalized_subkey, hive_map, dirty):
            existing_key = _find_key_ci(hive_map, normalized_subkey)
            target_key = normalized_subkey if existing_key is None else existing_key
            value_map = hive_map.get(target_key)
            if not isinstance(value_map, dict):
                value_map = {}
                hive_map[target_key] = value_map

            previous_key = _find_key_ci(value_map, value_key)
            if previous_key is not None and previous_key != value_key:
                del value_map[previous_key]

            value_map[value_key] = {"registryValueKind": normalized_kind, "registryValueData": encoded}
            dirty[0] = True

    def delete_value(self, hive: str | PlatformRegistryHive, subkey: str, value_name: str = "") -> bool:
        with self._edit_hive("registry-delete-value", hive, subkey) as (normalized_subkey, hive_map, dirty):
            value_map = _get_value_map(hive_map, normalized_subkey)
            value_key = _find_key_ci(value_map, value_name or "") if value_map is not None else None
            if value_map is None or value_key is None:
                return False

            del value_map[value_key]
            dirty[0] = True
            return True

    def delete_key(self, hive: str | PlatformRegistryHive, subkey: str, recursive: bool = True) -> bool:
        with self._edit_hive("registry-delete-key", hive, subkey) as (normalized_subkey, hive_map, dirty):
            if not normalized_subkey:
                raise ValueError("Refusing to delete empty root registry hive subkey.")

            prefix = f"{normalized_subkey.lower()}\\"
            children = [key for key in hive_map if key.lower().startswith(prefix)]
            if children and not recursive:
                raise OSError(f"Registry subkey '{normalized_subkey}' has child subkeys; pass recursive=True.")

            existing_key = _find_key_ci(hive_map, normalized_subkey)
            targets = ([existing_key] if existing_key is not None else []) + children
            if not targets:
                return False

            for key in targets:
                hive_map.pop(key, None)

            dirty[0] = True
            return True

    def list_subkey_names(self, hive: str | PlatformRegistryHive, subkey: str = "") -> list[str]:
        normalized_subkey, hive_map = self._read_hive(hive, subkey)
        prefix = f"{normalized_subkey.lower()}\\" if normalized_subkey else ""
        seen: dict[str, str] = {}
        for key in hive_map:
            if not key or (prefix and not key.lower().startswith(prefix)):
                continue

            suffix = key[len(prefix) :] if prefix else key
            parts = [segment for segment in _SPLIT_SEPARATOR_RE.split(suffix) if segment]
            if parts:
                seen.setdefault(parts[0].lower(), parts[0])

        return sorted(seen.values(), key=str.lower)

    def list_value_names(self, hive: str | PlatformRegistryHive, subkey: str) -> list[str]:
        normalized_subkey, hive_map = self._read_hive(hive, subkey)
        value_map = _get_value_map(hive_map, normalized_subkey)
        return list(value_map.keys()) if value_map is not None else []


__all__ = [
    "REGISTRY_HIVE_SCHEMA_URI",
    "REGISTRY_HIVE_SCHEMA_VERSION",
    "JsonHivePlatformRegistry",
    "PlatformRegistryHive",
    "PlatformRegistryValueKind",
]
