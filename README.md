# Foundation (`v0.6.0` — Beta)

[![Beta Release](https://img.shields.io/github/v/release/StreamItAllGit/Foundation?include_prereleases&label=Beta%20Release&color=f59e0b)](https://github.com/StreamItAllGit/Foundation/releases)
[![Documentation Site](https://github.com/StreamItAllGit/Foundation/actions/workflows/pages.yml/badge.svg)](https://streamitallgit.github.io/Foundation/)
[![CI Build & Tests](https://github.com/StreamItAllGit/Foundation/actions/workflows/ci.yml/badge.svg)](https://github.com/StreamItAllGit/Foundation/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/StreamItAllGit/Foundation?color=22c55e)](LICENSE)
![.NET 8](https://img.shields.io/badge/.NET-8.0-512BD4)
![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB)
![React / TypeScript](https://img.shields.io/badge/React%20%2F%20TypeScript-19-61DAFB)

> **Release Status:** **Beta (`v0.6.0` — Pre-1.0)**. Foundation and all sibling projects default to Beta until explicitly promoted out of Beta at `v1.0.0`.

**Modular `.NET 8`, React/TypeScript, and pure-stdlib Python SDK** for Windows desktop apps, installers, sandboxing, SQLite persistence, tray daemons, companion auth/SSE servers, and UI automation.

> **Highlights in `v0.6.0`:** Shared `TrayDaemonHost` across C# (`Foundation.UI`) and Python (`foundation_core.tray_daemon`) with zombie lock cleanup, pure-stdlib Python `foundation_core.server` / `server_sse` (`TieredAuthEngine`, `suite.manifest.json`, and `401`/disconnect-safe SSE streaming), zero-NuGet `Foundation.Launcher` verified self-update check + staged handoff, cross-language lock contention fix, and Pages workflow split ([full release notes](CHANGELOG.md#060---2026-11-29)).

```mermaid
flowchart LR
  App["Desktop / Web / Python App"] --> Core["Foundation.Core / foundation_core"]
  App --> UI["Foundation.UI + @foundation/ui (React 19)"]
  App --> Inst["Foundation.Installer (NativeAOT Win32)"]
  App --> Auto["Foundation.Automation (127.0.0.1 Loopback)"]
  Core --> DB["SQLite WAL + DPAPI Secrets + 4-Drive Sandbox"]
```

---

## 1. Hello World (Consumer Quickstart)

### Install / Wire Up
- **C# (`.NET 8`):** Reference `Dev/src/Foundation.Core/Foundation.Core.csproj` (or run `python Dev/tools/sync_foundation_sdk.py --sync-consumer path/to/App`).
- **Python (`3.12+`):** `pip install -e Dev/src/foundation_core` (pure stdlib, zero external dependencies).
- **React / TypeScript:** Import components from `@foundation/ui` (`Dev/src/Foundation.UI/Web`).

```csharp
using Foundation.Core;

var env = new AppEnvironment("myapp", args);
var walPool = new SqliteWalPool(Path.Combine(env.DataDirectory, "app.db"));
await using var conn = await walPool.OpenConnectionAsync();
```

```python
from foundation_core import DpapiSecretStore, open_wal_sqlite, parse_standard_cli_flags

opts = parse_standard_cli_flags(app_name="MyApp", app_version="0.1.0")
DpapiSecretStore(opts.data_dir).set_secret("apiToken", "example")
with open_wal_sqlite(opts.data_dir / "app.db") as conn:
    conn.execute("SELECT 1").fetchone()
```

---

## 2. Documentation & Navigation Map

| What You Need | Destination | Summary |
|---|---|---|
| C# APIs, React props, Python helpers, CLI flags & JSON schemas | [Dev/docs/INTERFACES.md](Dev/docs/INTERFACES.md) | 1-stop API dictionary & `@foundation/ui` import guide |
| Copy-paste integration recipes | [Dev/docs/USER_GUIDE.md](Dev/docs/USER_GUIDE.md) | Quickstart recipes for installers, UI automation, Web UI, Python, Core & 4-drive sandboxes |
| Architecture, file registry, SQLite pragmas & ADRs | [Dev/docs/ARCHITECTURE.md](Dev/docs/ARCHITECTURE.md) | Dependency graph, runtime pipelines, SLOC inventory & ADR notes |
| Build, test, SDK publish & sandbox CLI commands | [Dev/docs/OPERATIONS.md](Dev/docs/OPERATIONS.md) | Exact build/sync/release commands, exit codes & operational runbooks |
| Features, roadmap & version history | [FEATURES.md](Dev/docs/FEATURES.md) · [ROADMAP.md](Dev/docs/ROADMAP.md) · [CHANGELOG.md](CHANGELOG.md) | Module inventory, milestone horizon & Keep a Changelog ledger |
| Security policy & contributing | [SECURITY.md](.github/SECURITY.md) · [CONTRIBUTING.md](.github/CONTRIBUTING.md) | Security invariants, vulnerability disclosure & PR workflow |

---

## 3. Subproject Architecture (`v0.6.0` — Beta)

| Module / Package | Target | Primary Capabilities |
|---|---|---|
| [`Foundation.Core`](Dev/src/Foundation.Core/) | `net8.0` | `AppEnvironment`, 4-drive `SandboxEnvironmentSeam`, `JsonHivePlatformRegistry`, `SqliteWalPool`, `GranularSettingsManager`, `RollingFileBackupStore`, `DpapiSecretStore`, `PidSafeLockfile`, `SafeNetworkTransfer`, `ReleaseUpdaterClient`, `HighResFramePacer`, `QrCodeEncoder` |
| [`Foundation.Retro`](Dev/src/Foundation.Retro/) & [`Sidecars`](Dev/src/Foundation.Sidecars/) | `net8.0` | 41-platform catalog, DAT parser, headerless ROM stripper, IPS/BPS/UPS patcher, `.iso`/`.chd`/`.7z` extractor, static recomp contracts, `.hash` v1 & `.hklock` sidecars |
| [`Foundation.Server`](Dev/src/Foundation.Server/) | `net8.0` | Kestrel tiered auth (`Localhost`, `Tailscale`, `PBKDF2`, `HMAC` cookie, `Bearer` token) & `/api/v1/suite/manifest` endpoints |
| [`Foundation.Launcher`](Dev/src/Foundation.Launcher/) | `net8.0-windows` | Zero-NuGet clean-root launcher (`AttachConsole`, relative arg rebase, Ctrl+C forwarding) & `LauncherSelfUpdater` (HTTPS/SSRF-safe check, pooled SHA-256, optional Authenticode & staged handoff) |
| [`Foundation.UI`](Dev/src/Foundation.UI/) & `@foundation/ui` | `net8.0-windows` / React 19 | `DisposableWebViewHostForm`, `TrayDaemonHost` (lock-backed tray icon, busy badge, cleanup), 10 React components & Vanilla ES terminal drawer |
| [`Foundation.Installer`](Dev/src/Foundation.Installer/) | NativeAOT Win32 | Pure Win32 dark setup wizard, `ProductName` ownership guard, Dual Online/Offline Setup, slim embedded uninstaller & `LastInstallBaseDir` recovery |
| [`Foundation.Automation`](Dev/src/Foundation.Automation/) | `net8.0-windows` | Opt-in `127.0.0.1` loopback (`401`/`403`), `IAutomationSurfaceTarget`, focus-free virtual input & offscreen PNG snapshots |
| [`foundation_core`](Dev/src/foundation_core/) & [`Dev/tools/`](Dev/tools/) | Python `3.12+` | Pure-stdlib CLI, settings, SQLite WAL/migrations, DPAPI, sidecars, 4-drive sandbox, pseudo-registry, `TrayDaemonHost`, `server`/`server_sse` (tiered auth + bounded SSE), & release/E2E tools |

---

## 4. Build & Test Verification

### Prerequisites
- **.NET 8 SDK** (`net8.0` cross-platform libraries + `net8.0-windows` NativeAOT-ready Win32 Installer / UI / Automation targets)
- **Python 3.12+** (`unittest` works with stdlib only; `pytest` optional)

```powershell
# 1. Clone repository and run isolated .NET test suite (zero warnings required)
git clone https://github.com/StreamItAllGit/Foundation.git
cd Foundation
$env:FOUNDATION_SUPPRESS_MODALS = "1"
dotnet test Dev/Foundation.sln -c Release -p:TreatWarningsAsErrors=true

# 2. Run Python foundation_core & tools test suite
python -m unittest discover -s Dev/tests/foundation_core -v

# 3. Publish compiled SDK snapshot (DLLs, @foundation/ui, foundation_core, tools)
python Dev/tools/sync_foundation_sdk.py --publish --version 0.6.0 --ui-version 0.6.0 --configuration Release

# 4. Sync pinned SDK into a downstream consumer directory
python Dev/tools/sync_foundation_sdk.py --sync-consumer path/to/ConsumerProject

# 5. Initialize 4-drive sandbox and run 12-point isolated E2E verification
python Dev/tools/sandbox_ctl.py init
python Dev/tools/run_sandbox_e2e.py --app-id myapp --version 0.1.0 --installer path/to/Setup.exe
```

> **Note on `PublishFoundationSdk`:** Building `Foundation.UI.csproj` with `-p:PublishFoundationSdk=true` updates `WebAssets/` and publishes to the local `SharedLibs/Foundation/Latest/` snapshot directory.

---

## 5. Releases, Governance & License

- **GitHub Beta Releases:** [github.com/StreamItAllGit/Foundation/releases](https://github.com/StreamItAllGit/Foundation/releases) (`v0.6.0` Beta SDK ZIP, release notes & SHA-256 checksums)
- **Release Track:** `v0.6.0` — Beta (Public Repository)
- **License:** Distributed under the [MIT License](LICENSE).
- **Security & Contributing:** See [SECURITY.md](.github/SECURITY.md) and [CONTRIBUTING.md](.github/CONTRIBUTING.md).
- **Clean-Room & Zero-PII Guarantee:** Contains zero copyrighted ROMs, BIOS dumps, proprietary keys, or workstation-specific credentials/paths.

---

## 6. Code Signing Policy

Release builds are currently signed locally, not by a public certificate authority, so Windows SmartScreen may show an "unknown publisher" prompt. Verify downloads against the `SHA256SUMS.txt` published with each release. Trusted organization code signing will be added once the publishing studio is formally established.

- **Authors:** Repository contributors and maintainers ([`@StreamItAllGit`](https://github.com/StreamItAllGit))
- **Reviewers:** Repository maintainers ([`@StreamItAllGit`](https://github.com/StreamItAllGit))
- **Approvers:** Repository owners ([`@StreamItAllGit`](https://github.com/StreamItAllGit))
- **Privacy Policy:** This program will not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it.

---

## 7. Technical Manuals (`Dev/docs/`)

- **Documentation Site (GitHub Pages):** [https://streamitallgit.github.io/Foundation/](https://streamitallgit.github.io/Foundation/) — Browsable HTML reference built automatically by [`.github/workflows/pages.yml`](.github/workflows/pages.yml)
- [Dev/docs/INTERFACES.md](Dev/docs/INTERFACES.md) — **API Dictionary** (C# classes/signatures including `RollingFileBackupStore`, `SafeNetworkTransfer.DownloadVerifiedAsync`, `QrCodeEncoder`, `Foundation.Automation` `IAutomationSurfaceTarget`, `InstallerManifestStore`, `@foundation/ui` props, Vanilla JS/CSS, `foundation_core`, `Dev/tools/*` CLIs & JSON schemas)
- [Dev/docs/USER_GUIDE.md](Dev/docs/USER_GUIDE.md) — Consumer Integration Recipes, Ownership Guard, Dual Online/Offline Setup, `Foundation.Automation` Loopback, Python `foundation_core` & 4-Drive Sandbox Quickstart
- [Dev/docs/ARCHITECTURE.md](Dev/docs/ARCHITECTURE.md) — System Topology, Runtime Pipelines, Complete Module Registry, SQLite Pragmas & ADR Notes
- [Dev/docs/OPERATIONS.md](Dev/docs/OPERATIONS.md) — Build, Hub Sync, 4-Drive Sandbox & Exebox Stream CLIs, Dual-Installer Release Validation & Exit Codes
