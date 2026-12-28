# @module: foundation_core._sandbox_win32
# @purpose: Cached Win32 kernel32/shell32/ole32 bindings, long-path, subst, and known-folder helpers.
# @depends-on: collections.abc, contextlib, ctypes, os, pathlib, string, threading, typing, uuid
# @exports: DRIVE_FIXED, get_kernel32, get_subst_mappings, query_win_known_folders, to_long_path

from __future__ import annotations

import ctypes
import os
import string
import threading
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

DRIVE_FIXED: int = 3
_ERROR_INSUFFICIENT_BUFFER: int = 122
_EXTENDED_PATH_THRESHOLD: int = 248
_INITIAL_PATH_BUF: int = 1024
_MAX_DOS_DEVICE_BUF: int = 65536
_WIN_KF_GUIDS: tuple[tuple[str, str, int], ...] = (
    ("Profile", "5E6C858F-0E22-4760-9AFE-EA3317B67173", 0x4400),
    ("LocalAppData", "F1B32785-6FBA-4FCF-9D55-7B8E7F157091", 0x4400),
    ("RoamingAppData", "3EB685DB-65F9-4CF6-A03A-E3EF65729F3D", 0x4400),
    ("Desktop", "B4BFCC3A-DB2C-424C-B029-7FE99A87C641", 0x4000),
    ("Documents", "FDD39AD0-238F-46AF-ADB4-6C85480369C7", 0x4000),
    ("ProgramFiles", "905E63B6-C1BF-494E-B29C-65B732D3D21A", 0x4400),
    ("ProgramFilesX86", "7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E", 0x4400),
    ("ProgramData", "62AB5D82-FDC1-4DC3-A9DD-070D1D495D97", 0x4400),
    ("Windows", "F38BF404-1D43-42F2-9305-67DE0B28FC23", 0x4400),
)

_DLL_LOCK: threading.Lock = threading.Lock()
_K32: Any = None
_S32: Any = None
_O32: Any = None


def get_kernel32() -> Any:
    global _K32
    if os.name != "nt":
        return None

    if _K32 is None:
        with _DLL_LOCK:
            if _K32 is None:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.GetLongPathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
                k32.GetLongPathNameW.restype = ctypes.c_uint32
                k32.GetLogicalDrives.argtypes = []
                k32.GetLogicalDrives.restype = ctypes.c_uint32
                k32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
                k32.GetDriveTypeW.restype = ctypes.c_uint32
                k32.QueryDosDeviceW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
                k32.QueryDosDeviceW.restype = ctypes.c_uint32
                _K32 = k32

    return _K32


def _get_shell_ole() -> tuple[Any, Any]:
    global _S32, _O32
    if os.name != "nt":
        return None, None

    if _S32 is None or _O32 is None:
        with _DLL_LOCK:
            if _S32 is None or _O32 is None:
                s32 = ctypes.WinDLL("shell32", use_last_error=True)
                o32 = ctypes.WinDLL("ole32", use_last_error=True)
                s32.SHGetKnownFolderPath.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_wchar_p),
                ]
                s32.SHGetKnownFolderPath.restype = ctypes.c_int32
                o32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
                o32.CoTaskMemFree.restype = None
                _S32, _O32 = s32, o32

    return _S32, _O32


def _to_extended_win_path(raw: str) -> str:
    if raw.startswith("\\\\?\\") or len(raw) < _EXTENDED_PATH_THRESHOLD:
        return raw

    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]

    if len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] == "\\":
        return "\\\\?\\" + raw

    return raw


def _strip_extended_win_prefix(raw: str) -> str:
    if raw.upper().startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[8:]

    if raw.startswith("\\\\?\\"):
        return raw[4:]

    return raw


def _path_lexists_safe(raw_path: str) -> bool:
    try:
        return os.path.lexists(raw_path)
    except OSError:
        return False


def to_long_path(norm: Path) -> Path:
    k32 = get_kernel32()
    if k32 is None:
        return norm

    suffix: list[str] = []
    cur = norm
    while True:
        query_path = _to_extended_win_path(str(cur))
        if _path_lexists_safe(query_path):
            buf = ctypes.create_unicode_buffer(_INITIAL_PATH_BUF)
            needed = int(k32.GetLongPathNameW(query_path, buf, len(buf)))
            if needed >= len(buf):
                buf = ctypes.create_unicode_buffer(needed + 1)
                needed = int(k32.GetLongPathNameW(query_path, buf, len(buf)))

            if 0 < needed < len(buf) and buf.value:
                cur = Path(_strip_extended_win_prefix(buf.value))

            break

        if cur.parent == cur:
            break

        suffix.append(cur.name)
        cur = cur.parent

    for part in reversed(suffix):
        cur = cur / part

    return Path(os.path.abspath(str(cur)))


def _query_dos_device_first(k32: Any, tag: str, base_buf: Any) -> str | None:
    buf = base_buf
    buf_size = len(buf)
    while True:
        ctypes.set_last_error(0)
        count = int(k32.QueryDosDeviceW(tag, buf, buf_size))
        if count > 0:
            first = ctypes.wstring_at(buf, count).split("\x00", 1)[0]
            return first or None

        if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or buf_size >= _MAX_DOS_DEVICE_BUF:
            return None

        buf_size = min(buf_size * 2, _MAX_DOS_DEVICE_BUF)
        buf = ctypes.create_unicode_buffer(buf_size)


def _extract_subst_target(raw_dos: str) -> str | None:
    if not raw_dos.startswith("\\??\\"):
        return None

    raw_target = raw_dos[4:]
    if raw_target.upper().startswith("UNC\\"):
        unc_rest = raw_target[4:]
        return ("\\\\" + unc_rest) if unc_rest else None

    if len(raw_target) >= 2 and raw_target[0].isalpha() and raw_target[1] == ":":
        if len(raw_target) == 2:
            return raw_target + "\\"

        if raw_target[2] in ("\\", "/"):
            return raw_target

    return None


def get_subst_mappings(normalize_fn: Callable[[str | Path], Path]) -> dict[str, Path]:
    k32 = get_kernel32()
    if k32 is None:
        return {}

    mappings: dict[str, Path] = {}
    mask = int(k32.GetLogicalDrives())
    base_buf = ctypes.create_unicode_buffer(_INITIAL_PATH_BUF)
    for idx, ch in enumerate(string.ascii_uppercase):
        if not (mask & (1 << idx)):
            continue

        tag = f"{ch}:"
        target = _query_dos_device_first(k32, tag, base_buf)
        if target is None:
            continue

        raw_target = _extract_subst_target(target)
        if raw_target is None:
            continue

        with suppress(ValueError):
            mappings[tag] = normalize_fn(raw_target)

    return mappings


def query_win_known_folders(normalize_fn: Callable[[str | Path], Path]) -> dict[str, Path]:
    s32, o32 = _get_shell_ole()
    if s32 is None or o32 is None:
        return {}

    out: dict[str, Path] = {}
    for name, guid_str, fl in _WIN_KF_GUIDS:
        ptr = ctypes.c_wchar_p()
        try:
            buf = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(guid_str).bytes_le)
            if s32.SHGetKnownFolderPath(ctypes.byref(buf), fl, None, ctypes.byref(ptr)) == 0 and ptr.value:
                out[name] = normalize_fn(ptr.value)
        finally:
            if ptr:
                o32.CoTaskMemFree(ptr)

    return out
