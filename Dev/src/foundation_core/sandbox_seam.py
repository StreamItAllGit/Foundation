# @module: foundation_core.sandbox_seam
# @purpose: Process-env 4-drive sandbox resolution, known-folder mapping, and ExitCode=3 containment guards.
# @depends-on: collections.abc, contextlib, dataclasses, os, pathlib, string, tempfile, ._io, ._sandbox_win32
# @exports: CONTAINMENT_EXIT_CODE, SandboxContainmentError, is_containment_violation, SandboxMountSpec,
#           SandboxResolution, get_subst_mappings, resolve_sandbox_environment, resolve_known_folders, get_known_folder,
#           is_path_within_sandbox, assert_sandbox_path_if_active, map_host_path_to_sandbox

from __future__ import annotations

import os
import string
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from ._io import TRUTHY_VALUES, lookup_env_ci
from ._sandbox_win32 import (
    DRIVE_FIXED as _DRIVE_FIXED,
)
from ._sandbox_win32 import (
    get_kernel32 as _get_kernel32,
)
from ._sandbox_win32 import (
    get_subst_mappings as _win32_subst_mappings,
)
from ._sandbox_win32 import (
    query_win_known_folders as _win32_known_folders,
)
from ._sandbox_win32 import (
    to_long_path as _win32_to_long_path,
)

CONTAINMENT_EXIT_CODE: int = 3
_DRIVE_ROLES: tuple[tuple[str, str], ...] = (
    ("SANDBOX_C_DRIVE", "system_drive_root"),
    ("SANDBOX_D_DRIVE", "storage_drive_root"),
    ("SANDBOX_REMOVABLE_DRIVE", "removable_drive_root"),
    ("SANDBOX_DISC_DRIVE", "disc_drive_root"),
)
_SYSTEM_FOLDER_ENVS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Windows", ("SystemRoot", "WINDIR")),
    ("ProgramFiles", ("ProgramFiles",)),
    ("ProgramFilesX86", ("ProgramFiles(x86)",)),
    ("ProgramData", ("ProgramData",)),
)
_HOST_MAP_ORDER: tuple[str, ...] = (
    "Startup",
    "Programs",
    "StartMenu",
    "LocalApplicationData",
    "ApplicationData",
    "DesktopDirectory",
    "MyDocuments",
    "ProgramFilesX86",
    "ProgramFiles",
    "CommonApplicationData",
    "Windows",
    "UserProfile",
)


class SandboxContainmentError(ValueError):
    def __init__(self, message: str, exit_code: int = CONTAINMENT_EXIT_CODE) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def is_containment_violation(exc: BaseException) -> bool:
    return isinstance(exc, SandboxContainmentError) or getattr(exc, "exit_code", None) == CONTAINMENT_EXIT_CODE


@dataclass(slots=True, frozen=True)
class SandboxMountSpec:
    drive_role: str
    drive_mount: str
    directory_path: Path | None
    is_enabled: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "driveRole": self.drive_role,
            "driveMount": self.drive_mount,
            "directoryPath": str(self.directory_path) if self.directory_path is not None else None,
            "isEnabled": self.is_enabled,
        }


@dataclass(slots=True, frozen=True)
class SandboxResolution:
    is_sandbox_active: bool
    sandbox_root: Path | None = None
    system_drive_root: Path | None = None
    storage_drive_root: Path | None = None
    removable_drive_root: Path | None = None
    disc_drive_root: Path | None = None
    sandbox_profile_dir: Path | None = None
    registry_hive_path: Path | None = None
    registry_baseline_path: Path | None = None
    registry_lock_path: Path | None = None
    mounts: tuple[SandboxMountSpec, ...] = ()
    backing_roots: tuple[Path, ...] = ()


@dataclass(slots=True, frozen=True)
class _HostCollisionRoots:
    forbidden: tuple[Path, ...]
    user_homes: tuple[Path, ...]
    temp_roots: tuple[Path, ...]
    blocked_drive_roots: tuple[Path, ...]


def _path_exists_safe(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _clean_path_text(raw: str | Path) -> str:
    text = str(raw).strip().strip('"')
    if not text or "\x00" in text:
        raise SandboxContainmentError("Fail-Closed Containment Violation: empty or null-byte path is not permitted.")

    if os.name != "nt":
        return text

    if text[:4].replace("/", "\\") in ("\\\\?\\", "\\\\.\\"):
        if text[2] == ".":
            raise SandboxContainmentError(
                f"Fail-Closed Containment Violation: device namespace path '{text}' is not permitted."
            )

        rest = text[4:]
        if rest[:4].replace("/", "\\").upper() == "UNC\\":
            unc_body = rest[4:]
            if not unc_body.strip("\\/"):
                raise SandboxContainmentError(f"Fail-Closed Containment Violation: empty extended UNC path '{text}'.")

            text = "\\\\" + unc_body
        elif len(rest) >= 2 and rest[0].isalpha() and rest[1] == ":" and (len(rest) == 2 or rest[2] in "\\/"):
            text = rest
        else:
            raise SandboxContainmentError(f"Fail-Closed Containment Violation: unsupported extended path '{text}'.")

    if len(text) == 2 and text[1] == ":" and text[0].isalpha():
        return f"{text[0].upper()}:{os.sep}"

    return text


def _normalize_path(raw: str | Path) -> Path:
    resolved_abs = os.path.abspath(_clean_path_text(raw))
    if os.name == "nt" and resolved_abs[:4] in ("\\\\?\\", "\\\\.\\"):
        raise SandboxContainmentError(f"Fail-Closed Containment Violation: unsupported extended path '{resolved_abs}'.")

    return Path(resolved_abs)


def _to_long_path(path: Path) -> Path:
    return _win32_to_long_path(_normalize_path(path))


def _norm_key_plain(path: Path) -> Path:
    return Path(os.path.normcase(os.path.abspath(str(path))))


def _norm_key(path: Path) -> Path:
    return _norm_key_plain(_to_long_path(path))


def _is_same_or_child_key(cand_k: Path, root_k: Path) -> bool:
    return cand_k == root_k or root_k in cand_k.parents


def get_subst_mappings() -> dict[str, Path]:
    return _win32_subst_mappings(_normalize_path)


def _resolve_backing_path(raw: str | Path, subst_map: Mapping[str, Path]) -> Path:
    cleaned = _clean_path_text(raw)
    norm = Path(os.path.abspath(cleaned))
    if os.name != "nt":
        with suppress(OSError):
            return _normalize_path(Path(cleaned).resolve())

        return norm

    upper_map = {k.upper(): v for k, v in subst_map.items()}
    seen: set[str] = set()
    uncollapsed: str | None = cleaned
    while True:
        drive = os.path.splitdrive(str(norm))[0].upper()
        if drive in upper_map:
            if drive in seen:
                raise SandboxContainmentError(f"Fail-Closed Containment Violation: cyclic subst mapping on '{drive}'.")

            seen.add(drive)
            rel = str(norm)[len(drive) :].lstrip("\\/")
            target = _normalize_path(upper_map[drive])
            norm = _normalize_path(target / rel) if rel else target
            uncollapsed = None
            continue

        probe = uncollapsed if uncollapsed is not None else str(norm)
        resolved = norm
        with suppress(OSError):
            resolved = _normalize_path(Path(probe).resolve())

        uncollapsed = None
        if resolved == norm:
            break

        next_drive = os.path.splitdrive(str(resolved))[0].upper()
        norm = resolved
        if next_drive in upper_map:
            continue

        break

    return norm


def _collect_host_collision_roots(subst_map: Mapping[str, Path], scopes: list[Path]) -> _HostCollisionRoots:
    forbidden: list[Path] = []
    user_homes: list[Path] = []
    temp_roots: list[Path] = []
    blocked_drives: list[Path] = []
    upper_subst = {k.upper(): v for k, v in subst_map.items()}
    k32 = _get_kernel32()
    win_kf = _win32_known_folders(_normalize_path) if k32 is not None else {}
    scope_keys = [_norm_key(sc) for sc in scopes]

    def _in_scopes(p: Path) -> bool:
        pk = _norm_key(p)
        return any(_is_same_or_child_key(pk, sk) for sk in scope_keys)

    def _is_host_env(p: Path) -> bool:
        if _in_scopes(p):
            return False

        drv = os.path.splitdrive(str(p))[0].upper()
        if k32 is None:
            return True

        return bool(drv) and drv not in upper_subst and int(k32.GetDriveTypeW(f"{drv}{os.sep}")) == _DRIVE_FIXED

    if k32 is not None:
        mask = int(k32.GetLogicalDrives())
        for idx, ch in enumerate(string.ascii_uppercase):
            tag, drv = f"{ch}:", Path(f"{ch}:{os.sep}")
            if not (mask & (1 << idx)) or tag in upper_subst:
                continue

            if int(k32.GetDriveTypeW(str(drv))) != _DRIVE_FIXED:
                continue

            if tag == "D:" or any(_path_exists_safe(drv / m) for m in ("Programs", "Projects", "Windows", "Users")):
                blocked_drives.append(drv)

            for folder in ("Programs", "Projects"):
                if _path_exists_safe(cand := drv / folder):
                    forbidden.append(_normalize_path(cand))

    for kf_key, env_keys in _SYSTEM_FOLDER_ENVS:
        val = win_kf.get(kf_key) or next((_normalize_path(e) for v in env_keys if (e := os.environ.get(v))), None)
        if val is not None:
            forbidden.append(val)

    env_profile = _to_long_path(_normalize_path(raw_up)) if (raw_up := os.environ.get("USERPROFILE")) else None
    env_profile_k = _norm_key_plain(env_profile) if env_profile is not None else None

    def _unmap_kf(kf_key: str, default_rel: tuple[str, ...], fallback_home: Path) -> Path:
        raw_kf = win_kf.get(kf_key)
        cand_long = _to_long_path(raw_kf) if raw_kf is not None else fallback_home.joinpath(*default_rel)
        if (
            env_profile is not None
            and env_profile_k is not None
            and env_profile_k != _norm_key_plain(fallback_home)
            and _is_same_or_child_key(_norm_key_plain(cand_long), env_profile_k)
        ):
            rel = cand_long.parts[len(env_profile.parts) :]
            return fallback_home.joinpath(*rel) if rel else fallback_home.joinpath(*default_rel)

        return cand_long

    if "Profile" in win_kf:
        homes = [_to_long_path(win_kf["Profile"])]
    else:
        raw_homes: list[str | Path] = []
        with suppress(RuntimeError):
            raw_homes.append(Path.home())

        for env_key in ("USERPROFILE", "HOME"):
            if env_val := os.environ.get(env_key):
                raw_homes.append(env_val)

        homes = [p for raw in raw_homes if _is_host_env(p := _to_long_path(_normalize_path(raw)))]

    primary_home = homes[0] if homes else None
    la_raw = (
        _unmap_kf("LocalAppData", ("AppData", "Local"), primary_home)
        if primary_home is not None and "LocalAppData" in win_kf
        else win_kf.get("LocalAppData")
    )
    ra_raw = (
        _unmap_kf("RoamingAppData", ("AppData", "Roaming"), primary_home)
        if primary_home is not None and "RoamingAppData" in win_kf
        else win_kf.get("RoamingAppData")
    )
    if la_raw is not None:
        la: Path | None = la_raw
    elif (v := os.environ.get("LOCALAPPDATA")) and _is_host_env(p := _to_long_path(_normalize_path(v))):
        la = p
    else:
        la = None

    if ra_raw is not None:
        ra: Path | None = ra_raw
    elif (v := os.environ.get("APPDATA")) and _is_host_env(p := _to_long_path(_normalize_path(v))):
        ra = p
    else:
        ra = None

    if la is not None:
        user_homes.append(la)
        forbidden.append(la / "Programs")
        temp_roots.append(la / "Temp")

    if ra is not None:
        forbidden.append(ra)

    for h in homes:
        user_homes.append(h)
        forbidden.append(_unmap_kf("Desktop", ("Desktop",), h))
        forbidden.append(_unmap_kf("Documents", ("Documents",), h))

    with suppress(OSError):
        if not _in_scopes(st := _normalize_path(tempfile.gettempdir())):
            temp_roots.append(st)

    forbid_keys = [_norm_key(f) for f in forbidden]
    user_keys = [_norm_key(u) for u in user_homes]
    clean_temps: list[Path] = []
    for cand_t in dict.fromkeys(temp_roots):
        tk = _norm_key(cand_t)
        if any(_is_same_or_child_key(tk, fk) or _is_same_or_child_key(fk, tk) for fk in forbid_keys):
            continue

        if any(_is_same_or_child_key(uk, tk) for uk in user_keys):
            continue

        clean_temps.append(cand_t)

    return _HostCollisionRoots(tuple(forbidden), tuple(user_homes), tuple(clean_temps), tuple(blocked_drives))


def _validate_not_host_collision(
    label: str,
    candidate: Path,
    subst_map: Mapping[str, Path],
    host_roots: _HostCollisionRoots,
) -> Path:
    backing = _resolve_backing_path(candidate, subst_map)
    forbid_keys = [_norm_key(f) for f in host_roots.forbidden]
    user_keys = [_norm_key(u) for u in host_roots.user_homes]
    temp_keys = [_norm_key(t) for t in host_roots.temp_roots]
    blocked_keys = [_norm_key(d) for d in host_roots.blocked_drive_roots]
    for probe in (candidate, backing):
        pk = _norm_key(probe)
        if pk in blocked_keys:
            raise SandboxContainmentError(
                f"Fail-Closed Sandbox Host Collision ({label}): '{probe}' targets a protected host drive root."
            )

        for host_root, hk in zip(host_roots.forbidden, forbid_keys, strict=True):
            if _is_same_or_child_key(pk, hk) or _is_same_or_child_key(hk, pk):
                raise SandboxContainmentError(
                    f"Fail-Closed Sandbox Host Collision ({label}): '{probe}' collides with '{host_root}'."
                )

        for user_root, uk in zip(host_roots.user_homes, user_keys, strict=True):
            in_temp = any(pk != tk and _is_same_or_child_key(pk, tk) for tk in temp_keys)
            if _is_same_or_child_key(uk, pk) or (_is_same_or_child_key(pk, uk) and not in_temp):
                raise SandboxContainmentError(
                    f"Fail-Closed Sandbox Host Collision ({label}): '{probe}' collides with user root '{user_root}'."
                )

    return backing


def resolve_sandbox_environment(env_override: Mapping[str, str | None] | None = None) -> SandboxResolution:
    env: Mapping[str, str | None] = os.environ if env_override is None else env_override
    iso_val = lookup_env_ci(env, "APP_ISOLATED_TEST")
    raw_root = lookup_env_ci(env, "FOUNDATION_SANDBOX_ROOT")
    if (iso_val is not None and iso_val.lower() in TRUTHY_VALUES) or not raw_root:
        return SandboxResolution(is_sandbox_active=False)

    subst_map = get_subst_mappings()
    sandbox_root = _normalize_path(raw_root)
    raw_c = lookup_env_ci(env, "SANDBOX_C_DRIVE")
    raw_profile = lookup_env_ci(env, "FOUNDATION_SANDBOX_PROFILE_DIR")
    c_norm = _normalize_path(raw_c) if raw_c else None
    profile_dir = (
        _normalize_path(raw_profile) if raw_profile else ((c_norm or (sandbox_root / "C")) / "Users" / "Sandbox")
    )
    scopes: list[Path] = []
    for p in [profile_dir, *(_normalize_path(v) for r, _ in _DRIVE_ROLES if (v := lookup_env_ci(env, r)))]:
        scopes.extend((p, _resolve_backing_path(p, subst_map)))

    host_roots = _collect_host_collision_roots(subst_map, scopes)
    backings = [_validate_not_host_collision("FOUNDATION_SANDBOX_ROOT", sandbox_root, subst_map, host_roots)]
    drives: dict[str, Path | None] = {}
    mounts: list[SandboxMountSpec] = []
    for env_key, field_name in _DRIVE_ROLES:
        norm_drive = _normalize_path(raw_d) if (raw_d := lookup_env_ci(env, env_key)) else None
        backing = _validate_not_host_collision(env_key, norm_drive, subst_map, host_roots) if norm_drive else None
        if backing is not None:
            backings.append(backing)

        drives[field_name] = norm_drive
        mount = (os.path.splitdrive(str(norm_drive))[0] or str(norm_drive)) if norm_drive else ""
        mounts.append(SandboxMountSpec(env_key, mount, backing, norm_drive is not None))

    backings.append(_validate_not_host_collision("FOUNDATION_SANDBOX_PROFILE_DIR", profile_dir, subst_map, host_roots))
    return SandboxResolution(
        is_sandbox_active=True,
        sandbox_root=sandbox_root,
        system_drive_root=drives["system_drive_root"],
        storage_drive_root=drives["storage_drive_root"],
        removable_drive_root=drives["removable_drive_root"],
        disc_drive_root=drives["disc_drive_root"],
        sandbox_profile_dir=profile_dir,
        registry_hive_path=sandbox_root / "registry" / "registry.hive.json",
        registry_baseline_path=sandbox_root / "registry" / "registry.baseline.json",
        registry_lock_path=sandbox_root / "locks" / "registry.hive.lock",
        mounts=tuple(mounts),
        backing_roots=tuple(dict.fromkeys(backings)),
    )


def _build_known_folder_map(
    profile: Path,
    local_app: Path,
    roaming_app: Path,
    prog_files: Path,
    prog_x86: Path,
    common_app: Path,
    windows: Path,
) -> dict[str, Path]:
    start_menu = roaming_app / "Microsoft" / "Windows" / "Start Menu"
    programs = start_menu / "Programs"
    return {
        "UserProfile": profile,
        "LocalApplicationData": local_app,
        "ApplicationData": roaming_app,
        "Desktop": profile / "Desktop",
        "DesktopDirectory": profile / "Desktop",
        "MyDocuments": profile / "Documents",
        "Personal": profile / "Documents",
        "StartMenu": start_menu,
        "Programs": programs,
        "Startup": programs / "Startup",
        "ProgramFiles": prog_files,
        "ProgramFilesX86": prog_x86,
        "CommonApplicationData": common_app,
        "Windows": windows,
    }


def _host_known_folders(env: Mapping[str, str | None]) -> dict[str, Path]:
    profile = _normalize_path(lookup_env_ci(env, "USERPROFILE") or lookup_env_ci(env, "HOME") or Path.home())
    sys_drive = _normalize_path(lookup_env_ci(env, "SystemDrive") or profile.anchor or os.sep)
    return _build_known_folder_map(
        profile,
        _normalize_path(lookup_env_ci(env, "LOCALAPPDATA") or (profile / "AppData" / "Local")),
        _normalize_path(lookup_env_ci(env, "APPDATA") or (profile / "AppData" / "Roaming")),
        _normalize_path(lookup_env_ci(env, "ProgramFiles") or (sys_drive / "Program Files")),
        _normalize_path(lookup_env_ci(env, "ProgramFiles(x86)") or (sys_drive / "Program Files (x86)")),
        _normalize_path(lookup_env_ci(env, "ProgramData") or (sys_drive / "ProgramData")),
        _normalize_path(lookup_env_ci(env, "SystemRoot") or lookup_env_ci(env, "WINDIR") or (sys_drive / "Windows")),
    )


def resolve_known_folders(
    resolution: SandboxResolution | None = None,
    env_override: Mapping[str, str | None] | None = None,
) -> dict[str, Path]:
    res = resolution if resolution is not None else resolve_sandbox_environment(env_override)
    if not res.is_sandbox_active or res.sandbox_root is None:
        return _host_known_folders(os.environ if env_override is None else env_override)

    c_root = res.system_drive_root or (res.sandbox_root / "C")
    profile = res.sandbox_profile_dir or (c_root / "Users" / "Sandbox")
    return _build_known_folder_map(
        profile,
        profile / "AppData" / "Local",
        profile / "AppData" / "Roaming",
        c_root / "Program Files",
        c_root / "Program Files (x86)",
        c_root / "ProgramData",
        c_root / "Windows",
    )


def get_known_folder(
    folder_name: str,
    resolution: SandboxResolution | None = None,
    env_override: Mapping[str, str | None] | None = None,
) -> Path:
    target = folder_name.strip().lower()
    for key, path in resolve_known_folders(resolution, env_override).items():
        if key.lower() == target:
            return path

    raise KeyError(f"Unknown folder name '{folder_name}'.")


def is_path_within_sandbox(
    candidate_path: str | Path,
    resolution: SandboxResolution | None = None,
    env_override: Mapping[str, str | None] | None = None,
) -> bool:
    res = resolution if resolution is not None else resolve_sandbox_environment(env_override)
    if not res.is_sandbox_active:
        return False

    raw_allowed = (
        res.sandbox_root,
        res.system_drive_root,
        res.storage_drive_root,
        res.removable_drive_root,
        res.disc_drive_root,
        res.sandbox_profile_dir,
        *res.backing_roots,
    )
    allowed_keys = [_norm_key(r) for r in dict.fromkeys(r for r in raw_allowed if r is not None)]
    logical = _normalize_path(candidate_path)
    if not any(_is_same_or_child_key(_norm_key(logical), rk) for rk in allowed_keys):
        return False

    backing_k = _norm_key(_resolve_backing_path(candidate_path, get_subst_mappings()))
    return any(_is_same_or_child_key(backing_k, rk) for rk in allowed_keys)


def assert_sandbox_path_if_active(
    candidate_path: str | Path,
    resolution: SandboxResolution | None = None,
    env_override: Mapping[str, str | None] | None = None,
) -> Path:
    res = resolution if resolution is not None else resolve_sandbox_environment(env_override)
    normalized = _normalize_path(candidate_path)
    if res.is_sandbox_active and not is_path_within_sandbox(candidate_path, res):
        raise SandboxContainmentError(
            f"Fail-Closed Sandbox Containment Violation: '{normalized}' escapes '{res.sandbox_root}'."
        )

    return normalized


def map_host_path_to_sandbox(
    host_path: str | Path,
    resolution: SandboxResolution | None = None,
    env_override: Mapping[str, str | None] | None = None,
) -> Path:
    res = resolution if resolution is not None else resolve_sandbox_environment(env_override)
    normalized = _normalize_path(host_path)
    if not res.is_sandbox_active or is_path_within_sandbox(host_path, res):
        return normalized

    host_folders = _host_known_folders(os.environ if env_override is None else env_override)
    sandbox_folders = resolve_known_folders(res, env_override)
    norm_long = _to_long_path(normalized)
    norm_k = _norm_key_plain(norm_long)
    for key in _HOST_MAP_ORDER:
        host_long = _to_long_path(host_folders[key])
        if _is_same_or_child_key(norm_k, _norm_key_plain(host_long)):
            rel_parts = norm_long.parts[len(host_long.parts) :]
            return sandbox_folders[key].joinpath(*rel_parts) if rel_parts else sandbox_folders[key]

    raise SandboxContainmentError(
        f"Fail-Closed Sandbox Containment Violation: cannot map '{normalized}' into active sandbox."
    )
