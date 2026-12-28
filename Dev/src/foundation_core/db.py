# @module: foundation_core.db
# @purpose: SQLite WAL and read-only URI connections, atomic PRAGMA user_version migrations, VACUUM INTO snapshots,
#           and corrupt database recovery.
# @depends-on: collections.abc, contextlib, os, pathlib, sqlite3, stat, time, ._io
# @exports: open_wal_sqlite, recover_corrupt_sqlite, split_sql_statements, verify_snapshot_integrity,
#           vacuum_backup_sqlite, SqliteSchemaMigrationRunner

from __future__ import annotations

import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from ._io import _fsync_dir_best_effort, _open_temp_sibling, _replace_with_retry

__all__ = [
    "SqliteSchemaMigrationRunner",
    "open_wal_sqlite",
    "recover_corrupt_sqlite",
    "split_sql_statements",
    "vacuum_backup_sqlite",
    "verify_snapshot_integrity",
]

_SIDECAR_SUFFIXES_TO_QUARANTINE: tuple[str, ...] = ("-wal", "-journal")


def _validate_database_path(db_path: str | os.PathLike[str]) -> Path:
    if not isinstance(db_path, (str, os.PathLike)):
        raise TypeError("db_path must be a string or path-like object.")

    raw_path = os.fspath(db_path)
    if not isinstance(raw_path, str):
        raise TypeError("db_path must resolve to a string path.")

    cleaned_path = raw_path.strip()
    if not cleaned_path or "\x00" in cleaned_path:
        raise ValueError("db_path must be a non-empty path without null bytes.")

    return Path(cleaned_path).resolve()


def _validate_busy_timeout_ms(busy_timeout_ms: int) -> int:
    if isinstance(busy_timeout_ms, bool) or not isinstance(busy_timeout_ms, int):
        raise TypeError("busy_timeout_ms must be an integer.")

    return max(1000, busy_timeout_ms)


def _validate_migration_version(version: int, context: str = "migration") -> int:
    if isinstance(version, bool) or not isinstance(version, int):
        raise TypeError(f"{context} version must be an integer.")
    if version < 1:
        raise ValueError(f"{context} version must be >= 1, got {version}.")

    return version


def _is_query_only(connection: sqlite3.Connection) -> bool:
    row = connection.execute("PRAGMA query_only;").fetchone()
    return bool(row and int(row[0]))


def _move_no_clobber(source_path: Path, destination_path: Path) -> None:
    if os.name == "nt":
        delay_seconds = 0.005
        for attempt_index in range(5):
            try:
                os.rename(source_path, destination_path)
                return
            except PermissionError as error:
                win_error = getattr(error, "winerror", None)
                if win_error not in (5, 32) or attempt_index == 4:
                    raise

                time.sleep(delay_seconds)
                delay_seconds *= 2
        return

    os.link(source_path, destination_path)
    os.unlink(source_path)


def _quarantine_file_no_clobber(source_path: Path, destination_prefix: str) -> Path:
    candidate_path = source_path.with_name(destination_prefix)
    for attempt_index in range(8):
        try:
            _move_no_clobber(source_path, candidate_path)
            return candidate_path
        except FileExistsError:
            candidate_path = source_path.with_name(f"{destination_prefix}_{os.urandom(4).hex()}")
            if attempt_index == 7:
                raise

    raise FileExistsError(f"Unable to allocate unique quarantine path for '{source_path}'.")


def _unlink_with_retry(target_path: Path) -> None:
    delay_seconds = 0.005
    for attempt_index in range(5):
        try:
            target_path.unlink(missing_ok=True)
            return
        except PermissionError as error:
            win_error = getattr(error, "winerror", None)
            if os.name != "nt" or win_error not in (5, 32) or attempt_index == 4:
                raise

            time.sleep(delay_seconds)
            delay_seconds *= 2


def open_wal_sqlite(
    db_path: str | Path,
    busy_timeout_ms: int = 15000,
    *,
    read_only: bool = False,
) -> sqlite3.Connection:
    target_path = _validate_database_path(db_path)
    clamped_timeout_ms = _validate_busy_timeout_ms(busy_timeout_ms)
    timeout_seconds = max(5.0, clamped_timeout_ms / 1000.0)

    if read_only:
        connection = sqlite3.connect(f"{target_path.as_uri()}?mode=ro", uri=True, timeout=timeout_seconds)
        try:
            connection.execute(f"PRAGMA busy_timeout = {clamped_timeout_ms};")
            connection.execute("PRAGMA query_only = ON;")
            connection.execute("PRAGMA foreign_keys = ON;")
            connection.execute("PRAGMA temp_store = MEMORY;")
            return connection
        except BaseException:
            connection.close()
            raise

    target_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(target_path), timeout=timeout_seconds)
    try:
        connection.execute(f"PRAGMA busy_timeout = {clamped_timeout_ms};")
        connection.execute("PRAGMA journal_mode = WAL;")
        connection.execute("PRAGMA synchronous = NORMAL;")
        connection.execute("PRAGMA foreign_keys = ON;")
        connection.execute("PRAGMA cache_size = -65536;")
        connection.execute("PRAGMA temp_store = MEMORY;")
        return connection
    except BaseException:
        connection.close()
        raise


def recover_corrupt_sqlite(db_path: str | Path) -> Path | None:
    target_path = _validate_database_path(db_path)
    try:
        file_info = os.lstat(target_path)
    except FileNotFoundError:
        return None

    if not stat.S_ISREG(file_info.st_mode):
        raise ValueError(f"Cannot recover non-regular database path '{target_path}'.")

    timestamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    quarantined_path = _quarantine_file_no_clobber(target_path, f"{target_path.name}.corrupt.{timestamp}")
    quarantine_suffix = quarantined_path.name[len(target_path.name) :]

    for sidecar_suffix in _SIDECAR_SUFFIXES_TO_QUARANTINE:
        sidecar_path = target_path.with_name(target_path.name + sidecar_suffix)
        try:
            sidecar_info = os.lstat(sidecar_path)
        except FileNotFoundError:
            continue

        if stat.S_ISREG(sidecar_info.st_mode):
            _quarantine_file_no_clobber(sidecar_path, f"{sidecar_path.name}{quarantine_suffix}")

    shared_memory_path = target_path.with_name(target_path.name + "-shm")
    _unlink_with_retry(shared_memory_path)
    _fsync_dir_best_effort(target_path.parent)
    return quarantined_path


def _advance_past_quoted(sql_script: str, start_index: int, closing_char: str, allow_doubled_escape: bool) -> int:
    script_length = len(sql_script)
    index = start_index + 1
    while index < script_length:
        if sql_script[index] == closing_char:
            if allow_doubled_escape and index + 1 < script_length and sql_script[index + 1] == closing_char:
                index += 2
                continue

            return index + 1

        index += 1

    return script_length


def split_sql_statements(sql_script: str) -> list[str]:
    statements: list[str] = []
    script_length = len(sql_script)
    statement_start = 0
    character_index = 0
    has_sql_code = False

    while character_index < script_length:
        current_char = sql_script[character_index]
        next_char = sql_script[character_index + 1] if character_index + 1 < script_length else ""

        if current_char == "-" and next_char == "-":
            newline_index = sql_script.find("\n", character_index + 2)
            character_index = script_length if newline_index == -1 else newline_index + 1
            continue

        if current_char == "/" and next_char == "*":
            block_end = sql_script.find("*/", character_index + 2)
            character_index = script_length if block_end == -1 else block_end + 2
            continue

        if current_char in ("'", '"', "`"):
            has_sql_code = True
            character_index = _advance_past_quoted(sql_script, character_index, current_char, allow_doubled_escape=True)
            continue

        if current_char == "[":
            has_sql_code = True
            character_index = _advance_past_quoted(sql_script, character_index, "]", allow_doubled_escape=False)
            continue

        if current_char == ";":
            candidate_sql = sql_script[statement_start : character_index + 1]
            if sqlite3.complete_statement(candidate_sql):
                cleaned_statement = candidate_sql.strip()
                if has_sql_code and cleaned_statement:
                    statements.append(cleaned_statement)

                statement_start = character_index + 1
                has_sql_code = False
            character_index += 1
            continue

        if not current_char.isspace():
            has_sql_code = True

        character_index += 1

    trailing_fragment = sql_script[statement_start:].strip()
    if has_sql_code and trailing_fragment:
        raise ValueError(f"Incomplete trailing SQL statement in migration: {trailing_fragment}")

    return statements


def verify_snapshot_integrity(snapshot_path: str | Path) -> None:
    resolved_path = _validate_database_path(snapshot_path)
    connection = open_wal_sqlite(resolved_path, read_only=True)
    try:
        integrity_rows = connection.execute("PRAGMA integrity_check;").fetchall()
    finally:
        connection.close()

    if integrity_rows != [("ok",)]:
        raise RuntimeError(f"Snapshot integrity check failed for '{resolved_path}': {integrity_rows!r}")


def vacuum_backup_sqlite(
    conn: sqlite3.Connection,
    snapshot_path: str | Path,
    *,
    verify: bool = True,
) -> Path:
    if conn.in_transaction:
        raise RuntimeError("Cannot run vacuum_backup_sqlite while a transaction is active.")
    if _is_query_only(conn):
        raise RuntimeError("Cannot run vacuum_backup_sqlite on a query_only connection.")

    target_path = _validate_database_path(snapshot_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path, temp_descriptor = _open_temp_sibling(target_path, mode=0o600)
    os.close(temp_descriptor)
    replaced = False

    try:
        conn.execute("VACUUM INTO ?;", (str(temp_path),))
        if verify:
            verify_snapshot_integrity(temp_path)

        _replace_with_retry(temp_path, target_path)
        replaced = True
        _fsync_dir_best_effort(target_path.parent)
    finally:
        if not replaced:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)

    return target_path


class SqliteSchemaMigrationRunner:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        if not self.conn.in_transaction and not _is_query_only(self.conn):
            self._bridge_legacy_version_if_needed()

    def _legacy_table_max_version(self) -> int:
        table_exists_row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_foundation_schema_migrations';"
        ).fetchone()
        if not table_exists_row:
            return 0

        version_row = self.conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM _foundation_schema_migrations;"
        ).fetchone()
        return int(version_row[0]) if version_row and version_row[0] is not None else 0

    def _bridge_legacy_version_if_needed(self) -> None:
        if _is_query_only(self.conn):
            return

        user_version = int(self.conn.execute("PRAGMA user_version;").fetchone()[0])
        if user_version == 0 and (legacy_version := self._legacy_table_max_version()) > 0:
            self.conn.execute(f"PRAGMA user_version = {legacy_version};")

    def current_version(self) -> int:
        user_version = int(self.conn.execute("PRAGMA user_version;").fetchone()[0])
        if user_version > 0:
            return user_version

        return self._legacy_table_max_version()

    def apply_migrations(
        self,
        migrations: list[tuple[int, str, Callable[[sqlite3.Connection], None]]],
    ) -> int:
        seen_versions: set[int] = set()
        validated_migrations: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = []
        for raw_version, description, callback in migrations:
            version = _validate_migration_version(raw_version, context="Migration")
            if version in seen_versions:
                raise ValueError(f"Duplicate migration version {version}.")

            seen_versions.add(version)
            validated_migrations.append((version, description, callback))

        current = self.current_version()
        pending_migrations = [
            entry for entry in sorted(validated_migrations, key=lambda item: item[0]) if entry[0] > current
        ]
        if not pending_migrations:
            return current
        if _is_query_only(self.conn):
            raise RuntimeError("Cannot apply migrations on a query_only connection.")

        self._bridge_legacy_version_if_needed()
        for version, _description, callback in pending_migrations:
            self._run_atomic_step(
                version, lambda _connection, migration_callback=callback: migration_callback(self.conn)
            )
            current = version

        return current

    def apply_sql_migrations(self, migrations_dir: str | Path) -> int:
        folder_path = _validate_database_path(migrations_dir)
        if not folder_path.exists():
            return self.current_version()
        if not folder_path.is_dir():
            raise NotADirectoryError(f"Migrations path is not a directory: '{folder_path}'.")

        candidates: list[tuple[int, Path]] = []
        seen_versions: set[int] = set()
        for sql_file_path in sorted(folder_path.glob("*.sql")):
            prefix = sql_file_path.name.split("_", 1)[0]
            if not (prefix.isascii() and prefix.isdigit()):
                continue

            resolved_sql_path = sql_file_path.resolve()
            if not resolved_sql_path.is_relative_to(folder_path):
                raise ValueError(f"SQL migration symlink escapes migrations directory: '{sql_file_path.name}'.")
            if not resolved_sql_path.is_file():
                continue

            version = _validate_migration_version(int(prefix), context=f"SQL migration '{sql_file_path.name}'")
            if version in seen_versions:
                raise ValueError(f"Duplicate SQL migration version {version}: '{sql_file_path.name}'.")

            seen_versions.add(version)
            candidates.append((version, resolved_sql_path))

        current = self.current_version()
        pending_candidates = [entry for entry in sorted(candidates, key=lambda item: item[0]) if entry[0] > current]
        if not pending_candidates:
            return current
        if _is_query_only(self.conn):
            raise RuntimeError("Cannot apply SQL migrations on a query_only connection.")

        self._bridge_legacy_version_if_needed()
        for version, sql_file_path in pending_candidates:
            statements = split_sql_statements(sql_file_path.read_text(encoding="utf-8-sig"))

            def _execute_file(
                connection: sqlite3.Connection,
                statements_to_run: list[str] = statements,
            ) -> None:
                for statement in statements_to_run:
                    connection.execute(statement)

            self._run_atomic_step(version, _execute_file)
            current = version

        return current

    def _run_atomic_step(self, version: int, step_callback: Callable[[sqlite3.Connection], None]) -> None:
        validated_version = _validate_migration_version(version, context="Migration")
        if getattr(self.conn, "autocommit", None) is False:
            raise RuntimeError("Cannot run atomic migrations when sqlite3 autocommit=False.")
        if self.conn.in_transaction:
            raise RuntimeError("Cannot run atomic migration while caller transaction is active.")

        try:
            self.conn.execute("BEGIN IMMEDIATE;")
            step_callback(self.conn)
            if not self.conn.in_transaction:
                raise RuntimeError(f"Migration version {validated_version} ended the transaction prematurely.")

            self.conn.execute(f"PRAGMA user_version = {validated_version};")
            self.conn.execute("COMMIT;")
        except BaseException:
            if self.conn.in_transaction:
                with suppress(sqlite3.Error):
                    self.conn.execute("ROLLBACK;")
            raise
