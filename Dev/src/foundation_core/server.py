# @module: foundation_core.server
# @purpose: Pure-stdlib Python parity for Foundation.Server TieredAuthEngine (PBKDF2/HMAC wire-compatible with C#) and suite.manifest.json v2 resolution.
# @depends-on: contextlib, dataclasses, hashlib, hmac, ipaddress, json, os, pathlib, secrets, socket, time, typing
# @exports: DEFAULT_SESSION_LIFETIME_SECONDS, TieredAuthConfig, TieredAuthEvaluation, TieredAuthEngine, load_or_build_suite_manifest

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import time
from typing import Any, Callable, Mapping

DEFAULT_SESSION_LIFETIME_SECONDS: int = 30 * 24 * 60 * 60
_TAILSCALE_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_TAILSCALE_ULA = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
_HOST_NAME = socket.gethostname()


@dataclass(frozen=True, slots=True)
class TieredAuthConfig:
    trust_localhost: bool = True
    trust_tailscale_serve_headers: bool = True
    require_remote_password: bool = True
    admin_password_hash: str = ""
    admin_password_salt: str = ""
    api_token: str = ""
    custom_token_header_name: str = "X-ShadowLibrary-Token"
    session_cookie_name: str = "sl_session"


@dataclass(slots=True)
class TieredAuthEvaluation:
    is_authorized: bool
    identity_mode: str = "Anonymous"
    user_display: str = "Local Operator"
    is_loopback: bool = False
    is_tailscale: bool = False
    requires_initial_password_setup: bool = False


def _header_get(headers: Mapping[str, str], target_name: str, target_lower: str | None = None) -> str | None:
    if not headers:
        return None
    val = headers.get(target_name)
    if val is not None:
        return val
    low = target_lower if target_lower is not None else target_name.lower()
    if low != target_name:
        val = headers.get(low)
        if val is not None:
            return val
    for k, v in headers.items():
        if k.lower() == low:
            return v
    return None


def _is_tailscale_ip(parsed_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
    return parsed_ip is not None and (
        (isinstance(parsed_ip, ipaddress.IPv4Address) and parsed_ip in _TAILSCALE_CGNAT)
        or (isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip in _TAILSCALE_ULA)
    )


def _parse_ip(raw_ip: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw_ip or not raw_ip.strip():
        return None
    with suppress(ValueError):
        addr = ipaddress.ip_address(raw_ip.strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        return addr
    return None


class TieredAuthEngine:
    """Wire-compatible Python parity for Foundation.Server.TieredAuthEngine."""

    @staticmethod
    def load_or_create_signing_key(
        directory_path: str | Path,
        key_file_name: str = ".sl_cookie_secret.key",
    ) -> bytes:
        try:
            target_dir = Path(directory_path)
            target_dir.mkdir(parents=True, exist_ok=True)
            key_path = target_dir / key_file_name
            if key_path.exists():
                hex_text = key_path.read_text(encoding="utf-8").strip()
                if len(hex_text) >= 64:
                    return bytes.fromhex(hex_text[:64])
            key_bytes = secrets.token_bytes(32)
            key_path.write_text(key_bytes.hex().upper(), encoding="utf-8")
            return key_bytes
        except Exception:
            return secrets.token_bytes(32)

    @staticmethod
    def hash_password(plain_password: str) -> tuple[str, str]:
        salt = secrets.token_bytes(16)
        derived = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, 100_000, dklen=32)
        return (derived.hex().upper(), salt.hex().upper())

    @staticmethod
    def verify_password(plain_password: str, stored_hash_hex: str, stored_salt_hex: str) -> bool:
        if not stored_hash_hex.strip() or not stored_salt_hex.strip():
            return False
        try:
            salt = bytes.fromhex(stored_salt_hex.strip())
            expected = bytes.fromhex(stored_hash_hex.strip())
            actual = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, 100_000, dklen=len(expected))
            return hmac.compare_digest(expected, actual)
        except Exception:
            return False

    @staticmethod
    def create_session_cookie_value(
        hmac_secret: bytes,
        lifetime_seconds: int = DEFAULT_SESSION_LIFETIME_SECONDS,
        identity: str = "sladmin",
    ) -> str:
        exp_unix = int(time.time()) + int(lifetime_seconds)
        safe_id = "sladmin" if not identity.strip() else identity.replace(":", "_").replace(".", "_")
        payload = f"{safe_id}:{exp_unix}"
        sig = hmac.new(hmac_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest().lower()
        return f"{payload}.{sig}"

    @staticmethod
    def validate_session_cookie_value(hmac_secret: bytes, cookie_value: str | None) -> bool:
        if not cookie_value or not cookie_value.strip():
            return False
        dot = cookie_value.rfind(".")
        if dot <= 0 or dot >= len(cookie_value) - 1:
            return False
        payload = cookie_value[:dot]
        sig_hex = cookie_value[dot + 1 :]
        try:
            expected_sig = hmac.new(hmac_secret, payload.encode("utf-8"), hashlib.sha256).digest()
            actual_sig = bytes.fromhex(sig_hex)
            if not hmac.compare_digest(expected_sig, actual_sig):
                return False
            parts = payload.split(":")
            if len(parts) != 2:
                return False
            exp_unix = int(parts[1])
            return int(time.time()) <= exp_unix
        except Exception:
            return False

    @staticmethod
    def is_tailscale_cgnat_ipv4(ip_str: str | None) -> bool:
        parsed = _parse_ip(ip_str)
        return isinstance(parsed, ipaddress.IPv4Address) and parsed in _TAILSCALE_CGNAT

    @staticmethod
    def is_tailscale_ula_ipv6(ip_str: str | None) -> bool:
        parsed = _parse_ip(ip_str)
        return isinstance(parsed, ipaddress.IPv6Address) and parsed in _TAILSCALE_ULA

    @classmethod
    def evaluate_request(
        cls,
        *,
        headers: Mapping[str, str],
        query_params: Mapping[str, str] | None,
        cookies: Mapping[str, str] | None,
        remote_ip: str | None,
        cfg: TieredAuthConfig,
        hmac_secret: bytes,
    ) -> TieredAuthEvaluation:
        parsed_ip = _parse_ip(remote_ip)
        has_forwarded = _header_get(headers, "X-Forwarded-For", "x-forwarded-for") is not None
        is_raw_loopback = parsed_ip is None or parsed_ip.is_loopback
        is_direct_loopback = is_raw_loopback and not has_forwarded
        has_password = bool(cfg.admin_password_hash.strip() and cfg.admin_password_salt.strip())
        api_tok = cfg.api_token.strip()
        api_tok_bytes = api_tok.encode("utf-8") if api_tok else b""

        if api_tok_bytes and headers:
            supplied: str | None = None
            if cfg.custom_token_header_name.strip():
                custom_val = _header_get(headers, cfg.custom_token_header_name)
                if custom_val and custom_val.strip():
                    supplied = custom_val.strip()
            if supplied is None:
                auth_hdr = _header_get(headers, "Authorization", "authorization") or ""
                if len(auth_hdr) > 7 and auth_hdr[:7].lower() == "bearer ":
                    supplied = auth_hdr[7:].strip()
            if supplied and hmac.compare_digest(supplied.encode("utf-8"), api_tok_bytes):
                return TieredAuthEvaluation(
                    is_authorized=True,
                    identity_mode="ApiToken",
                    user_display="API / MCP Client",
                    is_loopback=is_direct_loopback,
                    is_tailscale=_is_tailscale_ip(parsed_ip),
                )

        if is_raw_loopback and cfg.trust_tailscale_serve_headers and headers:
            ts_login = _header_get(headers, "Tailscale-User-Login", "tailscale-user-login")
            if ts_login and ts_login.strip():
                return TieredAuthEvaluation(
                    is_authorized=True,
                    identity_mode="TailscaleServe",
                    user_display=ts_login.strip(),
                    is_loopback=False,
                    is_tailscale=True,
                )

        if is_direct_loopback and cfg.trust_localhost:
            host_label = f"{_HOST_NAME}\\{os.environ.get('USERNAME') or 'Local'}"
            return TieredAuthEvaluation(
                is_authorized=True,
                identity_mode="Localhost",
                user_display=host_label,
                is_loopback=True,
                is_tailscale=False,
                requires_initial_password_setup=cfg.require_remote_password and not has_password,
            )

        is_tailscale_ip = _is_tailscale_ip(parsed_ip)
        if cookies and cfg.session_cookie_name in cookies:
            if cls.validate_session_cookie_value(hmac_secret, cookies[cfg.session_cookie_name]):
                return TieredAuthEvaluation(
                    is_authorized=True,
                    identity_mode="SessionCookie",
                    user_display="Tailscale Admin" if is_tailscale_ip else "Authenticated Admin",
                    is_loopback=is_direct_loopback,
                    is_tailscale=is_tailscale_ip,
                )

        access_tok = query_params.get("access_token", "") if query_params else ""
        if access_tok and (
            (api_tok_bytes and hmac.compare_digest(access_tok.encode("utf-8"), api_tok_bytes))
            or cls.validate_session_cookie_value(hmac_secret, access_tok)
        ):
            return TieredAuthEvaluation(
                is_authorized=True,
                identity_mode="SignalRQueryToken",
                user_display="SignalR Client",
                is_loopback=is_direct_loopback,
                is_tailscale=is_tailscale_ip,
            )

        if not has_password and not cfg.require_remote_password:
            return TieredAuthEvaluation(
                is_authorized=True,
                identity_mode="TailscaleDirect" if is_tailscale_ip else "OpenLan",
                user_display="Tailscale Operator" if is_tailscale_ip else "LAN Operator",
                is_loopback=is_direct_loopback,
                is_tailscale=is_tailscale_ip,
            )

        return TieredAuthEvaluation(
            is_authorized=False,
            identity_mode="SetupRequired" if not has_password else "Unauthorized",
            user_display="Anonymous",
            is_loopback=is_direct_loopback,
            is_tailscale=is_tailscale_ip,
            requires_initial_password_setup=not has_password,
        )


def load_or_build_suite_manifest(
    fallback_factory: Callable[[], dict[str, Any]],
    base_directory: str | Path | None = None,
) -> dict[str, Any]:
    """Loads suite.manifest.json v2 from base_directory or parent directory before invoking fallback."""
    root = Path(base_directory) if base_directory is not None else Path.cwd()
    for cand in (root / "suite.manifest.json", root.parent / "suite.manifest.json"):
        with suppress(OSError, json.JSONDecodeError, ValueError):
            with cand.open("rb") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                return parsed
    return fallback_factory()
