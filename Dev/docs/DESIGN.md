# Platform & SDK Design Document: Foundation

- **Design Profile:** `PLATFORM_SDK_ENGINE` (`SDK`)
- **Current Shipped Baseline:** `v0.6.0` (`Implemented`)
- **Active Target Horizon:** `v0.7.0` (`Locked for v0.7.0`)
- **Charter & Roadmap Anchors:** [CHARTER.md](CHARTER.md) · [ROADMAP.md](../../ROADMAP.md) · [ARCHITECTURE.md](ARCHITECTURE.md)

---

## 1. Product Vision & Core Capabilities

[![Beta Release](https://img.shields.io/github/v/release/StreamItAllGit/Foundation?include_prereleases&label=Beta%20Release&color=f59e0b)](https://github.com/StreamItAllGit/Foundation/releases)

### Shipped & Scoped Capability Pillars
- **C# (`.NET 8`):** Reference `Dev/src/Foundation.Core/Foundation.Core.csproj` (or run `python Dev/tools/sync_foundation_sdk.py --sync-consumer path/to/App`).
- **Python (`3.12+`):** `pip install -e Dev/src/foundation_core` (pure stdlib, zero external dependencies).
- **React / TypeScript:** Import components from `@foundation/ui` (`Dev/src/Foundation.UI/Web`).
- **.NET 8 SDK** (`net8.0` cross-platform libraries + `net8.0-windows` NativeAOT-ready Win32 Installer / UI / Automation targets)
- **Python 3.12+** (`unittest` works with stdlib only; `pytest` optional)
- **GitHub Beta Releases:** [github.com/StreamItAllGit/Foundation/releases](https://github.com/StreamItAllGit/Foundation/releases) (`v0.6.0` Beta SDK ZIP, release notes & SHA-256 checksums)

---

## 2. Consumer Mental Model, Public Seams & Compatibility

- **Thin Host + Composable Contracts:** Exposes cohesive, strongly typed interfaces and shared runtime primitives so downstream applications avoid duplicating logging, persistence, UI shell, or installer plumbing.
- **Backward-Compatible Evolution:** Additive non-breaking minor/patch releases publish immutable versioned drops under `_SharedLibs/` while keeping consumer tests deterministic.
- **Containment by Construction:** Enforces explicit `--data-dir`, `--config`, `--log-dir`, and sandbox environment overrides across every consumer boundary.

---

## 3. Data, Configuration & Failure-Mode Contracts

- **Configuration Precedence:** Explicit CLI flags (`--data-dir`, `--config`, `--log-dir`, `--port`) override environment variables, which override local workspace defaults—ensuring automated tests never touch live production state.
- **Graceful Degradation:** Missing optional inputs, offline endpoints, or corrupted local cache files surface clear recovery guidance rather than silent data loss or unhandled crashes.

---

## 4. Design Change Log

- **`2026-11-30` (`v0.6.0` -> `v0.7.0`):** Synthesized baseline living design specification from shipped architecture, feature registry, and roadmap horizons.
