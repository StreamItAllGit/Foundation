# @module: foundation_core.tests.test_round3_fixes
# @purpose: Round 3 regression tests for pseudo_registry quarantine, run_sandbox_e2e arg splitting, and sidecars locks.
# @depends-on: datetime, json, os, pathlib, socket, sys, tempfile, time, unittest, foundation_core, run_sandbox_e2e
# @exports: TestRound3Fixes

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

DEV_ROOT = Path(__file__).resolve().parents[2]
for _path in (str(DEV_ROOT / "src"), str(DEV_ROOT / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import run_sandbox_e2e  # noqa: E402
from foundation_core.locks import utc_iso_ms  # noqa: E402
from foundation_core.pseudo_registry import JsonHivePlatformRegistry, PlatformRegistryHive  # noqa: E402
from foundation_core.sidecars_locks import _find_blocking_foreign_lock  # noqa: E402


class TestRound3Fixes(unittest.TestCase):
    def test_corrupt_hive_and_bak_quarantine_and_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sbx_root = Path(tmp) / "sbx"
            hive_path = sbx_root / "registry" / "registry.hive.json"
            bak_path = hive_path.with_name("registry.hive.json.bak")
            hive_path.parent.mkdir(parents=True, exist_ok=True)
            hive_path.write_text("{bad primary", encoding="utf-8")
            bak_path.write_text("{bad backup", encoding="utf-8")
            reg = JsonHivePlatformRegistry(hive_path, sbx_root, sbx_root / "locks" / "registry.hive.lock")
            with self.assertRaises(RuntimeError):
                _ = reg.get_value(PlatformRegistryHive.CURRENT_USER, r"Software\X", "Y")
            self.assertFalse(hive_path.exists())
            self.assertFalse(bak_path.exists())
            self.assertGreaterEqual(len(list(hive_path.parent.glob("registry.hive.json*.corrupt.*"))), 2)

    def test_run_sandbox_e2e_split_cli_args_preserves_windows_backslashes(self) -> None:
        if os.name == "nt":
            parsed = run_sandbox_e2e._split_cli_args(r'--install-dir "D:\My Apps\PaperGrid" --flag="C:\Foo Bar\x.exe"')
            self.assertEqual(parsed, ["--install-dir", r"D:\My Apps\PaperGrid", r"--flag=C:\Foo Bar\x.exe"])
            with self.assertRaises(ValueError):
                run_sandbox_e2e._split_cli_args(r'--install-dir "D:\Unclosed')

    def test_transient_os_error_on_hive_does_not_quarantine_valid_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sbx_root = Path(tmp) / "sbx"
            hive_path = sbx_root / "registry" / "registry.hive.json"
            hive_path.parent.mkdir(parents=True, exist_ok=True)
            hive_path.write_text('{"registryHives":{"HKCU":{},"HKLM":{},"HKCR":{}}}', encoding="utf-8")
            reg = JsonHivePlatformRegistry(hive_path, sbx_root, sbx_root / "locks" / "registry.hive.lock")
            real_open = os.open

            def _busy_open(path: object, flags: int, mode: int = 0o777) -> int:
                if Path(os.fspath(path)) == hive_path:
                    raise PermissionError("busy")
                return real_open(path, flags, mode)

            with (
                mock.patch("foundation_core.pseudo_registry.os.open", side_effect=_busy_open),
                self.assertRaises(RuntimeError),
            ):
                _ = reg.get_value(PlatformRegistryHive.CURRENT_USER, r"Software\X", "Y")
            self.assertTrue(hive_path.exists())
            self.assertEqual(list(hive_path.parent.glob("*.corrupt.*")), [])

    def test_sidecars_reclaim_passes_stale_max_age(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_file = root / ".other_999999.hklock"
            now = datetime.now(UTC)
            lock_file.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "hostName": os.environ.get("COMPUTERNAME") or socket.gethostname(),
                        "acquiredAtUtc": utc_iso_ms(now - timedelta(hours=3)),
                        "heartbeatAtUtc": utc_iso_ms(now),
                        "expiresAtUtc": utc_iso_ms(now + timedelta(hours=1)),
                    }
                ),
                encoding="utf-8",
            )
            old_mtime = time.time() - 6000.0
            os.utime(lock_file, (old_mtime, old_mtime))
            blocked, _ = _find_blocking_foreign_lock(root)
            self.assertFalse(blocked)
            self.assertFalse(lock_file.exists())


if __name__ == "__main__":
    unittest.main()
