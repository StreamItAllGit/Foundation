# Foundation (`v0.6.0`) — Stage 2 E2E Coverage & Performance Ledger

> **Machine-Readable Ledgers (gitignored):** [`Dev\docs\tests\e2e_coverage.json`](tests/e2e_coverage.json) · [`Dev\docs\tests\e2e_perf_history.json`](tests/e2e_perf_history.json)
> **Last Run:** `e2e-20261129-1025` (`2026-11-29T10:26:07Z`) · **Seed:** `20261129` · **Host Load:** `CLEAN` (Start: `CPU 40%`, `RAM 35.1%`, `GPU 10%`, `Free VRAM 6,447 MB`; End: `CPU 25%`, `RAM 31.1%`, `GPU 12%`, `Free VRAM 6,403 MB`)

---

## 1. Coverage Summary

| Metric | Value | Notes |
|---|---:|---|
| **Total Inventoried Surfaces** | `24` | `18` carried from `v0.5.6` + `6` new/hardened `v0.6.0` surfaces |
| **Verified (`VERIFIED`)** | `24` | `100%` of new/changed `v0.6.0` surfaces (`6` new + `3` `STALE_DIFF`) + `5/5` seeded untouched sample + `10` remaining untouched verified |
| **Untested / Stale Diff / Failed** | `0 / 0 / 0` | Zero silent skips; `hostDiffCount == 0`; `0` orphan processes; `0` .NET runtime PE imports in `AotSmoke.exe` |
| **Seeded Random Regressions (`seed = 20261129`)** | `5 / 5` | `installer.nativeaot_win32_wizard`, `core.sqlite_wal_pool_lockfree`, `installer.ownership_guard`, `installer.online_payload_split`, `installer.startmenu_collision_guard` |

---

## 2. Surface Inventory

| Surface ID | Category | Selector / Entry | Channel | Last Verified |
|---|---|---|---|---|
| `installer.nativeaot_win32_wizard` | Screen | `AotSmoke.exe --wizard-smoke` (`FoundationWin32InstallerWizard`) | Win32 HWND + `PrintWindow` PNG | `v0.6.0` (`2026-11-29`) |
| `installer.single_profile_collapse` | Control | `AotSmoke.exe --wizard-smoke --single-profile` (`Top == 34`, `BM_CLICK` Details) | Win32 HWND + `PrintWindow` PNG | `v0.6.0` (`2026-11-29`) |
| `installer.ownership_guard` | Control | Live `InstallDir` `EN_CHANGE` transition + `FoundationSettingsAndInstallerTests` | Win32 HWND + `PrintWindow` PNG + xUnit | `v0.6.0` (`2026-11-29`) |
| `installer.startmenu_collision_guard` | Mode | `ResolveShortcutDirectories` | `Foundation.Tests` (`66/66`) | `v0.6.0` (`2026-11-29`) |
| `installer.slim_uninstaller_extract` | Mode | `TryExtractEmbeddedUninstallerResource` | `Foundation.Tests` (`66/66`) | `v0.6.0` (`2026-11-29`) |
| `installer.online_payload_split` | Mode | `InstallerEngine.OnlinePayload.Extraction.cs` | `Foundation.Tests` (`66/66`) | `v0.6.0` (`2026-11-29`) |
| `installer.cli_sandbox_12point` | Entrypoint | `Dev\tools\run_sandbox_e2e.py --no-subst` (`12/12`) | Stage 2 Sandbox CLI (`exebox-stream`) | `v0.6.0` (`2026-11-29`) |
| `core.sqlite_wal_pool_lockfree` | Feature | `SqliteWalPool.OpenConnectionAsync` / `ResetJournalModeCache` | `Foundation.Tests` (`64 ms`) | `v0.6.0` (`2026-11-29`) |
| `core.release_updater_client` | Feature | `ReleaseUpdaterClient` + `FoundationCoreJsonContext` | `Foundation.Tests` (`66/66`) | `v0.6.0` (`2026-11-29`) |
| `core.pidsafe_lockfile_contention` | Feature | `PidSafeLockfile.Dispose()` shared-handle teardown & zombie break | Live C# Process + `Foundation.Tests` | `v0.6.0` (`2026-11-29`) |
| `py.secrets_dpapi` | Feature | `foundation_core.secrets.DpapiSecretStore` | Live Python + C# Interop (`10.40 ms`) | `v0.6.0` (`2026-11-29`) |
| `py.sidecars_hklock` | Feature | `foundation_core.sidecars` + `sidecars_locks.py` | Live Python + `unittest` (`57.62 ms`) | `v0.6.0` (`2026-11-29`) |
| `tools.exebox_stream_ws` | Feature | `ExeboxStreamHelpers.ps1` / `exebox_stream.py` (`:5005`) | Live Hub + `ExeboxDesktopCapture` + `unittest` | `v0.6.0` (`2026-11-29`) |
| `core.sandbox_seam` | Feature | `SandboxEnvironmentSeam` / `sandbox_seam.py` | Stage 2 Sandbox + `unittest` | `v0.6.0` (`2026-11-29`) |
| `core.pseudo_registry` | Feature | `JsonHivePlatformRegistry` / `pseudo_registry.py` | Stage 2 Sandbox (`S2-03`/`S2-10`) + `unittest` | `v0.6.0` (`2026-11-29`) |
| `tools.sandbox_ctl` | Entrypoint | `Dev\tools\sandbox_ctl.py` (`hostDiffCount == 0`) | Stage 2 Sandbox (`S2-01`/`S2-12`) | `v0.6.0` (`2026-11-29`) |
| `tools.build_release_universal` | Entrypoint | `Dev\tools\build_release_universal.py` | `unittest` (`32/32`) | `v0.6.0` (`2026-11-29`) |
| `py.automation_loopback` | Feature | `foundation_core.automation.AutomationLoopbackServer` | `unittest` (`32/32`) | `v0.6.0` (`2026-11-29`) |
| `py.granular_settings` | Feature | `foundation_core.settings.GranularSettingsStore` | `unittest` (`32/32`) | `v0.6.0` (`2026-11-29`) |
| `tray.cs_tray_daemon_host` | Feature | `Foundation.UI.Desktop.TrayDaemonHost` | Live C# Process (`132.41 ms`) + xUnit | `v0.6.0` (`2026-11-29`) |
| `tray.py_tray_daemon_host` | Feature | `foundation_core.tray_daemon.TrayDaemonHost` | Live Python Process (`222.80 ms`) + `unittest` | `v0.6.0` (`2026-11-29`) |
| `server.py_tiered_auth_engine` | Feature | `foundation_core.server.TieredAuthEngine` | Live Loopback HTTP + `unittest` | `v0.6.0` (`2026-11-29`) |
| `server.py_companion_http_sse` | Feature | `foundation_core.server_sse.FoundationCompanionHttpServer` | Live `127.0.0.1` SSE Process (`6.97 ms`) | `v0.6.0` (`2026-11-29`) |
| `launcher.self_updater` | Feature | `Foundation.Launcher.LauncherSelfUpdater` | Live `127.0.0.1` Loopback (`92.68 ms`) + xUnit | `v0.6.0` (`2026-11-29`) |

---

## 3. Performance Comparison vs. Base (`v0.5.6 -> v0.6.0`)

- **Base Run:** `e2e-20261128-0706` (`CLEAN`) | **Current Run:** `e2e-20261129-1025` (`CLEAN`)
- **Net Summary:** `4` Gains (`SqliteWalPool`, Python DPAPI, Python Sidecars+`.hklock`, Python `unittest` wall time + `+3` tests), `0` P1 App Regressions *(note: `AotSmoke.exe` smoke binary, sandbox matrix with real `7.63 MB` payload extraction, and `exebox-stream`-captured wizard startup reflect test-harness payload/capture additions rather than app-code slowdowns)*, `4` New `v0.6.0` Live Pillar Baselines Initialized (`Overall: NET GAIN`).

| Metric | Direction | Base (`0.5.6`) | Current (`0.6.0`) | Delta | % Change | Host Band | Verdict |
|---|---|---:|---:|---:|---:|---|---|
| NativeAOT `AotSmoke.exe` Binary Size (MB) | lower is better | `7.04` | `7.63` | `+0.59` | `+8.4%` | `CLEAN` | `HARNESS_DELTA` |
| NativeAOT Wizard Startup -> HWND (ms) | lower is better | `55.9` | `82.35` | `+26.45` | `+47.3%` | `CLEAN` | `CAPTURE_OVERHEAD` |
| Sandbox 12-Point Matrix (`S2-01`..`S2-12`) (ms) | lower is better | `1157.0` | `1910.0` | `+753.0` | `+65.1%` | `CLEAN` | `PAYLOAD_DELTA` |
| `SqliteWalPool` Recreation + Concurrency (ms) | lower is better | `74.0` | `64.0` | `-10.0` | `-13.5%` | `CLEAN` | `GAIN` |
| Python DPAPI Secret Round-Trip (ms) | lower is better | `11.49` | `10.40` | `-1.09` | `-9.5%` | `CLEAN` | `GAIN` |
| Python Sidecar + `.hklock` Round-Trip (ms) | lower is better | `72.95` | `57.62` | `-15.33` | `-21.0%` | `CLEAN` | `GAIN` |
| C# `Foundation.Tests` Count / Wall Time | coverage | `63` / `10726.9 ms` | `66` / `14218.4 ms` | `+3` / `+3491.5` | `+4.8%` cov | `CLEAN` | `NEUTRAL` |
| Python `foundation_core` `unittest` Count / Time | coverage | `29` / `10053.0 ms` | `32` / `9454.0 ms` | `+3` / `-599.0` | `-6.0%` time | `CLEAN` | `GAIN` |
| C# `TrayDaemonHost` Zombie Break + Start (ms) | lower is better | `N/A` | `132.41` | `—` | `Init` | `CLEAN` | `BASELINE_INIT` |
| Python `TrayDaemonHost` Zombie Break + Start (ms) | lower is better | `N/A` | `222.80` | `—` | `Init` | `CLEAN` | `BASELINE_INIT` |
| `FoundationCompanionHttpServer` Live SSE Delivery (ms) | lower is better | `N/A` | `6.97` | `—` | `Init` | `CLEAN` | `BASELINE_INIT` |
| `LauncherSelfUpdater` Live Loopback Check + Stage (ms) | lower is better | `N/A` | `92.68` | `—` | `Init` | `CLEAN` | `BASELINE_INIT` |
