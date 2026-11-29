# Foundation (`v0.6.0`) — Operations, Build & CLI Runbook

> **Audience:** Engineers maintaining `Foundation` itself or running `Dev\tools\*`, `sandbox_ctl.py`, `run_sandbox_e2e.py`, `ExeboxStreamHelpers.ps1` / `exebox_stream.py`, `Foundation.Automation`, `foundation_core`, or `StandardInstallerHost` CLIs.
> **Full Symbol Reference:** [Dev/docs/INTERFACES.md](INTERFACES.md) · **Integration Recipes:** [Dev/docs/USER_GUIDE.md](USER_GUIDE.md) · **Stage 2 E2E Coverage:** [Dev/docs/OPERATIONS.E2ECoverage.md](OPERATIONS.E2ECoverage.md)

---

## 1. Build & Verification (`Foundation.sln` + `foundation_core` + NativeAOT)

Open `Dev\Foundation.code-workspace` in VS Code / Antigravity for preconfigured `Dev\` + Project Root folders, `dotnet.defaultSolution`, build/test/scaffold-audit tasks, and recommended extensions.

| Command | Purpose | Verified `v0.6.0` Baseline |
|---|---|---|
| `dotnet test <PROJECTS_ROOT>\Foundation\Dev\Foundation.sln -c Release -p:TreatWarningsAsErrors=true` | Compiles all assemblies + runs all C# xUnit tests | `66/66` passed (`0` warnings across Release & Debug `/warnaserror`) |
| `python -B -m unittest discover -s Dev\tests\foundation_core -v` | Runs pure-stdlib Python `foundation_core` & tools tests | `32/32` passed (`0` warnings; incl. DPAPI, `.resolve()`, `TrayDaemonHost`, `TieredAuthEngine` parity & `401`/SSE disconnect) |
| `pytest Dev\tests\foundation_core -q` | Runs the same Python suite via Pytest | `32/32` passed (`0` warnings) |
| `dotnet publish Dev\src\Foundation.Installer\Foundation.Installer.csproj -c Release -r win-x64 -p:PublishAot=true -p:OptimizationPreference=Size -p:StripSymbols=true -p:InvariantGlobalization=true` | Publishes NativeAOT Win32 `Foundation.Installer` | `0` AOT/trim warnings; `0` `.NET` runtime DLL PE imports (`7.63 MB` standalone smoke EXE) |
| `python audit_scanner.py <PROJECTS_ROOT>\Foundation\Dev --format markdown` | Static SLOC, security & Dev Bible compliance scan | `P0: 0 / P1: 0 / P3: 0 / PY-003: 0` |
| `python Dev\tools\run_sandbox_e2e.py --no-subst ...` | Executes 12-point isolated Stage 2 sandbox matrix | `12/12` passed (`hostDiffCount == 0`) |

### MSBuild Post-Build Side Effect Note (`Foundation.UI.csproj`)
Building `Foundation.UI.csproj` with `-p:PublishFoundationSdk=true` copies `Web\` into `WebAssets\` and invokes `sync_foundation_sdk.py --version 0.6.0 --ui-version 0.6.0 --publish`. Keep `PublishFoundationSdk=false` during normal builds and read-only `/audit` sweeps.

---

## 2. SDK Publisher & Release Validator (`Dev\tools\`)

### 2.1 `sync_foundation_sdk.py` (`Dev\tools\sync_foundation_sdk.py`, `<= 260` raw lines)
| Flag | Default / Type | Description |
|---|---|---|
| `--publish` | bool | Publishes Release SDK artifacts (`Foundation.*.dll/.xml/.deps.json`, `@foundation/ui` `0.6.0`, `foundation_core` `0.6.0` incl. `secrets.py`, `sidecars.py`, `sidecars_locks.py`, `tray_daemon.py`, `server.py`, `server_sse.py`, `automation.py`, `Dev\tools\` incl. `ExeboxStreamHelpers.ps1` & `exebox_stream.py`) to `SharedLibs\Foundation\v<version>`, `Latest`, and `Builds\v<version>\app` (`app\LICENSE`, zero `AGENTS.md`), plus hardlink-safe 6-file `Releases\Latest\` (without loose `LICENSE`, delegating checksums to `generate_sha256sums`) unless `FOUNDATION_SKIP_RELEASE_ZIP` is set |
| `--sync-consumer` | `<ProjectRoot>` | Copies pinned SDK DLLs, `WebAssets`, and `foundation_core` into consumer `Dev\lib\` and removes only retired legacy test globs (`tools/verify_sandbox_universal.py`, `Foundation.Sandbox.*`, `*VisibleTest*`, `*InstallerSandboxContext*`) so `sandbox_seam.py`, `sandbox_ctl.py`, `run_sandbox_e2e.py`, `ExeboxStreamHelpers.ps1`, and `exebox_stream.py` survive |
| `--source-version` | `Latest` | Source folder inside `SharedLibs\Foundation\` (`Latest` or `v0.6.0`) |
| `--web-dir` | Path (optional) | Optional consumer frontend directory target for `WebAssets` |
| `--version` / `--ui-version` | `0.6.0` | Foundation SDK / `@foundation/ui` SemVer |
| `--configuration` | `Release` | Build configuration (`Release`/`Debug`) |

### 2.2 `build_release_universal.py` (`Dev\tools\build_release_universal.py`)
Writes `SHA256SUMS.txt` (lowercase SHA-256 hex) atomically via `_atomic_write_text` (`.tmp -> os.replace`) and unlinks destination `.zip`s before writing in `stage_sdk_release_zip()` so NTFS-hardlinked prior releases are never mutated in place.

| Argument / Flag | Required? | Description |
|---|---|---|
| `release_dir` | Positional (Yes) | Path to `Releases\v<Version>` or `Releases\Latest` to validate via `validate_release_bundle` (`validate_six_file_release_bundle`) as a strict 6-, 7-, or 8-file bundle |
| `--regen-sums` | Optional | Atomically regenerates lowercase `SHA256SUMS.txt` before validating the bundle |
| `--stage-sdk-zip <sdk_dir>` | Optional | Stages `Foundation-v<version>.zip` from `<sdk_dir>` into `release_dir` (requiring `--version <X.Y.Z>`) and atomically updates `SHA256SUMS.txt` |
| `--version <X.Y.Z>` | With `--stage-sdk-zip` | Version tag for staged `Foundation-v<version>.zip` |
| `--allow-sdk-zip` | Optional | Validates strictly 6 files (`Foundation-v<Version>.zip`, `README.md`, `FEATURES.md`, `RELEASE_NOTES.md`, `CHANGELOG.md`, `SHA256SUMS.txt` — loose `LICENSE` fails validation; mutually exclusive with `--allow-portable-zip`) |
| `--allow-portable-zip` | Optional | Validates strictly 7 files for app+portable releases (`*-Setup-v*.exe`, `*-Portable.zip`, `README.md`, `FEATURES.md`, `RELEASE_NOTES.md`, `CHANGELOG.md`, `SHA256SUMS.txt` — rejects loose subdirectories/extras, empty/corrupt archives, or any `*Setup*.exe` / `-Offline-Setup-` inside `*-Portable.zip`; auto-enabled when `*-Portable.zip` is present without `--allow-sdk-zip` or `--allow-dual-installer`) |
| `--allow-dual-installer` | Optional | Validates strictly 8 files for Dual Online+Offline+Portable releases (`*-Setup-v*.exe`, `*-Offline-Setup-v*.exe`, `*-Portable.zip`, `README.md`, `FEATURES.md`, `RELEASE_NOTES.md`, `CHANGELOG.md`, `SHA256SUMS.txt`, enforcing `_inspect_portable_zip` leak checks; auto-enabled when `*-Offline-Setup-v*.exe` is present) |

---

## 3. 4-Drive Sandbox Orchestrator, Stage 2 Runner & Live GUI Streaming

### 3.1 `sandbox_ctl.py` (`Dev\tools\sandbox_ctl.py`)
Resolves `SANDBOX_C_DRIVE`, `SANDBOX_D_DRIVE`, `SANDBOX_REMOVABLE_DRIVE`, `SANDBOX_DISC_DRIVE`, and `FOUNDATION_SANDBOX_ROOT` in order **`CLI -> process env -> Dev\.env -> %USERPROFILE%\.gemini\.secrets\.env`**, parsing `subst` output dynamically so already-mounted drives succeed idempotently and inferring `FOUNDATION_SANDBOX_ROOT` from `Path(subst_target).parent` if unset. Exits `3` on any host path or drive collision. Both C# (`SandboxEnvironmentSeam.TryToLongPath`, `KnownFolderPaths.GetHostFolderPath`) and Python (`sandbox_seam._to_long_path`, `resolve_known_folders`) normalize Windows 8.3 short paths via `GetLongPathNameW` and unmap redirected child-`USERPROFILE` `Desktop`/`Documents`/`AppData` folders before collision checks. `_scan_host_state()` excludes transient Drive sync folders (`.tmp.driveupload`, `.tmp.drivedownload`) and OS junk (`desktop.ini`, `Thumbs.db`, `ehthumbs.db`, `.DS_Store`, `._*`).

| Subcommand | Flags | Behavior |
|---|---|---|
| `init` | `--no-subst`, `--force-hive` | Creates `C`/`D`/`E`/`registry`/`locks`/`snapshots`/`runs`/`logs`, mounts `subst` drives, writes `schemaVersion: 2` `sandbox.manifest.json` (no `manifestType`) & `registry.baseline.json` -> `registry.hive.json` |
| `mount` | `--no-subst` | Idempotently mounts `SANDBOX_C_DRIVE`, `SANDBOX_D_DRIVE`, `SANDBOX_REMOVABLE_DRIVE` |
| `unmount-removable` / `remount-removable` | — | Runs `subst <Removable> /D` or remounts `<SandboxRoot>\E` for eject/retry tests |
| `mount-disc` / `unmount-disc` | `--iso <path>` | Mounts/dismounts an ISO via PowerShell `Mount-DiskImage`/`Dismount-DiskImage` or verifies pre-mounted `SANDBOX_DISC_DRIVE` |
| `status` | `--json` | Prints resolved paths, manifest/hive presence, and active mount states |
| `snapshot` / `diff-host` | `--name`, `--output`, `--baseline`, `--fail-on-diff` | Captures read-only host Desktop/Start Menu/Programs/`winreg` snapshot and diffs host state (`--fail-on-diff` exits `3` if `hostDiffCount > 0`) |
| `reset` | `--keep-runs`, `--no-subst` | Clears sandbox state (keeping `runs\` if `--keep-runs`) and restores `registry.hive.json` from `registry.baseline.json` |

Global flags accepted before or after subcommands: `--sandbox-root`, `--c-drive`, `--d-drive`, `--removable-drive`, `--disc-drive`, `--profile-dir`, `--env-file`.

### 3.2 `run_sandbox_e2e.py` (`Dev\tools\run_sandbox_e2e.py`)
Executes the 12-point Stage 2 sandbox matrix (`S2-01`..`S2-12`) with scrubbed child environments (`FOUNDATION_SANDBOX_ROOT`, `SANDBOX_*_DRIVE`, sandboxed `USERPROFILE`/`LOCALAPPDATA`/`APPDATA`/`TEMP`/`TMP`, `FOUNDATION_SUPPRESS_MODALS=1`, `APP_ISOLATED_TEST` stripped, and case-insensitive OS keys `SystemDrive`, `ProgramData`, `ProgramFiles`, `ProgramFiles(x86)`, `CommonProgramFiles`, `CommonProgramFiles(x86)`, `ALLUSERSPROFILE`, `PUBLIC` preserved via `_env_lookup_ci`) and emits a 25-key JSON receipt under `<SandboxRoot>\runs\<appId>-v<Ver>-<ts>.json`.

| Flag | Purpose |
|---|---|
| `--app-id`, `--version`, `--installer` | Target app slug, SemVer, and setup `.exe`/script |
| `--payload`, `--offline-bundle`, `--installer-args`, `--upgrade-installer`, `--upgrade-payload`, `--uninstaller` | Optional payload, `--offline-bundle` (forwarded in `S2-02`/`S2-09`), upgrade, and uninstaller overrides |
| `--install-dir`, `--exe-rel`, `--probe-arg` / `--app-probe-args` | Target install dir inside sandbox (`<SandboxDDrive>\Programs\<appId>` default) and CLI boot probe |
| `--missing-file-arg`, `--missing-file-hook`, `--missing-file-expected-exit` | Missing-file standby/error-recovery check (`S2-06`) |
| `--disc-iso`, `--disc-verify-hook` | Virtual optical ISO verification (`S2-08`) |
| `--receipt-out`, `--timeout-seconds`, `--no-subst` | Receipt path override, child timeout (`120s`), and non-subst test flag |

### 3.3 Live GUI WebSocket Test Viewer Hub (`ExeboxStreamHelpers.ps1` & `exebox_stream.py`, `http://127.0.0.1:5005`)
Shared desktop preflight and `exebox-stream` WebSocket Test Viewer Hub (`http://127.0.0.1:5005`) streaming wrappers (with 100% backward-compatible legacy VLC UDP `5004` shims) for Stage 2 GUI runs; see [OPERATIONS.E2ECoverage.md](OPERATIONS.E2ECoverage.md) for verified surface coverage and performance history:
- PowerShell (`Dev\tools\ExeboxStreamHelpers.ps1`): `Get-ExeboxDesktopName` (`GetThreadDesktop` truthfulness), `Get-ExeboxHubHealth`, `Test-ExeboxViewerActive`, `Initialize-ExeboxTestViewerPreflight` (never launches `Test Viewer.lnk` inside `WinSta0\exebox-*`), `Start-ExeboxDesktopStream`, `Attach-ExeboxAutomationWindow`, `Send-ExeboxStreamEvent`, `Detach-ExeboxAutomationWindow`, `Stop-ExeboxDesktopStream` (plus legacy `Test-ExeboxVlcViewerActive`, `Start-ExeboxLiveVlcStream`, `Stop-ExeboxLiveVlcStream`).
- Python (`Dev\tools\exebox_stream.py`): `get_thread_desktop_name`, `get_viewer_hub_health`, `is_viewer_active`, `start_exebox_desktop_stream`, `attach_exebox_automation_window`, `send_exebox_stream_event`, `detach_exebox_automation_window`, `stop_exebox_desktop_stream` (plus legacy `is_vlc_viewer_active`, `start_exebox_live_stream`, `stop_exebox_live_stream`).

---

## 4. `StandardInstallerHost` (`v0.6.0` NativeAOT Win32), `RootLauncherOptions`, `TrayDaemonHost`, `Foundation.Automation` & `foundation_core` CLI Reference

| Switch / Alias | Argument | Behavior |
|---|---|---|
| `--install-dir <dir>` / `--target-dir <dir>` | Path | Target install directory (defaults via `KnownFolderPaths` to sandboxed or host `%LOCALAPPDATA%\Programs\<Studio>\<Suite?>\<App>\`; fails closed with `ProductMismatch:` if owned by another product) |
| `--profile <id>` · `--offline-bundle <zipOrDir>` · `--reengine-dir <dir>` · `--suite-dir <dir>` · `--migrate-legacy` | String / Path / Flag | Profile selection (single-profile radio row hidden cleanly at `Top == 34` when `_supportedProfiles.Count <= 1`), local `--offline-bundle` verification for Online Setup, secondary picker target, and opt-in legacy flat migration (`<SandboxDDrive>\Programs` under Stage 2) |
| `--payload <path>` · `--data-dir <dir>` · `--config <path>` · `--log-dir <dir>` | Path | External `.payload.zip` (with automatic single-wrapper folder unwrapping) and runtime isolation overrides |
| `--silent` / `--quiet` · `--dry-run` · `--verify` · `--uninstall` · `--purge-data` | Flag | Non-interactive setup, simulation, payload/bundle verify, or ownership-checked wildcard-free uninstall (using extracted slim `.uninstaller.exe.gz` when embedded) |
| `--no-shortcuts` · `--autostart` · `--launch` · `--no-launch` / `--no-restart` | Flag | Shortcut (auto-cleaning 0-byte Start Menu file collisions or falling back cleanly to `Programs\`), Startup (clamped when `AllowAutoStart = false`), and launch flags |
| `--version` / `-v` · `--help` / `-h` / `/?` / `help` | Flag | Prints version or usage and exits |

### Installer Exit Codes
- **`0`**: Success (`--version`, `--help`, valid `--verify`, successful install/uninstall).
- **`1`**: Operational/runtime failure (payload missing/corrupt, foreign `ProductMismatch:` directory ownership refusal, online 404/hash/SSRF failure, file lock error, failed verify).
- **`2`**: CLI argument parsing failure (unknown option or missing value).
- **`3`**: Production/Sandbox Containment Violation (`SandboxEnvironmentSeam.IsContainmentViolation` — host OS/user/host-`Programs` escape aborted fail-closed).

- **`--automation-port <port>` & `--automation-token <token>` (`Foundation.Automation` & `foundation_core.automation`):** Opt-in `127.0.0.1` loopback HTTP/JSON control surface (`AutomationCliHelper.TryCreateFromArgs` for WinForms, `AutomationCliHelper.TryCreateForSurface` for WinForms-free `IAutomationSurfaceTarget` targets, or Python `parse_automation_cli_args` + `AutomationLoopbackServer` with `0 <= port <= 65535`); defaults to disabled unless `--automation-port` is supplied, failing closed with `ExitCode = 2` (`AUTOMATION_DISABLED_EXIT_CODE = 2`) unless `<APP>_TEST_AUTOMATION=1` (or explicit test build authorization) is active. C# exposes `/v1/{health,tree,pointer,keyboard,snapshot,snapshot.png}`; Python exposes `/v1/{health,state,snapshot,snapshot.png,shutdown}` (`encode_rgba_png`).
- **`foundation_core.cli` Standard 19 Defaults (`v0.5.4+`):** `build_standard_cli_parser(..., add_help=False)` and `parse_standard_cli_flags(..., add_help=False, default_config_relative=Path("config") / "settings.json")` pass subcommand `--help` through via `extra_args` and resolve `--config` to `<data_dir>/config/settings.json` by default (`add_help=True` opts back into top-level help).
- **`RootLauncherHost` + `RootLauncherOptions` + `LauncherSelfUpdater` (`Foundation.Launcher`):** Built-in sync flags include `--diagnose`, `--doctor`, `--verify`, `--verify-module` (plus `--wait`, `--open`, `--check-updates`, `--register-assoc`, `--dry-run`, `--version`, `--help`); built-in path/value flags include `--programs-dir`, `--save-dir`, `--preload-media`, `--backend`, `--automation-port`, `--automation-token`; optional-value switches (`--suite-tab`, `--window`, `--browser`) consume an adjacent non-flag value without swallowing trailing sync flags. `LauncherSelfUpdater` enforces Standard 41 HTTPS/SSRF/DNS validation (`10s` connect, `30s` read stall, `10 MB` JSON cap, `(Content-Length * 1.10) + 512 MB` disk headroom), refuses staging inside `%LOCALAPPDATA%\Programs`, `Program Files`, or `<Drive>:\Programs`, deletes `.part` files on size/SHA-256/`WinVerifyTrust` failure, and writes `staged-update.handoff.json`.
- **`TrayDaemonHost` (`Foundation.UI.Desktop` & `foundation_core.tray_daemon`):** Single-instance tray lifecycle backed by `PidSafeLockfile` / `PidSentinelLock` orphan lock breaking, 63-char Win32 tooltip clamp, busy-badge `DestroyIcon` cleanup before adapter disposal, periodic lease heartbeat refresh, and `ProcessExit`/`CancelKeyPress`/`atexit` teardown.

---

## 5. Runtime Diagnostics (`SQLite WAL`, `Settings`, `Secrets & Sidecars`, `Locks`, `Backups`, `Logs & Crashes`, `Frame Pacer`, `Transfers`)
- **`SqliteWalPool` (`.NET`) & `foundation_core.db` (`Python`):** `SqliteCacheMode.Default`, `WAL`, `busy_timeout = 15000`, `synchronous = NORMAL`, `foreign_keys = ON`, `temp_store = MEMORY`, `cache_size = -65536` (`64 MB`). In `v0.5.6`, `SqliteWalPool` caches WAL initialization via lock-free `Volatile.Read`, uses pre-formatted pragma strings, detects DB deletion/recreation synchronously via creation-ticks verification (exposing `ResetJournalModeCache()`), and avoids holding locks across `await OpenAsync`. Python adds `open_wal_sqlite(read_only=True)` (`?mode=ro`, `uri=True`, `PRAGMA query_only = ON`), `split_sql_statements`, `vacuum_backup_sqlite`, `verify_snapshot_integrity`, and `SqliteSchemaMigrationRunner`.
- **Python `secrets` & `sidecars` (`v0.5.6`):** `foundation_core.secrets.DpapiSecretStore` encrypts/decrypts `data\secrets.dpapi` via Windows `ctypes.windll.crypt32` (byte-for-byte wire-compatible with C# `DpapiSecretStore`, raising `DpapiDecryptError` on tamper/wrong user); `foundation_core.sidecars` + `sidecars_locks.py` implement Standard 44 `HashFilePlacement`, `compute_crc32_hex`, `compute_file_hashes`, `.hash` v1 parse/format + wrapper-folder stripping, atomic `.archive_hashes.json`, and PID-reuse-safe `.hklock` coordination (writing canonical `PidSentinelLock` keys and reading legacy `HkLockEnvelope` aliases).
- **Granular Settings & Rotating Backups:** `GranularSettingsStore` (`foundation_core.settings`, alongside preserved `ThreeFileSettingsStore`) stores `<data_dir>/config/settings.json` + optional `settings.<domain>.json` splits, rotates 20 `config_history/` snapshots, quarantines corrupt JSON to `quarantine/` with `.bak -> config_history -> default` recovery, executes `schemaVersion` migrations, and preserves unknown keys via `SettingsLoadResult.extra` / `save_atomic(..., extra=...)`. `RollingFileBackupStore` (`.NET`) writes `.tmp -> Flush(true) -> File.Move` + `.bak` snapshots (`DefaultMaxBackups = 10`, monotonic sequence collision guard, `AssertPathContained` restore).
- **Locks, Logs, Companion HTTP/SSE & Crash Bundles:** `PidSafeLockfile` (`Foundation.Core`) adds cached host/process start time, `FileShare.ReadWrite | FileShare.Delete` shared reads, and `Dispose()` 5-attempt retry with 0-byte truncation fallback under Windows handle contention; `JsonHivePlatformRegistry` locks `<SandboxRoot>\locks\registry.hive.lock` via named Mutex + `PidSafeLockfile` (with Python shared-read-safe unlock/backoff optimizations and `"0.6.0"` envelope in `pseudo_registry.py`); `PidSentinelLock` emits `hostName` + `appId` (accepting legacy `hostname`/`host`/`ownerAppId` aliases on read), enforces 4-step `±2s` PID-reuse eviction, and exposes `inspect_lock()` + `refresh_heartbeat()`. `FoundationCompanionHttpServer` + `BoundedSseLogBroker` (`foundation_core.server` / `server_sse`) provide wire-compatible PBKDF2-SHA256 & HMAC `TieredAuthEngine` auth (`/api/v1/health`, `/api/v1/suite/manifest`, `/api/suite/manifest`, `/suite.manifest.json`, `/api/v1/auth/status`, and `401`-gated SSE `/api/v1/logs/stream` with ring replay, coalesced burst flush, and disconnect cleanup). `RollingLogSink` writes Standard 35 UTC ms lines with a 50-line thread-safe `recent_lines()` ring buffer and 30-day `prune_old_logs()`; `CrashDumper` applies `sanitize_pii_text` (`[USER_HOME]`, `[REDACTED_TOKEN]`) and writes Zero-PII `camelCase` `logs\crashes\crash_*.json` bundles (`max 20` retention).
- **VRR Late-Latch Timing (`HighResFramePacer`):** `BeginLateLatchFrame()` + `WaitBeforePresent()` / `WaitBeforePresentAsync()` with clamped `LateLatchMarginMs` and rolling `LastLateLatchWaitMs` / `AverageLateLatchWaitMs` telemetry.
- **Safe Downloads & Updates (`SafeNetworkTransfer`, `ReleaseUpdaterClient`):** `.partial_<jobId>`, `1.2x + 512 MB` reserve, HTTP `416` recovery, `10s` connect / `30s` `ResponseHeadersTimeout` / `30s` read-stall timeouts, plus `DownloadVerifiedAsync` (`https://`, `AllowAutoRedirect = false`, `MaxRedirects = 5`, DNS IP `ConnectCallback` SSRF guard, TLS 1.2/1.3, `ExpectedSizeBytes`). `ReleaseUpdaterClient` checks GitHub Releases first with `fallbackManifestUrls` (R2 mirrors) and `betaPin` resolution.

---

## 6. CI Signing, Public Docs Workflow (`pages.yml`), Release Flow & Pre-Public Checklist

- **Release & SignPath Workflow ([`.github/workflows/release.yml`](../../.github/workflows/release.yml)):** `meta` runs with scoped `$ErrorActionPreference = 'Stop'`, `$PSNativeCommandUseErrorActionPreference = $true`, and explicit `$LASTEXITCODE` checks across `dotnet test`, `python -m unittest`, `dotnet build`, `sync_foundation_sdk.py --publish` (staging `SharedLibs\Foundation` into `RUNNER_TEMP`), and `build_release_universal.py Releases/Latest --stage-sdk-zip ... --version ... --allow-sdk-zip`, while leaving `sign`'s `gh release view` probe intact; uploads unsigned SDK ZIP for SignPath when `SIGNPATH_PROJECT_SLUG` is configured and attaches signed assets to tagged GitHub Releases (`--prerelease` on `v0.*` / prerelease tags).
- **Local `v0.6.0` Build & Packaging Flow:** After Gate 2, static audit, and Stage 2 E2E sign-off (preserving immutable shipped `v0.5.6` release artifacts), publish single-pass SDK snapshots (`sync_foundation_sdk.py --publish --version 0.6.0 --ui-version 0.6.0`), stage hardlinked 6-file `Releases\v0.6.0\` + `Latest\` bundles (`build_release_universal.py --regen-sums --allow-sdk-zip`), archive `Archive\Foundation-v0.6.0-src.7z`, sync Root Quartet / Manual Shelf / state files, commit & tag `v0.6.0` on `main`, publish GitHub prerelease, and verify all GitHub Actions workflows green.
- **Documentation Site Workflow ([`.github/workflows/pages.yml`](../../.github/workflows/pages.yml)):** Visibility-gated (`if: github.event.repository.visibility == 'public'`), split into sequential `build` -> `deploy` jobs (`needs: build`, `cancel-in-progress: false`) converting root Markdown docs and `Dev/docs/*.md` (excluding `plans/`, `reports/`, `tests/`, `archive/`, and `AGENTS.md`) plus `.nojekyll`, `404.html`, `robots.txt`, and `sitemap.xml` to [https://streamitallgit.github.io/Foundation/](https://streamitallgit.github.io/Foundation/).

> [!CAUTION]
> Never execute destructive history rewrites (`git-filter-repo`, `git push --force`) or flip GitHub repository visibility (`gh repo edit --visibility public`) without explicit human confirmation from Stream.

### Pre-Public Human-Gated `git-filter-repo` Checklist
1. **Verify working tree cleanliness (`0` PII / secret / workstation-path leaks):**
   ```powershell
   python "%USERPROFILE%\.gemini\config\skills\audit\scripts\audit_scanner.py" "<PROJECTS_ROOT>\Foundation\Dev" --format markdown
   git -C "<PROJECTS_ROOT>\Foundation" grep -iE "(D:\\Projects|C:\\Users|ghp_|aiza|sk-|discord\.com/api/webhooks)"
   ```
2. **Optional commit-history audit & scrub (human-only, on a verified clone + `.7z` backup):**
   ```powershell
   git log --all -S "C:\\Users\\" --oneline
   ```
3. **Public-repo push gate:**
   - Because `isPublicRepo` is `true`, ensure human review/approval policy is honored before any public push or release creation.
