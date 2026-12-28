# @module: foundation_core.sidecars
# @purpose: Streaming CRC32/MD5/SHA1/SHA256 hashing, .hash v1 sidecars, .archive_hashes.json atomic store,
#           and .hklock re-exports.
# @depends-on: collections.abc, dataclasses, datetime, enum, hashlib, os, pathlib, stat, typing, zlib, ._io,
#              .sidecars_locks
# @exports: DirectoryHkLock, FileHashDigest, HashFilePlacement, HashSidecarDocument, HashSidecarEntry,
#           compute_composite_folder_sha1, compute_crc32_hex, compute_file_hashes, format_hash_sidecar,
#           get_hash_sidecar_path, has_active_foreign_lock_in_directory, is_active_foreign_hklock,
#           is_temporary_or_partial_filename, normalize_relative_paths_stripping_single_wrapper,
#           parse_hash_sidecar, read_archive_hashes_json, read_hash_sidecar, release_directory_hklock,
#           try_acquire_directory_hklock, write_archive_hashes_json_atomic, write_hash_sidecar_atomic

from __future__ import annotations

import hashlib
import os
import stat
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path
from typing import Any

from ._io import atomic_write_json, atomic_write_text, try_read_json_dict
from .sidecars_locks import (
    DirectoryHkLock,
    has_active_foreign_lock_in_directory,
    is_active_foreign_hklock,
    is_temporary_or_partial_filename,
    release_directory_hklock,
    try_acquire_directory_hklock,
)

RESERVED_CONSOLE_WRAPPER_FOLDERS: frozenset[str] = frozenset(
    {"PS3_GAME", "sce_sys", "code", "content", "meta", "romfs", "exefs", "BDMV", "VIDEO_TS"}
)
_RESERVED_WRAPPER_FOLDERS_LOWER: frozenset[str] = frozenset(
    folder.lower() for folder in RESERVED_CONSOLE_WRAPPER_FOLDERS
)
_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset({".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2"})
_READ_NOFOLLOW_FLAGS: int = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_MAX_SIDECAR_BYTES: int = 64 * 1024 * 1024
_FORBIDDEN_FIELD_CHARS: frozenset[str] = frozenset("\x00\r\n|")
_FORBIDDEN_HEADER_CHARS: frozenset[str] = frozenset("\x00\r\n")


class HashFilePlacement(IntEnum):
    DatabaseOnly = 0
    SidecarBeside = 1
    PackageInsideArchive = 2
    SidecarAndArchive = 3


@dataclass(frozen=True, slots=True)
class FileHashDigest:
    size_bytes: int
    crc32: str
    md5: str
    sha1: str
    sha256: str


@dataclass(slots=True)
class HashSidecarEntry:
    relative_path: str
    size: int
    crc32: str
    md5: str = ""
    sha1: str = ""


@dataclass(slots=True)
class HashSidecarDocument:
    title: str = ""
    is_composite_folder: bool = False
    composite_sha1: str = ""
    total_files_header: int = 0
    total_size_header: int = 0
    container_file_name: str = ""
    container_size: int = 0
    container_crc32: str = ""
    container_md5: str = ""
    container_sha1: str = ""
    is_legacy_outer_archive_hash: bool = False
    files: list[HashSidecarEntry] = field(default_factory=list)


def _validate_chunk_size(chunk_size: int) -> int:
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError(f"chunk_size must be a positive integer, got {chunk_size!r}.")

    return chunk_size


def _assert_regular_mode(mode: int, target_path: Path) -> None:
    if not stat.S_ISREG(mode):
        raise ValueError(f"Expected a regular file, got '{target_path}'.")


def _has_windows_drive_prefix(path_text: str) -> bool:
    return len(path_text) >= 2 and path_text[0].isascii() and path_text[0].isalpha() and path_text[1] == ":"


def _is_safe_relative_path(relative_path: str) -> bool:
    if not relative_path or any(character in _FORBIDDEN_FIELD_CHARS for character in relative_path):
        return False

    if relative_path.startswith(("/", "\\")):
        return False

    normalized_path = relative_path.replace("\\", "/")
    if _has_windows_drive_prefix(normalized_path):
        return False

    segments = normalized_path.split("/")
    return ".." not in segments and not all(segment in ("", ".") for segment in segments)


def _validate_text_field(value: str, field_name: str, *, allow_pipe: bool = False) -> str:
    forbidden_chars = _FORBIDDEN_HEADER_CHARS if allow_pipe else _FORBIDDEN_FIELD_CHARS
    if any(character in forbidden_chars for character in value):
        raise ValueError(f"{field_name} contains forbidden control or delimiter characters.")

    return value


def _validate_non_negative_size(size: int, field_name: str) -> int:
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got {size!r}.")

    return size


def _parse_non_negative_int(raw_value: str) -> int | None:
    stripped_value = raw_value.strip()
    if stripped_value.isascii() and stripped_value.isdigit():
        return int(stripped_value)

    return None


def _parse_entry_size(raw_size: str) -> tuple[bool, int]:
    if not raw_size:
        return (True, 0)

    parsed_size = _parse_non_negative_int(raw_size)
    return (parsed_size is not None, parsed_size if parsed_size is not None else 0)


def _parse_pipe_fields(line: str) -> dict[str, str]:
    parsed_fields: dict[str, str] = {}
    for raw_segment in line.split("|"):
        segment = raw_segment.strip()
        colon_index = segment.find(":")
        if colon_index <= 0:
            continue

        field_key = segment[:colon_index].strip().lower()
        field_value = segment[colon_index + 1 :].strip()
        if field_key not in parsed_fields:
            parsed_fields[field_key] = field_value

    return parsed_fields


def _read_regular_text_nofollow(
    path: Path,
    *,
    encoding: str = "utf-8-sig",
    max_bytes: int = _MAX_SIDECAR_BYTES,
) -> str | None:
    try:
        link_stat = os.lstat(path)
        if not stat.S_ISREG(link_stat.st_mode):
            return None

        descriptor = os.open(path, _READ_NOFOLLOW_FLAGS)
    except (OSError, ValueError):
        return None

    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise

    try:
        with stream:
            file_stat = os.fstat(stream.fileno())
            if not stat.S_ISREG(file_stat.st_mode) or (
                file_stat.st_ino != 0
                and link_stat.st_ino != 0
                and (file_stat.st_ino != link_stat.st_ino or file_stat.st_dev != link_stat.st_dev)
            ):
                return None

            raw_bytes = stream.read(max_bytes + 1)
    except OSError:
        return None

    if len(raw_bytes) > max_bytes:
        return None

    try:
        return raw_bytes.decode(encoding)
    except UnicodeDecodeError:
        return None


def compute_crc32_hex(file_path: str | Path, chunk_size: int = 65536) -> str:
    resolved_chunk_size = _validate_chunk_size(chunk_size)
    target_path = Path(file_path)
    _assert_regular_mode(os.stat(target_path).st_mode, target_path)
    crc32_value = 0
    with target_path.open("rb") as stream:
        _assert_regular_mode(os.fstat(stream.fileno()).st_mode, target_path)
        while chunk := stream.read(resolved_chunk_size):
            crc32_value = zlib.crc32(chunk, crc32_value)

    return f"{crc32_value & 0xFFFFFFFF:08X}"


def compute_file_hashes(file_path: str | Path, chunk_size: int = 65536) -> FileHashDigest:
    resolved_chunk_size = _validate_chunk_size(chunk_size)
    target_path = Path(file_path)
    _assert_regular_mode(os.stat(target_path).st_mode, target_path)
    crc32_value = 0
    md5_hasher = hashlib.md5(usedforsecurity=False)
    sha1_hasher = hashlib.sha1(usedforsecurity=False)
    sha256_hasher = hashlib.sha256()
    total_bytes = 0
    with target_path.open("rb") as stream:
        _assert_regular_mode(os.fstat(stream.fileno()).st_mode, target_path)
        while chunk := stream.read(resolved_chunk_size):
            total_bytes += len(chunk)
            crc32_value = zlib.crc32(chunk, crc32_value)
            md5_hasher.update(chunk)
            sha1_hasher.update(chunk)
            sha256_hasher.update(chunk)

    return FileHashDigest(
        size_bytes=total_bytes,
        crc32=f"{crc32_value & 0xFFFFFFFF:08X}",
        md5=md5_hasher.hexdigest().upper(),
        sha1=sha1_hasher.hexdigest().upper(),
        sha256=sha256_hasher.hexdigest().upper(),
    )


def get_hash_sidecar_path(target_path: str | Path) -> Path:
    raw_path = os.fspath(target_path)
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError(f"Invalid sidecar target path: {target_path!r}.")

    return Path(f"{raw_path}.hash")


def normalize_relative_paths_stripping_single_wrapper(entries: Sequence[HashSidecarEntry]) -> list[HashSidecarEntry]:
    if not entries:
        return []

    normalized_entries = [
        HashSidecarEntry(
            entry.relative_path.replace("\\", "/").lstrip("/"),
            entry.size,
            entry.crc32,
            entry.md5,
            entry.sha1,
        )
        for entry in entries
    ]
    shared_wrapper: str | None = None
    for entry in normalized_entries:
        slash_index = entry.relative_path.find("/")
        if slash_index <= 0 or slash_index == len(entry.relative_path) - 1:
            return normalized_entries

        first_segment = entry.relative_path[:slash_index]
        lower_segment = first_segment.lower()
        if (
            first_segment in (".", "..")
            or _has_windows_drive_prefix(first_segment)
            or lower_segment in _RESERVED_WRAPPER_FOLDERS_LOWER
            or lower_segment.startswith(("disc ", "disk ", "cd"))
        ):
            return normalized_entries

        if shared_wrapper is None:
            shared_wrapper = first_segment
        elif shared_wrapper.lower() != lower_segment:
            return normalized_entries

    if not shared_wrapper:
        return normalized_entries

    prefix_length = len(shared_wrapper) + 1
    return [
        HashSidecarEntry(entry.relative_path[prefix_length:], entry.size, entry.crc32, entry.md5, entry.sha1)
        for entry in normalized_entries
    ]


def compute_composite_folder_sha1(entries: Iterable[HashSidecarEntry]) -> str:
    sorted_entries = sorted(entries, key=lambda entry: entry.relative_path.replace("\\", "/").lower())
    manifest_lines = []
    for entry in sorted_entries:
        normalized_path = entry.relative_path.replace("\\", "/")
        manifest_lines.append(f"{normalized_path}|{entry.size}|{entry.crc32.upper()}\n")

    return hashlib.sha1("".join(manifest_lines).encode("utf-8"), usedforsecurity=False).hexdigest().upper()


def format_hash_sidecar(
    title: str,
    entries: Sequence[HashSidecarEntry],
    *,
    composite_sha1: str | None = None,
    container: tuple[str, int, str, str, str] | None = None,
) -> str:
    _validate_text_field(title, "title", allow_pipe=True)
    if composite_sha1 is not None:
        _validate_text_field(composite_sha1, "composite_sha1")

    generated_at_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if composite_sha1 and composite_sha1.strip():
        clean_composite_sha1 = composite_sha1.strip().upper()
        total_size = sum(_validate_non_negative_size(entry.size, "entry.size") for entry in entries)
        lines = [
            "# Housekeeping Folder Composite Checksum",
            "# SchemaVersion: 1",
            f"# Folder: {title}",
            f"# TotalFiles: {len(entries)}",
            f"# Generated: {generated_at_utc}",
            "",
            f"TOTAL_FILES: {len(entries)}",
            f"TOTAL_SIZE: {total_size}",
            f"COMPOSITE_SHA1: {clean_composite_sha1}",
        ]
        sorted_entries = sorted(entries, key=lambda entry: entry.relative_path.replace("\\", "/").lower())
        for entry in sorted_entries:
            normalized_path = _validate_text_field(entry.relative_path.replace("\\", "/"), "entry.relative_path")
            crc32_hex = _validate_text_field(entry.crc32.upper(), "entry.crc32")
            lines.append(f"ENTRY: {normalized_path} | SIZE: {entry.size} | CRC32: {crc32_hex}")

        return "\n".join(lines) + "\n"

    normalized_entries = (
        normalize_relative_paths_stripping_single_wrapper(entries) if len(entries) > 1 else list(entries)
    )
    lines = [
        "# Housekeeping Checksum Sidecar",
        "# SchemaVersion: 1",
        f"# Title: {title}",
    ]
    if len(normalized_entries) > 1:
        lines.append(f"# TotalFiles: {len(normalized_entries)}")

    if container is not None and container[4].strip():
        container_name, container_size, container_crc32, container_md5, container_sha1 = container
        clean_container_name = _validate_text_field(container_name, "container_file_name")
        clean_container_size = _validate_non_negative_size(container_size, "container_size")
        clean_container_crc32 = _validate_text_field(container_crc32.upper(), "container_crc32")
        clean_container_md5 = _validate_text_field(container_md5.upper(), "container_md5")
        clean_container_sha1 = _validate_text_field(container_sha1.upper(), "container_sha1")
        lines.append(
            f"# Container: {clean_container_name} | SIZE: {clean_container_size} | "
            f"CRC32: {clean_container_crc32} | MD5: {clean_container_md5} | SHA1: {clean_container_sha1}"
        )

    lines.extend([f"# Generated: {generated_at_utc}", ""])
    for entry in normalized_entries:
        normalized_path = _validate_text_field(entry.relative_path.replace("\\", "/"), "entry.relative_path")
        entry_size = _validate_non_negative_size(entry.size, "entry.size")
        crc32_hex = _validate_text_field(entry.crc32.upper(), "entry.crc32")
        md5_hex = _validate_text_field(entry.md5.upper(), "entry.md5")
        sha1_hex = _validate_text_field(entry.sha1.upper(), "entry.sha1")
        lines.append(
            f"FILE: {normalized_path} | SIZE: {entry_size} | CRC32: {crc32_hex} | MD5: {md5_hex} | SHA1: {sha1_hex}"
        )

    return "\n".join(lines) + "\n"


def parse_hash_sidecar(text: str, outer_name: str = "") -> HashSidecarDocument | None:
    if not isinstance(text, str):
        return None

    cleaned_text = text.removeprefix("\ufeff")
    if not cleaned_text or "\x00" in cleaned_text or not cleaned_text.strip():
        return None

    document = HashSidecarDocument()
    normalized_outer_name = outer_name.replace("\\", "/") if outer_name else ""
    outer_file_name = Path(normalized_outer_name).name.lower() if normalized_outer_name else ""
    outer_is_archive = Path(normalized_outer_name).suffix.lower() in _ARCHIVE_EXTENSIONS if outer_file_name else False
    for raw_line in cleaned_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        lower_line = line.lower()
        if lower_line.startswith("# title:"):
            document.title = line[len("# Title:") :].strip()
        elif lower_line.startswith("# folder:"):
            document.title = line[len("# Folder:") :].strip()
            document.is_composite_folder = True
        elif lower_line.startswith("# totalfiles:") and document.total_files_header <= 0:
            parsed_total = _parse_non_negative_int(line[len("# TotalFiles:") :])
            if parsed_total is not None:
                document.total_files_header = parsed_total
        elif lower_line.startswith("total_files:"):
            document.is_composite_folder = True
            parsed_total = _parse_non_negative_int(line[len("TOTAL_FILES:") :])
            if parsed_total is not None:
                document.total_files_header = parsed_total
        elif lower_line.startswith("total_size:"):
            document.is_composite_folder = True
            parsed_total_size = _parse_non_negative_int(line[len("TOTAL_SIZE:") :])
            if parsed_total_size is not None:
                document.total_size_header = parsed_total_size
        elif lower_line.startswith("# container:"):
            fields = _parse_pipe_fields(line)
            size_valid, container_size = _parse_entry_size(fields.get("size", ""))
            if not size_valid:
                return None

            document.container_file_name = fields.get("# container", "")
            document.container_size = container_size
            document.container_crc32 = fields.get("crc32", "").upper()
            document.container_md5 = fields.get("md5", "").upper()
            document.container_sha1 = fields.get("sha1", "").upper()
        elif lower_line.startswith("composite_sha1:"):
            document.is_composite_folder = True
            document.composite_sha1 = line[len("COMPOSITE_SHA1:") :].strip().upper()
        elif lower_line.startswith(("file:", "entry:")):
            is_composite_entry = lower_line.startswith("entry:")
            if is_composite_entry:
                document.is_composite_folder = True

            fields = _parse_pipe_fields(line)
            relative_path = fields.get("entry" if is_composite_entry else "file", "")
            if not relative_path:
                continue

            if not _is_safe_relative_path(relative_path):
                return None

            size_valid, entry_size = _parse_entry_size(fields.get("size", ""))
            if not size_valid:
                return None

            document.files.append(
                HashSidecarEntry(
                    relative_path=relative_path,
                    size=entry_size,
                    crc32=fields.get("crc32", "").upper(),
                    md5=fields.get("md5", "").upper(),
                    sha1=fields.get("sha1", "").upper(),
                )
            )

    if outer_is_archive and not document.is_composite_folder and len(document.files) == 1:
        single_entry = document.files[0]
        entry_path = Path(single_entry.relative_path.replace("\\", "/"))
        if entry_path.name.lower() == outer_file_name or entry_path.suffix.lower() in _ARCHIVE_EXTENSIONS:
            document.is_legacy_outer_archive_hash = True
            if not document.container_sha1:
                document.container_file_name = single_entry.relative_path
                document.container_size = single_entry.size
                document.container_crc32 = single_entry.crc32
                document.container_md5 = single_entry.md5
                document.container_sha1 = single_entry.sha1

            document.files.clear()

    has_payload = bool(document.files or document.composite_sha1 or document.container_sha1)
    return document if has_payload else None


def read_hash_sidecar(sidecar_path: str | Path, outer_name: str = "") -> HashSidecarDocument | None:
    target_path = Path(sidecar_path)
    content = _read_regular_text_nofollow(target_path)
    if content is None:
        return None

    target_outer = outer_name or (target_path.stem if target_path.suffix.lower() == ".hash" else target_path.name)
    return parse_hash_sidecar(content, target_outer)


def write_hash_sidecar_atomic(sidecar_path: str | Path, content: str) -> Path:
    target_path = Path(sidecar_path)
    atomic_write_text(target_path, content)
    return target_path


def read_archive_hashes_json(json_path: str | Path) -> dict[str, Any] | None:
    target_path = Path(json_path)
    try:
        link_stat = os.lstat(target_path)
    except (OSError, ValueError):
        return None

    if not stat.S_ISREG(link_stat.st_mode):
        return None

    return try_read_json_dict(target_path)


def write_archive_hashes_json_atomic(json_path: str | Path, payload: Mapping[str, Any]) -> Path:
    target_path = Path(json_path)
    atomic_write_json(target_path, dict(payload), indent=2, ensure_ascii=False)
    return target_path


__all__ = [
    "DirectoryHkLock",
    "FileHashDigest",
    "HashFilePlacement",
    "HashSidecarDocument",
    "HashSidecarEntry",
    "compute_composite_folder_sha1",
    "compute_crc32_hex",
    "compute_file_hashes",
    "format_hash_sidecar",
    "get_hash_sidecar_path",
    "has_active_foreign_lock_in_directory",
    "is_active_foreign_hklock",
    "is_temporary_or_partial_filename",
    "normalize_relative_paths_stripping_single_wrapper",
    "parse_hash_sidecar",
    "read_archive_hashes_json",
    "read_hash_sidecar",
    "release_directory_hklock",
    "try_acquire_directory_hklock",
    "write_archive_hashes_json_atomic",
    "write_hash_sidecar_atomic",
]
