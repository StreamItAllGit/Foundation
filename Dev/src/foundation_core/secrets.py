# @module: foundation_core.secrets
# @purpose: Pure-stdlib Windows DPAPI secret vault wire-compatible with C# Foundation.Core.DpapiSecretStore
#           (data/secrets.dpapi).
# @depends-on: ctypes, json, os, pathlib, stat, threading, typing, ._io
# @exports: DPAPI_ENTROPY, DpapiDecryptError, DpapiSecretStore

from __future__ import annotations

import ctypes
import json
import os
import stat
import threading
from ctypes import wintypes
from pathlib import Path, PureWindowsPath
from typing import Any

from ._io import atomic_write_bytes

__all__ = ["DPAPI_ENTROPY", "DpapiDecryptError", "DpapiSecretStore"]

DPAPI_ENTROPY: bytes = b"Foundation.Core.DpapiSecretStore.v1"
_DPAPI_CURRENT_USER_SCOPE: int = 0
_LOAD_LIBRARY_SEARCH_SYSTEM32: int = 0x00000800
_MAX_VAULT_BYTES: int = 16 * 1024 * 1024
_INSECURE_PLAINTEXT_ENV_KEY: str = "FOUNDATION_ALLOW_INSECURE_PLAINTEXT_SECRETS"
_DPAPI_LIB_LOCK = threading.Lock()
_CRYPT32: Any = None
_KERNEL32: Any = None


class DpapiDecryptError(RuntimeError):
    pass


if os.name == "nt":

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]


def _get_dpapi_libraries() -> tuple[Any, Any]:
    global _CRYPT32, _KERNEL32
    if _CRYPT32 is not None and _KERNEL32 is not None:
        return _CRYPT32, _KERNEL32

    with _DPAPI_LIB_LOCK:
        if _CRYPT32 is None or _KERNEL32 is None:
            crypt32_library = ctypes.WinDLL("crypt32", use_last_error=True, winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
            kernel32_library = ctypes.WinDLL("kernel32", use_last_error=True, winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)

            crypt32_library.CryptProtectData.argtypes = [
                ctypes.POINTER(_DataBlob),
                wintypes.LPCWSTR,
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(_DataBlob),
            ]
            crypt32_library.CryptProtectData.restype = wintypes.BOOL
            crypt32_library.CryptUnprotectData.argtypes = [
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(_DataBlob),
            ]
            crypt32_library.CryptUnprotectData.restype = wintypes.BOOL
            kernel32_library.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32_library.LocalFree.restype = ctypes.c_void_p

            _CRYPT32 = crypt32_library
            _KERNEL32 = kernel32_library

    return _CRYPT32, _KERNEL32


def _call_dpapi(data_bytes: bytes, *, protect: bool) -> bytes:
    if os.name != "nt":
        if os.environ.get(_INSECURE_PLAINTEXT_ENV_KEY) == "1":
            return data_bytes

        raise NotImplementedError(
            f"DPAPI secret storage requires Windows; set {_INSECURE_PLAINTEXT_ENV_KEY}=1 "
            "only for isolated non-Windows tests."
        )

    crypt32_library, kernel32_library = _get_dpapi_libraries()
    input_buffer = ctypes.create_string_buffer(data_bytes, max(len(data_bytes), 1))
    entropy_buffer = ctypes.create_string_buffer(DPAPI_ENTROPY, len(DPAPI_ENTROPY))
    input_blob = _DataBlob(len(data_bytes), ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    entropy_blob = _DataBlob(len(DPAPI_ENTROPY), ctypes.cast(entropy_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = _DataBlob()

    dpapi_function = crypt32_library.CryptProtectData if protect else crypt32_library.CryptUnprotectData
    try:
        succeeded = dpapi_function(
            ctypes.byref(input_blob),
            None,
            ctypes.byref(entropy_blob),
            None,
            None,
            _DPAPI_CURRENT_USER_SCOPE,
            ctypes.byref(output_blob),
        )
        if not succeeded:
            win32_error = ctypes.get_last_error()
            if protect:
                raise OSError(win32_error, f"CryptProtectData failed (Win32 error {win32_error}).")

            raise DpapiDecryptError(
                f"Unable to decrypt secrets vault with current Windows user credentials (Win32 error {win32_error})."
            )

        if output_blob.cbData == 0:
            return b""
        if not output_blob.pbData:
            if protect:
                raise OSError("CryptProtectData returned a null output pointer.")

            raise DpapiDecryptError("CryptUnprotectData returned a null output pointer.")

        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if protect and data_bytes:
            ctypes.memset(input_buffer, 0, len(data_bytes))
        if output_blob.pbData:
            if not protect and output_blob.cbData > 0:
                ctypes.memset(output_blob.pbData, 0, output_blob.cbData)
            kernel32_library.LocalFree(output_blob.pbData)


def _protect_bytes(plain_bytes: bytes) -> bytes:
    return _call_dpapi(plain_bytes, protect=True)


def _unprotect_bytes(cipher_bytes: bytes) -> bytes:
    return _call_dpapi(cipher_bytes, protect=False)


def _validate_data_dir(data_dir: str | os.PathLike[str]) -> Path:
    if not isinstance(data_dir, (str, os.PathLike)):
        raise TypeError("data_dir must be a string or path-like object.")

    raw_directory = os.fspath(data_dir)
    if not isinstance(raw_directory, str):
        raise TypeError("data_dir must resolve to a string path.")

    cleaned_directory = raw_directory.strip()
    if not cleaned_directory or "\x00" in cleaned_directory:
        raise ValueError("data_dir must be a non-empty path without null bytes.")

    return Path(cleaned_directory).resolve()


def _validate_filename(filename: str) -> str:
    if not isinstance(filename, str):
        raise TypeError("filename must be a string.")

    cleaned_filename = filename.strip()
    if (
        not cleaned_filename
        or cleaned_filename in (".", "..")
        or "\x00" in cleaned_filename
        or "/" in cleaned_filename
        or "\\" in cleaned_filename
        or os.path.isabs(cleaned_filename)
        or PureWindowsPath(cleaned_filename).drive
        or Path(cleaned_filename).parts != (cleaned_filename,)
    ):
        raise ValueError("filename must be a single file name without directory separators.")

    return cleaned_filename


def _find_key_case_insensitive(secrets_map: dict[str, str], target_key: str) -> str | None:
    target_key_lower = target_key.lower()
    for existing_key in secrets_map:
        if existing_key.lower() == target_key_lower:
            return existing_key

    return None


class DpapiSecretStore:
    def __init__(self, data_dir: str | os.PathLike[str], filename: str = "secrets.dpapi") -> None:
        resolved_directory = _validate_data_dir(data_dir)
        cleaned_filename = _validate_filename(filename)
        candidate_path = resolved_directory / cleaned_filename
        if candidate_path.parent != resolved_directory:
            raise ValueError("filename must stay inside data_dir.")

        resolved_directory.mkdir(parents=True, exist_ok=True)
        self.secrets_file_path: Path = candidate_path
        self._lock = threading.Lock()

    def set_secret(self, key: str, secret_value: str | None) -> None:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must not be empty.")

        normalized_key = key.strip()
        with self._lock:
            secrets_map = self._load_dict_unsynced()
            existing_key = _find_key_case_insensitive(secrets_map, normalized_key)
            has_value = secret_value is not None and bool(str(secret_value).strip())
            if has_value:
                target_key = existing_key if existing_key is not None else normalized_key
                self._remove_case_insensitive(secrets_map, normalized_key)
                secrets_map[target_key] = str(secret_value)
                self._save_dict_unsynced(secrets_map)
            elif existing_key is not None:
                self._remove_case_insensitive(secrets_map, normalized_key)
                self._save_dict_unsynced(secrets_map)

    def get_secret(self, key: str | None) -> str | None:
        if not isinstance(key, str) or not key.strip():
            return None

        normalized_key = key.strip()
        with self._lock:
            secrets_map = self._load_dict_unsynced()
            existing_key = _find_key_case_insensitive(secrets_map, normalized_key)
            return secrets_map[existing_key] if existing_key is not None else None

    def remove_secret(self, key: str | None) -> bool:
        if not isinstance(key, str) or not key.strip():
            return False

        normalized_key = key.strip()
        with self._lock:
            secrets_map = self._load_dict_unsynced()
            removed = self._remove_case_insensitive(secrets_map, normalized_key)
            if removed:
                self._save_dict_unsynced(secrets_map)

            return removed

    def get_secret_keys(self) -> list[str]:
        with self._lock:
            return list(self._load_dict_unsynced().keys())

    @staticmethod
    def _remove_case_insensitive(secrets_map: dict[str, str], target_key: str) -> bool:
        target_key_lower = target_key.lower()
        matching_keys = [existing_key for existing_key in secrets_map if existing_key.lower() == target_key_lower]
        for existing_key in matching_keys:
            secrets_map.pop(existing_key, None)

        return bool(matching_keys)

    def _load_dict_unsynced(self) -> dict[str, str]:
        try:
            file_info = os.lstat(self.secrets_file_path)
            if not stat.S_ISREG(file_info.st_mode):
                raise DpapiDecryptError("Secrets vault path must be a regular file.")
            if file_info.st_size > _MAX_VAULT_BYTES:
                raise DpapiDecryptError("Secrets vault exceeds the maximum allowed size.")

            cipher_bytes = self.secrets_file_path.read_bytes()
        except FileNotFoundError:
            return {}

        if not cipher_bytes:
            return {}

        plain_bytes = _unprotect_bytes(cipher_bytes)
        try:
            decoded_payload: Any = json.loads(plain_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise DpapiDecryptError("Decrypted secrets vault is not valid UTF-8 JSON.") from error

        if not isinstance(decoded_payload, dict):
            raise DpapiDecryptError("Decrypted secrets vault must decode to a JSON object.")

        validated_secrets: dict[str, str] = {}
        for secret_key, secret_value in decoded_payload.items():
            if secret_value is None:
                continue
            if not isinstance(secret_value, str):
                raise DpapiDecryptError("Decrypted secrets vault must contain only string values.")

            validated_secrets[str(secret_key)] = secret_value

        return validated_secrets

    def _save_dict_unsynced(self, secrets_map: dict[str, str]) -> None:
        payload_bytes = json.dumps(secrets_map, ensure_ascii=False).encode("utf-8")
        cipher_bytes = _protect_bytes(payload_bytes)
        atomic_write_bytes(self.secrets_file_path, cipher_bytes, mode=0o600)
