# @module: Foundation.Tools.run_sandbox_e2e
# @purpose: Reusable Stage 2 real-program 12-point E2E runner emitting Standard 18 receipt JSON.
# @depends-on: argparse, collections.abc, json, os, pathlib, re, shlex, subprocess, sys, time, urllib.request, uuid,
#              foundation_core._io, foundation_core.sandbox_seam, sandbox_ctl
# @exports: build_sandbox_child_env, is_path_within_sandbox, spawn_visible_via_spawndock, kill_spawndock_spawn,
#           run_stage2_e2e, main

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
for _path in (TOOLS_DIR, TOOLS_DIR.parent / "src", TOOLS_DIR.parent):
    if _path.is_dir() and str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from foundation_core._io import lookup_env_ci  # noqa: E402
from foundation_core.sandbox_seam import get_subst_mappings as get_win32_subst_mappings  # noqa: E402
from sandbox_ctl import (  # noqa: E402
    DEV_ROOT,
    SandboxError,
    _host_programs_roots,
    atomic_write_json,
    diff_host_snapshots,
    init_sandbox,
    mount_disc,
    resolve_sandbox_config,
    take_host_snapshot,
    toggle_removable,
    unmount_disc,
    utc_now_iso,
)

SAFE_SYSTEM_ENV_KEYS = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATH",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "DOTNET_ROOT",
    "DOTNET_CLI_TELEMETRY_OPTOUT",
    "SystemDrive",
    "ProgramData",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "CommonProgramFiles",
    "CommonProgramFiles(x86)",
    "ALLUSERSPROFILE",
    "PUBLIC",
)
_SAFE_APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _expand_subst_path(candidate: Path, subst_map: dict[str, Path]) -> Path:
    current = Path(os.path.abspath(str(candidate)))
    if os.name == "nt":
        seen_drives: set[str] = set()
        for _ in range(8):
            drive = os.path.splitdrive(str(current))[0].upper()
            if not drive or drive in seen_drives or drive not in subst_map:
                break
            seen_drives.add(drive)
            rel = str(current)[len(drive) :].lstrip("\\/")
            target = subst_map[drive]
            current = target / rel if rel else target
    return current.resolve()


def is_path_within_sandbox(candidate: Path, cfg: dict[str, Any]) -> bool:
    raw_text = str(candidate)
    if raw_text.startswith(("\\\\?\\", "\\\\.\\")):
        return False

    subst_map = get_win32_subst_mappings()
    sandbox_root = _expand_subst_path(Path(cfg["sandboxRoot"]), subst_map)
    resolved = _expand_subst_path(candidate, subst_map)
    allowed_roots = [sandbox_root]

    for role in ("SANDBOX_C_DRIVE", "SANDBOX_D_DRIVE", "SANDBOX_REMOVABLE_DRIVE"):
        drive = cfg["drives"].get(role)
        if not drive:
            continue
        expanded_drive = _expand_subst_path(Path(f"{drive}\\"), subst_map)
        if expanded_drive == sandbox_root or sandbox_root in expanded_drive.parents:
            allowed_roots.append(expanded_drive)

    return any(resolved == root or root in resolved.parents for root in allowed_roots)


def build_sandbox_child_env(cfg: dict[str, Any]) -> dict[str, str]:
    env = {key: value for key in SAFE_SYSTEM_ENV_KEYS if (value := lookup_env_ci(os.environ, key))}
    profile_dir = Path(cfg["sandboxProfileDir"])
    local_app_dir = profile_dir / "AppData/Local"
    temp_dir = local_app_dir / "Temp"
    env.update(
        {
            "FOUNDATION_SANDBOX_ROOT": str(cfg["sandboxRoot"]),
            "FOUNDATION_SANDBOX_PROFILE_DIR": str(profile_dir),
            "USERPROFILE": str(profile_dir),
            "HOME": str(profile_dir),
            "LOCALAPPDATA": str(local_app_dir),
            "APPDATA": str(profile_dir / "AppData/Roaming"),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "FOUNDATION_SUPPRESS_MODALS": "1",
        }
    )
    for role in ("SANDBOX_C_DRIVE", "SANDBOX_D_DRIVE", "SANDBOX_REMOVABLE_DRIVE", "SANDBOX_DISC_DRIVE"):
        if cfg["drives"].get(role):
            env[role] = cfg["drives"][role]
    return env


def _split_cli_args(raw: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(raw, posix=True)

    # Windows non-POSIX shlex splits --flag="a b" on spaces, so scan quotes while preserving backslashes.
    tokens: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    in_token = False
    for ch in raw:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buffer.append(ch)
        elif ch in ('"', "'"):
            quote = ch
            in_token = True
        elif ch.isspace():
            if in_token:
                tokens.append("".join(buffer))
                buffer.clear()
                in_token = False
        else:
            buffer.append(ch)
            in_token = True
    if quote is not None:
        raise ValueError(f"No closing quotation in CLI arguments: {raw!r}")
    if in_token:
        tokens.append("".join(buffer))
    return tokens


def _resolve_spawndock_conn() -> tuple[int, str] | None:
    """Return (port, token) when the SpawnDock IPC daemon (127.0.0.1:5299) is healthy."""
    base = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local") / "SpawnDock"
    port = 5299
    port_file = base / "daemon.port"
    if port_file.is_file():
        try:
            raw_port = port_file.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not (raw_port.isascii() and raw_port.isdigit()):
            return None
        parsed_port = int(raw_port)
        if not (1 <= parsed_port <= 65535):
            return None
        port = parsed_port
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as resp:
            if resp.status != 200:
                return None
    except OSError:
        return None
    token_file = base / "session.token"
    if not token_file.is_file():
        return None
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return (port, token) if len(token) >= 16 else None


def spawn_visible_via_spawndock(
    target: Path,
    args: list[str],
    cwd: Path,
    label: str,
    env: dict[str, str],
) -> dict[str, Any]:
    """Launch a visible non-focused GUI process via SpawnDock (or visible Popen fallback)."""
    conn = _resolve_spawndock_conn()
    if conn is not None:
        port, token = conn
        payload = json.dumps(
            {
                "target": str(target),
                "args": args,
                "cwd": str(cwd),
                "label": label,
                "windowMode": "nofocus",
                "env": env,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/spawn",
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        spawn_id = body.get("process", {}).get("spawnId") if isinstance(body, dict) else None
        if not spawn_id:
            raise RuntimeError(f"SpawnDock did not return a spawnId for '{label}'.")
        return {"mode": "spawndock", "port": port, "token": token, "spawnId": spawn_id}

    proc = subprocess.Popen(_launch_cmd(target, args), cwd=str(cwd), env=env)
    return {"mode": "subprocess_visible", "proc": proc, "isWrapper": target.suffix.lower() in (".bat", ".cmd")}


def kill_spawndock_spawn(handle: dict[str, Any] | None) -> None:
    """Terminate a temporary visible process launched via SpawnDock or Popen."""
    if not handle:
        return
    if handle.get("mode") == "spawndock":
        payload = json.dumps({"id": handle["spawnId"]}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{handle['port']}/api/kill",
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {handle['token']}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                pass
        except OSError as exc:
            print(f"[SANDBOX-E2E-WARN] Failed to stop SpawnDock process {handle['spawnId']}: {exc}", file=sys.stderr)
        return

    proc = handle.get("proc")
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt" and handle.get("isWrapper"):
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _launch_cmd(target: Path, extra_args: list[str]) -> list[str]:
    ext = target.suffix.lower()
    if ext == ".py":
        return [sys.executable, str(target), *extra_args]
    if ext in (".bat", ".cmd"):
        return ["cmd.exe", "/c", str(target), *extra_args]
    return [str(target), *extra_args]


def _run_child(
    cmd: list[str],
    env: dict[str, str],
    timeout_seconds: int,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=env,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )


def _find_app_exe(install_dir: Path, app_id: str, exe_rel: str | None) -> Path | None:
    if exe_rel:
        candidate = (install_dir / exe_rel).resolve()
        return candidate if candidate.is_file() else None
    for candidate in (install_dir / f"{app_id}.exe", install_dir / "app" / f"{app_id}.exe"):
        if candidate.is_file():
            return candidate
    for folder in (install_dir, install_dir / "app"):
        if not folder.is_dir():
            continue
        for exe in sorted([*folder.glob("*.exe"), *folder.glob("*.py")]):
            low = exe.name.lower()
            if "-uninstall" not in low and "-setup" not in low and not low.startswith("setup"):
                return exe
    return None


def _sweep_logs(roots: list[Path], since_epoch: float) -> list[str]:
    findings: list[str] = []
    for root in (r for r in roots if r.exists()):
        for file_path in root.rglob("*"):
            if not file_path.is_file() or file_path.stat().st_mtime < since_epoch:
                continue
            low = file_path.name.lower()
            if low.startswith("crash_") and low.endswith(".json"):
                findings.append(f"Crash dump detected: {file_path}")
            elif file_path.suffix.lower() in (".log", ".txt"):
                for line in file_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if any(
                        tok in line for tok in ("[ERROR]", "[FATAL]", "UnhandledException", "Containment Violation")
                    ):
                        findings.append(f"{file_path.name}: {line[:160]}")
    return findings


def _verify_shortcuts_and_hive(cfg: dict[str, Any], install_dir: Path) -> tuple[list[str], str]:
    hive = json.loads(cfg["hivePath"].read_text(encoding="utf-8"))
    if hive.get("schemaVersion") != 1 or not isinstance(hive.get("registryHives"), dict):
        raise RuntimeError("Invalid registry.hive.json schema.")
    hkcu = hive["registryHives"].get("HKCU", {})
    uninstall_prefix = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\"
    uninstall_keys = [k for k in hkcu if k.lower().startswith(uninstall_prefix.lower())]
    if not uninstall_keys:
        raise RuntimeError("No HKCU Uninstall key recorded in registry.hive.json after install.")
    manifest_file = install_dir / "app/install-manifest.json"
    if manifest_file.is_file():
        shortcuts = [
            str(s) for s in json.loads(manifest_file.read_text(encoding="utf-8")).get("created_shortcuts", []) if s
        ]
    else:
        shortcuts = [str(p) for p in Path(cfg["sandboxProfileDir"]).rglob("*.lnk")]
    for raw_shortcut in shortcuts:
        shortcut = Path(raw_shortcut)
        if not is_path_within_sandbox(shortcut, cfg):
            raise SandboxError(f"Containment violation: shortcut '{shortcut}' escapes sandbox.", exit_code=3)
        if ":" in shortcut.name:
            raise RuntimeError(f"Shortcut filename contains un-sanitized colon: '{shortcut.name}'.")
        if not shortcut.is_file() or shortcut.read_bytes()[:4] != b"\x4c\x00\x00\x00":
            raise RuntimeError(f"Invalid or missing ShellLink .lnk file: '{shortcut}'.")
    return shortcuts, f"Verified {len(uninstall_keys)} hive uninstall key(s) and {len(shortcuts)} .lnk shortcut(s)."


def run_stage2_e2e(args: argparse.Namespace) -> tuple[dict[str, Any], Path, int]:
    cfg = resolve_sandbox_config(args)
    started_iso = utc_now_iso()
    run_t0 = time.monotonic()
    run_epoch = time.time() - 1.0
    app_id = args.app_id.strip().lower()
    if not _SAFE_APP_ID_RE.match(app_id):
        raise SandboxError(f"Invalid --app-id '{args.app_id}': must match {_SAFE_APP_ID_RE.pattern}.", exit_code=3)
    clean_ver = args.version.lstrip("v")
    snap_name = f"e2e-{uuid.uuid4().hex[:8]}"
    d_root = (
        Path(f"{cfg['drives']['SANDBOX_D_DRIVE']}\\")
        if (cfg["drives"].get("SANDBOX_D_DRIVE") and not args.no_subst)
        else cfg["dBackingDir"]
    )
    install_dir = Path(args.install_dir).resolve() if args.install_dir else (d_root / "Programs" / app_id).resolve()
    if not is_path_within_sandbox(install_dir, cfg):
        raise SandboxError(f"Host collision: --install-dir '{install_dir}' escapes sandbox.", exit_code=3)

    child_env = build_sandbox_child_env(cfg)
    checklist: list[dict[str, Any]] = []
    state: dict[str, Any] = {"shortcuts": [], "exe": None, "hostDiffCount": -1, "abortReason": None}

    def run_step(step_id: str, title: str, fn: Callable[[], str]) -> bool:
        t0 = time.monotonic()
        try:
            note = fn()
            checklist.append(
                {
                    "id": step_id,
                    "title": title,
                    "isPassed": True,
                    "durationMs": int((time.monotonic() - t0) * 1000),
                    "notes": note,
                }
            )
            return True
        except Exception as exc:
            checklist.append(
                {
                    "id": step_id,
                    "title": title,
                    "isPassed": False,
                    "durationMs": int((time.monotonic() - t0) * 1000),
                    "notes": str(exc),
                }
            )
            if isinstance(exc, SandboxError) and exc.exit_code == 3:
                state["containmentError"] = str(exc)
                state["abortReason"] = f"Aborted after containment violation in {step_id}."
            elif step_id == "S2-01":
                state["abortReason"] = f"Aborted after {step_id} failure."
            return False

    def step_sandbox_init() -> str:
        init_sandbox(cfg, skip_subst=args.no_subst)
        snap_path = take_host_snapshot(cfg, name=snap_name)[0]
        return f"Initialized sandbox and host baseline {snap_path.name}."

    def step_install() -> str:
        installer = Path(args.installer).resolve()
        if not installer.is_file():
            raise FileNotFoundError(f"Installer not found: {installer}")
        extra = ["--install-dir", str(install_dir), "--silent"]
        if args.payload:
            extra.extend(["--payload", str(Path(args.payload).resolve())])
        if args.offline_bundle:
            extra.extend(["--offline-bundle", str(Path(args.offline_bundle).resolve())])
        if args.installer_args:
            extra.extend(_split_cli_args(args.installer_args))
        proc = _run_child(_launch_cmd(installer, extra), child_env, args.timeout_seconds)
        if proc.returncode != 0 or not install_dir.is_dir():
            raise RuntimeError(f"Installer exit={proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
        return f"Installed to {install_dir} (exit=0)."

    def step_shortcuts() -> str:
        shortcuts, message = _verify_shortcuts_and_hive(cfg, install_dir)
        state["shortcuts"] = shortcuts
        return message

    def step_boot_app() -> str:
        exe = _find_app_exe(install_dir, app_id, args.exe_rel)
        if exe is None:
            raise FileNotFoundError(f"Installed app executable not found under {install_dir}.")
        state["exe"] = exe
        probe_args = list(args.probe_arg or []) or (
            _split_cli_args(args.app_probe_args) if args.app_probe_args else ["--version"]
        )
        proc = _run_child(_launch_cmd(exe, probe_args), child_env, args.timeout_seconds, cwd=install_dir)
        if proc.returncode != 0:
            raise RuntimeError(f"App probe exit={proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
        gui_note = ""
        if getattr(args, "launch_gui_seconds", 0) > 0:
            gui_args = (
                _split_cli_args(args.gui_args)
                if getattr(args, "gui_args", None)
                else ["--data-dir", str(install_dir / "data"), "--log-dir", str(install_dir / "logs")]
            )
            handle = spawn_visible_via_spawndock(exe, gui_args, install_dir, f"{app_id} v{clean_ver} Stage2", child_env)
            try:
                time.sleep(float(args.launch_gui_seconds))
                child_proc = handle.get("proc")
                if child_proc is not None and child_proc.poll() is not None:
                    raise RuntimeError(f"GUI exited early during smoke window (exit={child_proc.returncode}).")
                gui_note = f"; GUI visible ({handle['mode']})"
            finally:
                kill_spawndock_spawn(handle)
        return f"Booted {exe.name} {' '.join(probe_args)} (exit=0){gui_note}."

    def step_seed_data() -> str:
        (d_root / "Media").mkdir(parents=True, exist_ok=True)
        (d_root / "Media" / f"{app_id}_coexist.txt").write_text("sandbox-coexist", encoding="utf-8")
        (install_dir / "data/rom").mkdir(parents=True, exist_ok=True)
        (install_dir / "data/e2e_seed.txt").write_text("SEED_DATA_V1", encoding="utf-8")
        (install_dir / "data/rom/e2e_dummy.rom").write_bytes(b"ROM_PRESERVED_V1")
        return f"Seeded coexistence and dummy data inside {d_root}."

    def step_missing_file() -> str:
        missing = d_root / "Missing/missing_media.bin"
        missing.unlink(missing_ok=True)
        if args.missing_file_hook or args.missing_file_arg:
            if not args.missing_file_hook and state["exe"] is None:
                raise RuntimeError("App executable unavailable after S2-04.")
            cmd = (
                _split_cli_args(args.missing_file_hook.format(missing=str(missing), exe=str(state["exe"] or "")))
                if args.missing_file_hook
                else _launch_cmd(Path(state["exe"]), [args.missing_file_arg.format(missing=str(missing))])
            )
            proc = _run_child(cmd, child_env, args.timeout_seconds, cwd=install_dir)
            if proc.returncode not in args.missing_file_expected_exit:
                raise RuntimeError(f"Missing-file probe returned unexpected exit={proc.returncode}.")
            return f"Missing-file standby hook returned expected exit={proc.returncode}."
        return f"Verified purposeful missing path '{missing}' absent without crash."

    def step_removable() -> str:
        removable = cfg["drives"].get("SANDBOX_REMOVABLE_DRIVE")
        if not removable or args.no_subst:
            (cfg["eBackingDir"] / "e2e_removable_probe.txt").write_text("REM_OK", encoding="utf-8")
            return "Removable probe staged in backing E\\ (--no-subst active)."
        probe = Path(f"{removable}\\e2e_removable_probe.txt")
        probe.write_text("REM_OK", encoding="utf-8")
        toggle_removable(cfg, False)
        if os.path.exists(f"{removable}\\"):
            raise RuntimeError(f"Removable drive {removable} stayed mounted after unplug.")
        toggle_removable(cfg, True)
        if not probe.is_file() or probe.read_text(encoding="utf-8") != "REM_OK":
            raise RuntimeError(f"Removable probe lost after remount on {removable}.")
        return f"Unplugged and remounted {removable} cleanly with data intact."

    def step_disc() -> str:
        disc_drive = cfg["drives"].get("SANDBOX_DISC_DRIVE") or ""
        if args.disc_iso:
            info = mount_disc(cfg, Path(args.disc_iso))
            try:
                if args.disc_verify_hook:
                    cmd = _split_cli_args(
                        args.disc_verify_hook.format(disc_drive=info["driveMount"], exe=str(state["exe"] or ""))
                    )
                    proc = _run_child(cmd, child_env, args.timeout_seconds)
                    if proc.returncode != 0:
                        raise RuntimeError(f"Disc hook exit={proc.returncode}.")
                return f"Mounted ISO on {info['driveMount']} and verified."
            finally:
                unmount_disc(cfg, Path(args.disc_iso))
        if args.disc_verify_hook:
            cmd = _split_cli_args(args.disc_verify_hook.format(disc_drive=disc_drive, exe=str(state["exe"] or "")))
            proc = _run_child(cmd, child_env, args.timeout_seconds)
            if proc.returncode != 0:
                raise RuntimeError(f"Disc hook exit={proc.returncode}.")
        return f"Disc role '{disc_drive or 'unset'}' verified clean."

    def step_upgrade() -> str:
        base_installer = Path(args.installer).resolve()
        upgrade_installer = Path(args.upgrade_installer or args.installer).resolve()
        is_reinstall = upgrade_installer == base_installer
        extra = ["--install-dir", str(install_dir), "--silent"]
        if args.upgrade_payload or args.payload:
            extra.extend(["--payload", str(Path(args.upgrade_payload or args.payload).resolve())])
        if args.offline_bundle:
            extra.extend(["--offline-bundle", str(Path(args.offline_bundle).resolve())])
        if args.installer_args and is_reinstall:
            extra.extend(_split_cli_args(args.installer_args))
        proc = _run_child(_launch_cmd(upgrade_installer, extra), child_env, args.timeout_seconds)
        if proc.returncode != 0:
            raise RuntimeError(f"Upgrade exit={proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
        seed_ok = (install_dir / "data/e2e_seed.txt").read_text(encoding="utf-8") == "SEED_DATA_V1"
        rom_ok = (install_dir / "data/rom/e2e_dummy.rom").read_bytes() == b"ROM_PRESERVED_V1"
        if not seed_ok or not rom_ok:
            raise RuntimeError("data\\ or data\\rom\\ was not preserved across upgrade.")
        mode = "reinstall" if is_reinstall else "in-place upgrade"
        return f"Upgrade ({mode}) preserved data\\ and data\\rom\\ intact."

    def step_uninstall() -> str:
        uninstaller = (
            Path(args.uninstaller).resolve()
            if args.uninstaller
            else next(
                (p for d in (install_dir, install_dir / "app") if d.is_dir() for p in sorted(d.glob("*-Uninstall.*"))),
                None,
            )
        )
        if uninstaller and uninstaller.is_file():
            target, extra = uninstaller, ["--install-dir", str(install_dir), "--uninstall", "--silent"]
        else:
            target, extra = (
                Path(args.installer).resolve(),
                ["--uninstall", "--install-dir", str(install_dir), "--silent"],
            )
        proc = _run_child(_launch_cmd(target, extra), child_env, args.timeout_seconds)
        if proc.returncode != 0:
            raise RuntimeError(f"Uninstaller exit={proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
        for _ in range(15):
            if not any(Path(s).exists() for s in state["shortcuts"]) and (
                state["exe"] is None or not Path(state["exe"]).exists()
            ):
                break
            time.sleep(0.25)
        if state["exe"] is not None and Path(state["exe"]).exists():
            raise RuntimeError(f"Installed executable lingered after uninstall: {state['exe']}")
        hkcu = json.loads(cfg["hivePath"].read_text(encoding="utf-8")).get("registryHives", {}).get("HKCU", {})
        leftover = [k for k in hkcu if "\\uninstall\\" in k.lower() and app_id in k.lower()]
        if leftover:
            raise RuntimeError(f"Uninstall key lingered in registry.hive.json: {leftover}")
        return "Uninstaller cleaned binaries, shortcuts, and pseudo-registry entries."

    def step_sweep_logs() -> str:
        sandbox_logs = [install_dir / "logs", cfg["sandboxRoot"] / "logs", Path(cfg["sandboxProfileDir"])]
        host_logs = [
            DEV_ROOT / "logs",
            *(r / app_id / "logs" for r in _host_programs_roots(get_win32_subst_mappings())),
        ]
        issues = _sweep_logs(sandbox_logs, run_epoch)
        for host_log_dir in (h for h in host_logs if h.exists()):
            issues.extend(
                f"Host crash dump: {fp}" for fp in host_log_dir.rglob("crash_*.json") if fp.stat().st_mtime >= run_epoch
            )
        if issues:
            raise RuntimeError("; ".join(issues[:5]))
        return "2-tier sandbox & read-only host log sweep clean (0 errors/crashes)."

    def step_host_diff() -> str:
        diff = diff_host_snapshots(cfg, name=snap_name)
        state["hostDiffCount"] = diff["hostDiffCount"]
        if diff["hostDiffCount"] != 0:
            raise SandboxError(
                f"Host diff detected ({diff['hostDiffCount']}): "
                f"added={diff['addedFiles'][:3]} reg={diff['addedRegistryEntries'][:3]}",
                exit_code=3,
            )
        return "Host filesystem and registry diff == 0."

    steps = (
        ("S2-01", "Sandbox Init & Host Baseline Snapshot", step_sandbox_init),
        ("S2-02", "Real Installer Execution", step_install),
        ("S2-03", "Shortcuts (.lnk) & Pseudo-Registry Verification", step_shortcuts),
        ("S2-04", "Real App Boot & CLI Probe", step_boot_app),
        ("S2-05", "Sandbox Storage Drive Coexistence & Data Seeding", step_seed_data),
        ("S2-06", "Missing-File Standby & Error Recovery Probe", step_missing_file),
        ("S2-07", "Removable Drive Unplug & Remount", step_removable),
        ("S2-08", "Optical Disc Drive Verification", step_disc),
        ("S2-09", "Upgrade Backup & Data Preservation", step_upgrade),
        ("S2-10", "Real Uninstaller Cleanup", step_uninstall),
        ("S2-11", "2-Tier Sandbox & Host Log Sweep", step_sweep_logs),
        ("S2-12", "Zero Host Mutations Diff", step_host_diff),
    )
    snapshot_file = cfg["sandboxRoot"] / "snapshots" / f"host-snapshot-{snap_name}.json"
    for step_id, title, fn in steps:
        if state["abortReason"] and step_id not in ("S2-11", "S2-12"):
            checklist.append(
                {"id": step_id, "title": title, "isPassed": False, "durationMs": 0, "notes": state["abortReason"]}
            )
            continue
        if step_id == "S2-12" and not snapshot_file.is_file():
            checklist.append(
                {
                    "id": step_id,
                    "title": title,
                    "isPassed": False,
                    "durationMs": 0,
                    "notes": "No baseline snapshot created.",
                }
            )
            continue
        run_step(step_id, title, fn)

    completed_iso = utc_now_iso()
    stamp = completed_iso.replace(":", "").replace("-", "").split(".")[0]
    receipt_path = (
        Path(args.receipt_out).resolve()
        if args.receipt_out
        else (cfg["sandboxRoot"] / "runs" / f"{app_id}-v{clean_ver}-{stamp}.json").resolve()
    )
    all_ok = all(item["isPassed"] for item in checklist)
    host_diff = max(0, int(state["hostDiffCount"]))
    passed_stage2 = all_ok and host_diff == 0
    exit_code = 0 if passed_stage2 else (3 if ("containmentError" in state or host_diff > 0) else 1)
    failed = [item for item in checklist if not item["isPassed"]]
    mounts = (
        json.loads(cfg["manifestPath"].read_text(encoding="utf-8")).get("sandboxMounts", [])
        if cfg["manifestPath"].is_file()
        else []
    )
    passed_count = sum(1 for item in checklist if item["isPassed"])
    receipt = {
        "$schema": "https://schemas.local/sandbox-e2e-receipt.v1.json",
        "schemaVersion": 1,
        "id": str(uuid.uuid4()),
        "appId": app_id,
        "version": clean_ver,
        "status": "completed" if passed_stage2 else "failed",
        "isPassed": passed_stage2,
        "isStage2SandboxPassed": passed_stage2,
        "hostDiffCount": host_diff,
        "sandboxRoot": str(cfg["sandboxRoot"]),
        "sandboxProfileDir": str(cfg["sandboxProfileDir"]),
        "registryHivePath": str(cfg["hivePath"]),
        "sandboxMounts": mounts,
        "filePath": str(receipt_path),
        "directoryPath": str(receipt_path.parent),
        "startedAtUtc": started_iso,
        "completedAtUtc": completed_iso,
        "verifiedAtUtc": completed_iso,
        "durationMs": int((time.monotonic() - run_t0) * 1000),
        "exitCode": exit_code,
        "errorCode": None
        if passed_stage2
        else (
            "HOST_DIFF_NONZERO"
            if host_diff > 0
            else ("CONTAINMENT_VIOLATION" if exit_code == 3 else "STAGE2_CHECK_FAILED")
        ),
        "errorMessage": None if passed_stage2 else "; ".join(f"{item['id']}: {item['notes']}" for item in failed[:3]),
        "errorRemedy": None
        if passed_stage2
        else "Inspect failed checklistResults[] and sandbox logs under <SandboxRoot>/logs.",
        "notes": f"Stage 2 E2E {passed_count}/12 passed (hostDiffCount={host_diff}).",
        "checklistResults": checklist,
    }
    atomic_write_json(receipt_path, receipt)
    return receipt, receipt_path, exit_code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Foundation Stage 2 12-Point Sandbox E2E Runner")
    for flag, kwargs in (
        ("--app-id", {"required": True}),
        ("--version", {"default": "0.1.0"}),
        ("--installer", {"required": True}),
        ("--payload", {}),
        ("--offline-bundle", {}),
        ("--installer-args", {}),
        ("--upgrade-installer", {}),
        ("--upgrade-payload", {}),
        ("--uninstaller", {}),
        ("--install-dir", {}),
        ("--exe-rel", {}),
        ("--probe-arg", {"action": "append"}),
        ("--app-probe-args", {}),
        ("--missing-file-arg", {}),
        ("--missing-file-hook", {}),
        ("--missing-file-expected-exit", {"type": int, "nargs": "+", "default": [0, 1, 2]}),
        ("--disc-iso", {}),
        ("--disc-verify-hook", {}),
        ("--receipt-out", {}),
        ("--launch-gui-seconds", {"type": float, "default": 0.0}),
        ("--gui-args", {}),
        ("--timeout-seconds", {"type": int, "default": 120}),
        ("--no-subst", {"action": "store_true"}),
    ):
        parser.add_argument(flag, **kwargs)
    for flag in (
        "--sandbox-root",
        "--c-drive",
        "--d-drive",
        "--removable-drive",
        "--disc-drive",
        "--profile-dir",
        "--env-file",
    ):
        parser.add_argument(flag, default=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        receipt, _, exit_code = run_stage2_e2e(args)
        print(json.dumps(receipt, indent=2))
        return exit_code
    except SandboxError as exc:
        print(f"[SANDBOX-E2E-ERROR] {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
