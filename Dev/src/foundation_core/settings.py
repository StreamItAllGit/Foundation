# @module: foundation_core.settings
# @purpose: Atomic granular JSON settings store (data/config/settings*.json, backup/history healing, migrations,
#           unknown-key preservation, quarantine) plus legacy three-file settings store.
# @depends-on: collections.abc, contextlib, copy, dataclasses, datetime, errno, json, os, pathlib, re, stat,
#             threading, time, typing, ._io, .cli, .locks
# @exports: ThreeFileSettingsStore, SettingsLoadResult, GranularSettingsStore

from __future__ import annotations

import copy
import errno
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._io import (
    _READ_NOFOLLOW_FLAGS,
    _fsync_dir_best_effort,
    _open_temp_sibling,
    atomic_write_bytes,
    atomic_write_text,
)
from .cli import assert_path_contained
from .locks import utc_iso_ms

__all__ = ["GranularSettingsStore", "SettingsLoadResult", "ThreeFileSettingsStore"]

_MAX_SETTINGS_BYTES: int = 16 * 1024 * 1024
_WINDOWS_RETRY_ERRORS: tuple[int, ...] = (5, 32)
_RESERVED_METADATA_KEYS: frozenset[str] = frozenset({"schemaVersion", "$schema", "appId", "updatedAtUtc"})


def _validate_positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer.")

    return max(1, value)


def _validate_filename_input(filename: str | os.PathLike[str]) -> str:
    if not isinstance(filename, (str, os.PathLike)):
        raise TypeError("Settings filename must be a string or path-like object.")

    raw_filename = os.fspath(filename)
    if not isinstance(raw_filename, str):
        raise TypeError("Settings filename must resolve to a string.")

    cleaned_filename = raw_filename.strip()
    if not cleaned_filename or "\x00" in cleaned_filename:
        raise ValueError("Settings filename must be non-empty without null bytes.")

    return cleaned_filename


def _resolve_contained_file(filename: str | os.PathLike[str], default_root: Path, allowed_root: Path) -> Path:
    cleaned_filename = _validate_filename_input(filename)
    candidate_path = Path(cleaned_filename)
    resolved_path = (
        assert_path_contained(candidate_path, allowed_root)
        if candidate_path.is_absolute()
        else assert_path_contained(default_root / candidate_path, default_root)
    )
    if resolved_path == default_root.resolve() or resolved_path == allowed_root.resolve():
        raise ValueError("Settings filename must resolve to a file inside the allowed directory.")

    return resolved_path


def _read_regular_file_bytes(file_path: Path) -> tuple[str, bytes | None]:
    delay_seconds = 0.005
    for attempt_index in range(5):
        try:
            file_info = os.lstat(file_path)
        except FileNotFoundError:
            return "missing", None

        if not stat.S_ISREG(file_info.st_mode):
            return "non_regular", None
        if file_info.st_size > _MAX_SETTINGS_BYTES:
            return "too_large", None

        try:
            descriptor = os.open(file_path, _READ_NOFOLLOW_FLAGS)
        except FileNotFoundError:
            return "missing", None
        except PermissionError as error:
            win_error = getattr(error, "winerror", None)
            if os.name == "nt" and win_error in _WINDOWS_RETRY_ERRORS and attempt_index < 4:
                time.sleep(delay_seconds)
                delay_seconds *= 2
                continue
            raise

        try:
            opened_info = os.fstat(descriptor)
            if not stat.S_ISREG(opened_info.st_mode):
                os.close(descriptor)
                return "non_regular", None
            if opened_info.st_dev != file_info.st_dev or opened_info.st_ino != file_info.st_ino:
                os.close(descriptor)
                continue
            if opened_info.st_size > _MAX_SETTINGS_BYTES:
                os.close(descriptor)
                return "too_large", None

            file_handle = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

        with file_handle:
            payload = file_handle.read(_MAX_SETTINGS_BYTES + 1)

        if len(payload) > _MAX_SETTINGS_BYTES:
            return "too_large", None

        return "ok", payload

    raise OSError(f"File '{file_path}' kept changing while being read.")


def _parse_json_dict_bytes(raw_bytes: bytes) -> dict[str, Any] | None:
    try:
        text = raw_bytes.decode("utf-8-sig").strip()
        if not text:
            return None

        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None

    return dict(parsed) if isinstance(parsed, dict) else None


def _move_no_clobber(source_path: Path, destination_path: Path) -> None:
    if os.name == "nt":
        delay_seconds = 0.005
        for attempt_index in range(5):
            try:
                os.rename(source_path, destination_path)
                return
            except PermissionError as error:
                win_error = getattr(error, "winerror", None)
                if win_error not in _WINDOWS_RETRY_ERRORS or attempt_index == 4:
                    raise

                time.sleep(delay_seconds)
                delay_seconds *= 2
        return

    os.link(source_path, destination_path)
    os.unlink(source_path)


def _write_new_file_no_clobber(destination_path: Path, data_bytes: bytes) -> None:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path, temp_descriptor = _open_temp_sibling(destination_path, mode=0o600)
    moved = False
    try:
        try:
            file_handle = os.fdopen(temp_descriptor, "wb")
        except BaseException:
            os.close(temp_descriptor)
            raise

        with file_handle:
            file_handle.write(data_bytes)
            file_handle.flush()
            os.fsync(file_handle.fileno())

        _move_no_clobber(temp_path, destination_path)
        moved = True
        _fsync_dir_best_effort(destination_path.parent)
    finally:
        if not moved:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _quarantine_file_atomic(corrupt_path: Path, quarantine_dir: Path, destination_stem: str) -> Path | None:
    try:
        file_info = os.lstat(corrupt_path)
    except FileNotFoundError:
        return None

    if not stat.S_ISREG(file_info.st_mode):
        raise ValueError(f"Cannot quarantine non-regular settings path '{corrupt_path}'.")

    quarantine_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    destination_path = quarantine_dir / f"{destination_stem}.corrupt_{timestamp}.json"

    for attempt_index in range(8):
        try:
            _move_no_clobber(corrupt_path, destination_path)
            _fsync_dir_best_effort(corrupt_path.parent)
            _fsync_dir_best_effort(quarantine_dir)
            return destination_path
        except FileExistsError:
            destination_path = quarantine_dir / f"{destination_stem}.corrupt_{timestamp}_{os.urandom(4).hex()}.json"
            if attempt_index == 7:
                raise
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise

            status, raw_bytes = _read_regular_file_bytes(corrupt_path)
            if status == "missing":
                return None
            if status != "ok" or raw_bytes is None:
                raise

            try:
                _write_new_file_no_clobber(destination_path, raw_bytes)
            except FileExistsError:
                destination_path = quarantine_dir / f"{destination_stem}.corrupt_{timestamp}_{os.urandom(4).hex()}.json"
                if attempt_index == 7:
                    raise
                continue

            corrupt_path.unlink(missing_ok=True)
            _fsync_dir_best_effort(corrupt_path.parent)
            return destination_path

    raise FileExistsError(f"Unable to allocate unique quarantine path for '{corrupt_path}'.")


def _snapshot_sort_key(entry_name: str, pattern: re.Pattern[str]) -> tuple[str, int, str]:
    match = pattern.fullmatch(entry_name)
    if match is None:
        return ("", -1, entry_name)

    timestamp_part = match.group(1)
    suffix_part = match.group(2)
    if suffix_part is None:
        return (timestamp_part, 0, "")
    if suffix_part.isascii() and suffix_part.isdigit():
        return (timestamp_part, int(suffix_part), "")

    return (timestamp_part, 1, suffix_part.lower())


def _list_matching_snapshots(history_dir: Path, pattern: re.Pattern[str]) -> list[Path]:
    matches: list[Path] = []
    try:
        with os.scandir(history_dir) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False) and pattern.fullmatch(entry.name):
                    matches.append(Path(entry.path))
    except OSError:
        return []

    return sorted(matches, key=lambda path: _snapshot_sort_key(path.name, pattern), reverse=True)


def _prune_old_snapshots(history_dir: Path, pattern: re.Pattern[str], max_snapshots: int) -> None:
    for stale_path in _list_matching_snapshots(history_dir, pattern)[max_snapshots:]:
        with suppress(OSError):
            stale_path.unlink(missing_ok=True)


def _write_unique_snapshot(
    history_dir: Path,
    base_prefix: str,
    serialized_bytes: bytes,
) -> None:
    history_dir.mkdir(parents=True, exist_ok=True)
    candidate_path = history_dir / f"{base_prefix}.json"
    for sequence_number in range(1, 1000):
        try:
            _write_new_file_no_clobber(candidate_path, serialized_bytes)
            return
        except FileExistsError:
            candidate_path = history_dir / f"{base_prefix}_{sequence_number:02d}.json"

    fallback_path = history_dir / f"{base_prefix}_{os.urandom(4).hex()}.json"
    _write_new_file_no_clobber(fallback_path, serialized_bytes)


class ThreeFileSettingsStore:
    FILE_NAMES = (
        "app.settings.json",
        "paths.settings.json",
        "integrations.settings.json",
    )

    def __init__(self, data_dir: str | Path, max_snapshots: int = 10) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.history_dir = self.data_dir / "config_history"
        self.max_snapshots = _validate_positive_int(max_snapshots, "max_snapshots")
        self._lock = threading.Lock()

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_file(self, filename: str) -> Path:
        return _resolve_contained_file(filename, self.data_dir, self.data_dir)

    def _snapshot_pattern(self, file_name: str) -> re.Pattern[str]:
        return re.compile(rf"^{re.escape(file_name)}\.(\d{{8}}_\d{{6}})(?:_([0-9a-fA-F]+))?\.json\Z")

    def load_file_with_recovery(self, filename: str, default_payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.ensure_directories()
            target_path = self._resolve_file(filename)
            backup_path = target_path.with_name(f"{target_path.name}.bak")

            for candidate_path in (target_path, backup_path):
                status, raw_bytes = _read_regular_file_bytes(candidate_path)
                if candidate_path == target_path and status == "non_regular":
                    raise ValueError(f"Settings path must be a regular file: '{target_path}'.")
                if status != "ok" or raw_bytes is None:
                    continue

                parsed_document = _parse_json_dict_bytes(raw_bytes)
                if parsed_document is not None:
                    if candidate_path == backup_path:
                        atomic_write_bytes(target_path, raw_bytes)
                    return parsed_document

            self._save_file_atomic_unlocked(filename, default_payload, create_snapshot=False)
            return dict(default_payload)

    def save_file_atomic(
        self,
        filename: str,
        payload: dict[str, Any],
        create_snapshot: bool = True,
    ) -> Path:
        with self._lock:
            return self._save_file_atomic_unlocked(filename, payload, create_snapshot=create_snapshot)

    def _save_file_atomic_unlocked(
        self,
        filename: str,
        payload: dict[str, Any],
        *,
        create_snapshot: bool,
    ) -> Path:
        self.ensure_directories()
        target_path = self._resolve_file(filename)
        backup_path = target_path.with_name(f"{target_path.name}.bak")

        previous_bytes: bytes | None = None
        if create_snapshot:
            status, loaded_bytes = _read_regular_file_bytes(target_path)
            if status == "ok":
                previous_bytes = loaded_bytes

        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        atomic_write_text(target_path, serialized, backup_path=backup_path)

        if create_snapshot and previous_bytes is not None:
            with suppress(OSError):
                timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
                _write_unique_snapshot(self.history_dir, f"{target_path.name}.{timestamp}", previous_bytes)
                _prune_old_snapshots(self.history_dir, self._snapshot_pattern(target_path.name), self.max_snapshots)

        return target_path


@dataclass(frozen=True, slots=True)
class SettingsLoadResult:
    value: dict[str, Any]
    loaded_from_primary: bool
    healed_from_backup: bool
    created_default: bool
    quarantined_path: Path | None = None
    migrated_from_version: int | None = None
    diagnostic_warning: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class GranularSettingsStore:
    DEFAULT_MAX_SNAPSHOTS = 20

    def __init__(
        self,
        data_dir: str | Path,
        max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
        history_dir: str | Path | None = None,
        quarantine_dir: str | Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.config_dir = self.data_dir / "config"
        self.history_dir = (
            Path(history_dir).resolve() if history_dir is not None else (self.data_dir / "config_history")
        )
        self.quarantine_dir = (
            Path(quarantine_dir).resolve() if quarantine_dir is not None else (self.data_dir / "quarantine")
        )
        self.max_snapshots = _validate_positive_int(max_snapshots, "max_snapshots")
        self._last_extra: dict[Path, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)

    def resolve_settings_path(self, filename: str | Path = "settings.json") -> Path:
        return _resolve_contained_file(filename, self.config_dir, self.data_dir)

    def _snapshot_pattern(self, stem: str) -> re.Pattern[str]:
        return re.compile(rf"^{re.escape(stem)}_(\d{{8}}_\d{{6}}_\d{{3}})(?:_([0-9a-fA-F]+))?\.json\Z")

    def list_history_snapshots(self, filename: str | Path = "settings.json") -> list[Path]:
        with self._lock:
            stem = self.resolve_settings_path(filename).stem
            return _list_matching_snapshots(self.history_dir, self._snapshot_pattern(stem))

    def save_atomic(
        self,
        filename: str | Path,
        payload: Mapping[str, Any],
        *,
        extra: Mapping[str, Any] | None = None,
        create_snapshot: bool = True,
    ) -> Path:
        with self._lock:
            self.ensure_directories()
            target_path = self.resolve_settings_path(filename)
            target_path.parent.mkdir(parents=True, exist_ok=True)

            merged: dict[str, Any] = copy.deepcopy(self._last_extra.get(target_path, {}))
            payload_extra = payload.get("_extra")
            if isinstance(payload_extra, Mapping):
                for extra_key, extra_value in payload_extra.items():
                    merged[str(extra_key)] = copy.deepcopy(extra_value)
            if extra is not None:
                for extra_key, extra_value in extra.items():
                    merged[str(extra_key)] = copy.deepcopy(extra_value)
            for payload_key, payload_value in payload.items():
                if payload_key != "_extra":
                    merged[str(payload_key)] = payload_value

            serialized = json.dumps(merged, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
            backup_path = target_path.with_name(f"{target_path.name}.bak")
            atomic_write_text(target_path, serialized, backup_path=backup_path)

            if create_snapshot:
                with suppress(OSError):
                    self._write_snapshot_and_prune(target_path.stem, serialized)

            return target_path

    def load_or_self_heal(
        self,
        filename: str | Path = "settings.json",
        default_factory: Callable[[], dict[str, Any]] | None = None,
        *,
        current_schema_version: int = 2,
        migrations: Mapping[int, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        known_keys: Iterable[str] | None = None,
    ) -> SettingsLoadResult:
        validated_schema_version = _validate_positive_int(current_schema_version, "current_schema_version")
        with self._lock:
            self.ensure_directories()
            target_path = self.resolve_settings_path(filename)
            backup_path = target_path.with_name(f"{target_path.name}.bak")

            document: dict[str, Any] | None = None
            loaded_from_primary = False
            healed_from_backup = False
            created_default = False
            quarantined_path: Path | None = None
            diagnostic_warning: str | None = None

            primary_status, primary_bytes = _read_regular_file_bytes(target_path)
            if primary_status == "non_regular":
                raise ValueError(f"Settings path must be a regular file: '{target_path}'.")
            if primary_status == "ok" and primary_bytes is not None:
                document = _parse_json_dict_bytes(primary_bytes)
                if document is not None:
                    loaded_from_primary = True
                else:
                    quarantined_path = _quarantine_file_atomic(target_path, self.quarantine_dir, target_path.stem)
            elif primary_status == "too_large":
                quarantined_path = _quarantine_file_atomic(target_path, self.quarantine_dir, target_path.stem)

            if document is None:
                backup_status, backup_bytes = _read_regular_file_bytes(backup_path)
                if backup_status == "ok" and backup_bytes is not None:
                    backup_document = _parse_json_dict_bytes(backup_bytes)
                    if backup_document is not None:
                        document = backup_document
                        healed_from_backup = True
                        atomic_write_bytes(target_path, backup_bytes)
                        if quarantined_path is not None:
                            diagnostic_warning = (
                                f"Primary settings '{target_path.name}' quarantined ({quarantined_path.name}); "
                                "recovered from '.bak'."
                            )
                        else:
                            diagnostic_warning = (
                                f"Primary settings '{target_path.name}' was missing; recovered from '.bak'."
                            )

            if document is None:
                for snapshot_path in _list_matching_snapshots(
                    self.history_dir, self._snapshot_pattern(target_path.stem)
                ):
                    snapshot_status, snapshot_bytes = _read_regular_file_bytes(snapshot_path)
                    if snapshot_status != "ok" or snapshot_bytes is None:
                        continue

                    snapshot_document = _parse_json_dict_bytes(snapshot_bytes)
                    if snapshot_document is not None:
                        document = snapshot_document
                        healed_from_backup = True
                        atomic_write_bytes(target_path, snapshot_bytes)
                        if quarantined_path is not None:
                            diagnostic_warning = (
                                f"Primary settings '{target_path.name}' quarantined ({quarantined_path.name}); "
                                f"recovered from history snapshot '{snapshot_path.name}'."
                            )
                        else:
                            diagnostic_warning = (
                                f"Primary settings '{target_path.name}' recovered from history snapshot "
                                f"'{snapshot_path.name}'."
                            )
                        break

            if document is None:
                factory = default_factory or (
                    lambda: {"schemaVersion": validated_schema_version, "updatedAtUtc": utc_iso_ms()}
                )
                document = dict(factory())
                document.setdefault("schemaVersion", validated_schema_version)
                created_default = True
                if quarantined_path is not None:
                    diagnostic_warning = (
                        f"Primary settings '{target_path.name}' quarantined to '{quarantined_path.name}'; "
                        "initialized defaults."
                    )

                self._last_extra.pop(target_path, None)
                self.save_atomic(filename, document, create_snapshot=False)

            migrated_from_version: int | None = None
            raw_version = document.get("schemaVersion", 1)
            if (
                not isinstance(raw_version, bool)
                and isinstance(raw_version, int)
                and 1 <= raw_version < validated_schema_version
            ):
                migrated_from_version = raw_version
                with suppress(OSError):
                    self._write_snapshot_and_prune(
                        target_path.stem,
                        json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                    )

                current_version = raw_version
                while current_version < validated_schema_version:
                    if migrations and current_version in migrations:
                        document = dict(migrations[current_version](copy.deepcopy(document)))
                    current_version += 1

                document["schemaVersion"] = validated_schema_version
                document["updatedAtUtc"] = utc_iso_ms()
                self._last_extra.pop(target_path, None)
                self.save_atomic(filename, document, create_snapshot=True)

            extra: dict[str, Any] = {}
            if known_keys is not None:
                known_key_set = set(known_keys) | _RESERVED_METADATA_KEYS
                extra = {key: document.pop(key) for key in list(document.keys()) if key not in known_key_set}
                self._last_extra[target_path] = copy.deepcopy(extra)
            else:
                self._last_extra.pop(target_path, None)

            return SettingsLoadResult(
                value=document,
                loaded_from_primary=loaded_from_primary,
                healed_from_backup=healed_from_backup,
                created_default=created_default,
                quarantined_path=quarantined_path,
                migrated_from_version=migrated_from_version,
                diagnostic_warning=diagnostic_warning,
                extra=extra,
            )

    def _write_snapshot_and_prune(self, stem: str, serialized: str) -> None:
        now = datetime.now(UTC)
        base_prefix = f"{stem}_{now.strftime('%Y%m%d_%H%M%S')}_{now.microsecond // 1000:03d}"
        _write_unique_snapshot(self.history_dir, base_prefix, serialized.encode("utf-8"))

        _prune_old_snapshots(self.history_dir, self._snapshot_pattern(stem), self.max_snapshots)
