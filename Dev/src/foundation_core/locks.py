# @module: foundation_core.locks
# @purpose: PID-reuse-safe JSON lockfiles (.hklock / .lock) with ±2s processStartTimeUtc verification,
#           atomic O_EXCL acquisition, guarded heartbeats, owner-verified release, and shared OS process helpers.
# @depends-on: contextlib, ctypes, datetime, json, math, os, pathlib, socket, stat, threading, typing, ._io,
#              ._lock_guard
# @exports: build_lock_envelope, get_process_start_time_utc, get_process_state, normalize_lock_envelope, parse_iso_utc,
#           PidSentinelLock, reclaim_stale_lock, utc_iso_ms

from __future__ import annotations

import ctypes
import json
import math
import os
import socket
import stat
import threading
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

from ._io import atomic_write_json
from ._lock_guard import reclaim_stale_lock as _reclaim_stale_lock
from ._lock_guard import reclaim_stale_unlocked, stale_reclaim_guard

_NOFOLLOW_BINARY: int = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_LOCK_OPEN_FLAGS: int = os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW_BINARY
_READ_NOFOLLOW_FLAGS: int = os.O_RDONLY | _NOFOLLOW_BINARY
_MAX_LOCK_BYTES: int = 65_536
_MAX_LEASE_SECONDS: float = 365.0 * 86_400.0
_MAX_PID: int = 0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF
_PROCESS_QUERY_LIMITED_INFO: int = 0x1000
_STILL_ACTIVE: int = 259
_ERROR_ACCESS_DENIED: int = 5
_WIN_EPOCH_TICKS: int = 116_444_736_000_000_000
_POSIX_DEAD_STATES: frozenset[str] = frozenset({"Z", "X", "x"})
_ENVELOPE_STR_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("hostName", ("machineName", "MachineName", "hostname", "host")),
    ("appId", ("ownerAppId", "AppId")),
    ("processStartTimeUtc", ("ProcessStartTimeUtc",)),
    ("heartbeatAtUtc", ("HeartbeatAtUtc",)),
    ("acquiredAtUtc", ("startedAtUtc", "StartedAtUtc", "AcquiredAtUtc")),
    ("expiresAtUtc", ("ExpiresAtUtc",)),
    ("targetPath", ("targetFilePath", "TargetFilePath")),
)
_DLL_LOCK: threading.Lock = threading.Lock()
_K32: Any = None


def _get_kernel32() -> Any:
    global _K32
    if os.name == "nt" and _K32 is None:
        with _DLL_LOCK:
            if _K32 is None:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                u32, ci, vp, u64_p = ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64)
                k32.OpenProcess.argtypes, k32.OpenProcess.restype = [u32, ci, u32], vp
                k32.GetExitCodeProcess.argtypes, k32.GetExitCodeProcess.restype = [vp, ctypes.POINTER(u32)], ci
                k32.GetProcessTimes.argtypes, k32.GetProcessTimes.restype = [vp, u64_p, u64_p, u64_p, u64_p], ci
                k32.CloseHandle.argtypes, k32.CloseHandle.restype = [vp], ci
                _K32 = k32

    return _K32


def _non_empty_str(raw: Any) -> str | None:
    return text if isinstance(raw, str) and (text := raw.strip()) else None


def _parse_pid(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        pid = raw
    elif isinstance(raw, str) and (text := raw.strip()).isascii() and text.isdigit():
        pid = int(text)
    else:
        return None

    return pid if 0 < pid <= _MAX_PID else None


def _clamp_lease_seconds(raw: float) -> float:
    if isinstance(raw, bool) or not math.isfinite(val := float(raw)):
        raise ValueError(f"lease_seconds must be a finite number, got {raw!r}.")

    return min(_MAX_LEASE_SECONDS, max(1.0, val))


def _validate_lock_filename(lock_filename: str) -> str:
    if not lock_filename or any(ch in lock_filename for ch in "\x00/\\") or lock_filename in (".", ".."):
        raise ValueError(f"Invalid lock filename '{lock_filename}'.")

    return lock_filename


def _fsync_dir_best_effort(directory: Path) -> None:
    if os.name != "nt":
        with suppress(OSError):
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


def utc_iso_ms(dt: datetime | None = None) -> str:
    raw = datetime.now(UTC) if dt is None else dt
    cur = raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
    ms = cur.microsecond // 1000
    return f"{cur.year:04d}-{cur.month:02d}-{cur.day:02d}T{cur.hour:02d}:{cur.minute:02d}:{cur.second:02d}.{ms:03d}Z"


def parse_iso_utc(raw: Any) -> datetime | None:
    with suppress(ValueError, TypeError, OverflowError):
        if isinstance(raw, str) and (text := raw.strip()):
            dt = datetime.fromisoformat((text[:-1] + "+00:00") if text.endswith(("Z", "z")) else text)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    return None


def _get_posix_process_state(pid: int) -> tuple[bool, datetime | None]:
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return (False, None)

    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        if (rparen := stat_text.rfind(")")) < 0 or not (fields := stat_text[rparen + 2 :].split()):
            return (True, None)

        if fields[0] in _POSIX_DEAD_STATES:
            return (False, None)

        if len(fields) <= 19 or (clk_tck := os.sysconf("SC_CLK_TCK")) <= 0 or (start_ticks := int(fields[19])) < 0:
            return (True, None)

        with Path("/proc/stat").open("r", encoding="utf-8", errors="ignore") as fh:
            btime_sec = next((int(line.split()[1]) for line in fh if line.startswith("btime ")), None)

        if btime_sec is None:
            return (True, None)

        return (True, datetime.fromtimestamp(btime_sec + (start_ticks / float(clk_tck)), tz=UTC))
    except (OSError, ValueError, IndexError, OverflowError):
        return (True, None)


def get_process_state(pid: int) -> tuple[bool, datetime | None]:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > _MAX_PID:
        return (False, None)

    if (k32 := _get_kernel32()) is None:
        return _get_posix_process_state(pid)

    ctypes.set_last_error(0)
    if not (handle := k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFO, 0, pid)):
        return (ctypes.get_last_error() == _ERROR_ACCESS_DENIED, None)

    try:
        code = ctypes.c_uint32()
        ct, et, kt, ut = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return (False, None)

        if not k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return (True, None)

        us = max(0, (ct.value - _WIN_EPOCH_TICKS) // 10)
        return (True, datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=us))
    finally:
        k32.CloseHandle(handle)


def get_process_start_time_utc(pid: int | None = None) -> str | None:
    if (target_pid := os.getpid() if pid is None else _parse_pid(pid)) is None:
        return None

    _, start_dt = get_process_state(target_pid)
    return utc_iso_ms(start_dt) if start_dt is not None else None


def normalize_lock_envelope(env: dict[str, Any]) -> dict[str, Any]:
    out = dict(env)
    if isinstance(out.get("hostName"), str):
        out["hostName"] = out["hostName"].strip()

    for canonical, aliases in _ENVELOPE_STR_ALIASES:
        if _non_empty_str(out.get(canonical)) is None:
            for alias in aliases:
                if (val := _non_empty_str(out.get(alias))) is not None:
                    out[canonical] = val
                    break

    if out.get("pid") is None:
        for alias in ("processId", "ProcessId"):
            if out.get(alias) is not None:
                out["pid"] = out[alias]
                break

    return out


def _read_lock_envelope(path: Path, known_lstat: os.stat_result | None = None) -> tuple[str, dict[str, Any] | None]:
    try:
        lst = os.lstat(path) if known_lstat is None else known_lstat
        if not stat.S_ISREG(lst.st_mode):
            return ("corrupt", None)

        fd = os.open(path, _READ_NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return ("missing", None)
    except OSError:
        return ("error", None)

    try:
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise

    try:
        with fh:
            fst = os.fstat(fh.fileno())
            if not stat.S_ISREG(fst.st_mode) or (
                fst.st_ino != 0 and lst.st_ino != 0 and (fst.st_ino != lst.st_ino or fst.st_dev != lst.st_dev)
            ):
                return ("corrupt", None)

            raw_bytes = fh.read(_MAX_LOCK_BYTES + 1)
    except OSError:
        return ("error", None)

    if len(raw_bytes) > _MAX_LOCK_BYTES:
        return ("corrupt", None)

    try:
        text = raw_bytes.decode("utf-8-sig").strip()
        obj = json.loads(text) if text.startswith("{") else None
    except (ValueError, TypeError, RecursionError):
        return ("corrupt", None)

    return ("ok", normalize_lock_envelope(obj)) if isinstance(obj, dict) else ("corrupt", None)


def _is_same_lock_owner(current: dict[str, Any], expected: dict[str, Any]) -> bool:
    cur_pid, exp_pid = _parse_pid(current.get("pid")), _parse_pid(expected.get("pid"))
    cur_acq, exp_acq = _non_empty_str(current.get("acquiredAtUtc")), _non_empty_str(expected.get("acquiredAtUtc"))
    cur_host, exp_host = _non_empty_str(current.get("hostName")), _non_empty_str(expected.get("hostName"))
    if cur_pid is None or cur_pid != exp_pid or cur_pid != os.getpid():
        return False

    if cur_acq is None or cur_acq != exp_acq or cur_host is None or exp_host is None:
        return False

    exp_app = _non_empty_str(expected.get("appId"))
    return (
        cur_host.lower() == exp_host.lower()
        and (exp_app is None or _non_empty_str(current.get("appId")) == exp_app)
        and _non_empty_str(current.get("processStartTimeUtc")) == _non_empty_str(expected.get("processStartTimeUtc"))
    )


def build_lock_envelope(
    *,
    app_id: str,
    target_path: str | Path,
    operation: str,
    lease_seconds: float,
    lock_type: str = "directory-mutation",
    version: str = "0.1.0",
    suite_id: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    ttl = _clamp_lease_seconds(lease_seconds)
    now = datetime.now(UTC)
    _, proc_start = get_process_state(os.getpid())
    now_iso = utc_iso_ms(now)
    envelope: dict[str, Any] = {
        "$schema": PidSentinelLock.SCHEMA_URI,
        "schemaVersion": 1,
        "lockType": lock_type,
        "appId": app_id,
        "version": version,
        "pid": os.getpid(),
        "hostName": socket.gethostname(),
        "operation": operation,
        "targetPath": str(target_path),
        "acquiredAtUtc": now_iso,
        "heartbeatAtUtc": now_iso,
        "expiresAtUtc": utc_iso_ms(now + timedelta(seconds=ttl)),
    }
    if proc_start is not None:
        envelope["processStartTimeUtc"] = utc_iso_ms(proc_start)

    if suite_id is not None:
        envelope["suiteId"] = suite_id

    if port is not None:
        if isinstance(port, bool):
            raise ValueError(f"port must be an integer, got {port!r}.")

        envelope["port"] = int(port)

    return envelope


def reclaim_stale_lock(
    lock_path: str | Path,
    *,
    fail_closed_on_corrupt: bool = False,
    stale_max_age_seconds: float | None = None,
    ignore_self: bool = False,
    timeout_seconds: float = 2.0,
) -> bool:
    return _reclaim_stale_lock(
        lock_path,
        PidSentinelLock.inspect_lock,
        fail_closed_on_corrupt=fail_closed_on_corrupt,
        stale_max_age_seconds=stale_max_age_seconds,
        ignore_self=ignore_self,
        timeout_seconds=timeout_seconds,
    )


class PidSentinelLock:
    SCHEMA_URI = "https://schemas.local/lockfile.v1.json"

    def __init__(
        self,
        target_dir: str | Path,
        app_id: str,
        operation: str = "batch",
        *,
        lock_filename: str = ".hklock",
        lease_seconds: float = 300.0,
        lock_type: str = "directory-mutation",
        version: str = "0.1.0",
        suite_id: str | None = None,
        port: int | None = None,
    ) -> None:
        self.target_dir = Path(target_dir).resolve()
        self.lock_path = self.target_dir / _validate_lock_filename(lock_filename)
        self.app_id = app_id
        self.operation = operation
        self.lease_seconds = _clamp_lease_seconds(lease_seconds)
        self.lock_type = lock_type
        self.version = version
        self.suite_id = suite_id
        self.port = port
        self._acquired = False
        self.envelope: dict[str, Any] | None = None

    @staticmethod
    def is_pid_alive(pid: int) -> bool:
        alive, _ = get_process_state(pid)
        return alive

    @classmethod
    def inspect_lock(
        cls,
        lock_path: str | Path,
        *,
        fail_closed_on_corrupt: bool = False,
        stale_max_age_seconds: float | None = None,
        ignore_self: bool = False,
    ) -> tuple[bool, dict[str, Any] | None]:
        if stale_max_age_seconds is not None and math.isnan(stale_max_age_seconds):
            raise ValueError(f"stale_max_age_seconds must not be NaN, got {stale_max_age_seconds!r}.")

        path = Path(lock_path)
        try:
            lst = os.lstat(path)
        except FileNotFoundError:
            return (False, None)
        except OSError:
            return (fail_closed_on_corrupt, None)

        if not stat.S_ISREG(lst.st_mode):
            return (fail_closed_on_corrupt, None)

        now = datetime.now(UTC)
        if stale_max_age_seconds is not None and (now.timestamp() - lst.st_mtime) > stale_max_age_seconds:
            return (False, None)

        status, parsed = _read_lock_envelope(path, known_lstat=lst)
        if status != "ok" or parsed is None:
            return (False if status == "missing" else fail_closed_on_corrupt, None)

        host = _non_empty_str(parsed.get("hostName")) or ""
        if fail_closed_on_corrupt and not host:
            return (True, parsed)

        if (pid := _parse_pid(parsed.get("pid"))) is None:
            return (fail_closed_on_corrupt, parsed)

        expires = parse_iso_utc(parsed.get("expiresAtUtc"))
        if expires is not None and expires < now:
            return (False, parsed)

        if (
            stale_max_age_seconds is not None
            and (hb := parse_iso_utc(parsed.get("heartbeatAtUtc"))) is not None
            and (now - hb).total_seconds() > stale_max_age_seconds
        ):
            return (False, parsed)

        if host and host.lower() != socket.gethostname().lower():
            return (True, parsed)

        if ignore_self and pid == os.getpid():
            return (False, parsed)

        alive, actual_start = get_process_state(pid)
        if not alive:
            return (False, parsed)

        expected_start = parse_iso_utc(parsed.get("processStartTimeUtc"))
        if (
            expected_start is not None
            and actual_start is not None
            and abs((actual_start - expected_start).total_seconds()) > 2.0
        ):
            return (False, parsed)

        return (True, parsed)

    def _try_create_exclusive(self, envelope: dict[str, Any]) -> bool:
        data = (json.dumps(envelope, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            fd = os.open(self.lock_path, _LOCK_OPEN_FLAGS, 0o600)
        except FileExistsError:
            return False

        try:
            try:
                fh = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise

            with fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            with suppress(OSError):
                self.lock_path.unlink(missing_ok=True)
            raise

        _fsync_dir_best_effort(self.lock_path.parent)
        return True

    def acquire(self) -> bool:
        self.target_dir.mkdir(parents=True, exist_ok=True)
        if self._acquired and self.envelope is not None:
            return self.refresh_heartbeat()

        for _ in range(3):
            with stale_reclaim_guard(self.lock_path) as guard_ok:
                if not guard_ok:
                    continue

                envelope = build_lock_envelope(
                    app_id=self.app_id,
                    target_path=self.target_dir,
                    operation=self.operation,
                    lease_seconds=self.lease_seconds,
                    lock_type=self.lock_type,
                    version=self.version,
                    suite_id=self.suite_id,
                    port=self.port,
                )
                if self._try_create_exclusive(envelope):
                    self.envelope = envelope
                    self._acquired = True
                    return True

                if not reclaim_stale_unlocked(self.lock_path, self.inspect_lock, fail_closed_on_corrupt=False):
                    return False

        return False

    def refresh_heartbeat(self, lease_seconds: float | None = None) -> bool:
        if not self._acquired or self.envelope is None:
            return False

        ttl = self.lease_seconds if lease_seconds is None else _clamp_lease_seconds(lease_seconds)
        for _ in range(3):
            with stale_reclaim_guard(self.lock_path) as guard_ok:
                if not guard_ok:
                    continue

                status, current = _read_lock_envelope(self.lock_path)
                if status == "error":
                    return False

                if status != "ok" or current is None or not _is_same_lock_owner(current, self.envelope):
                    self._acquired = False
                    self.envelope = None
                    return False

                now = datetime.now(UTC)
                updated = dict(self.envelope)
                updated["heartbeatAtUtc"] = utc_iso_ms(now)
                updated["expiresAtUtc"] = utc_iso_ms(now + timedelta(seconds=ttl))
                atomic_write_json(self.lock_path, updated, mode=0o600)
                self.envelope = updated
                return True

        return False

    def release(self) -> None:
        if self._acquired and self.envelope is not None:
            for _ in range(3):
                with stale_reclaim_guard(self.lock_path) as guard_ok:
                    if not guard_ok:
                        continue

                    status, current = _read_lock_envelope(self.lock_path)
                    if status == "ok" and current is not None and _is_same_lock_owner(current, self.envelope):
                        with suppress(OSError):
                            self.lock_path.unlink(missing_ok=True)
                    break

        self._acquired = False
        self.envelope = None

    def __enter__(self) -> Self:
        if not self.acquire():
            raise RuntimeError(f"Directory '{self.target_dir}' is locked by an active sister-app process.")

        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.release()
