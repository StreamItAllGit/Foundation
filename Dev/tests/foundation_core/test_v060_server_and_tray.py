# @module: foundation_core.tests.test_v060_server_and_tray
# @purpose: Verifies v0.6.0 TrayDaemonHost lifecycle/zombie-cleanup, TieredAuthEngine parity, and FoundationCompanionHttpServer 401/SSE/disconnect teardown.
# @depends-on: http.client, json, pathlib, sys, tempfile, time, unittest, urllib.error, urllib.request
# @exports: TestV060ServerAndTray

from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

import foundation_core
from foundation_core import (
    BoundedSseLogBroker,
    FoundationCompanionHttpServer,
    HeadlessTrayBackend,
    RollingLogSink,
    TieredAuthConfig,
    TieredAuthEngine,
    TrayDaemonHost,
    TrayDaemonOptions,
    TrayMenuItem,
)


class TestV060ServerAndTray(unittest.TestCase):
    def test_tiered_auth_engine_passwords_cookies_and_evaluation_parity(self) -> None:
        hash_hex, salt_hex = TieredAuthEngine.hash_password("CorrectHorseBatteryStaple!")
        self.assertEqual(len(hash_hex), 64)
        self.assertEqual(len(salt_hex), 32)
        self.assertTrue(hash_hex.isupper())
        self.assertTrue(TieredAuthEngine.verify_password("CorrectHorseBatteryStaple!", hash_hex, salt_hex))
        self.assertFalse(TieredAuthEngine.verify_password("WrongPassword", hash_hex, salt_hex))

        with tempfile.TemporaryDirectory() as tmp:
            secret = TieredAuthEngine.load_or_create_signing_key(tmp)
            self.assertEqual(len(secret), 32)
            cookie_val = TieredAuthEngine.create_session_cookie_value(secret, 600, "admin")
            self.assertTrue(TieredAuthEngine.validate_session_cookie_value(secret, cookie_val))
            self.assertFalse(TieredAuthEngine.validate_session_cookie_value(secret, cookie_val + "tamper"))

            cfg = TieredAuthConfig(
                trust_localhost=True,
                trust_tailscale_serve_headers=True,
                require_remote_password=True,
                admin_password_hash=hash_hex,
                admin_password_salt=salt_hex,
                api_token="tok_v060_secret",
            )
            ev_local = TieredAuthEngine.evaluate_request(headers={}, query_params={}, cookies={}, remote_ip="127.0.0.1", cfg=cfg, hmac_secret=secret)
            self.assertTrue(ev_local.is_authorized)
            self.assertEqual(ev_local.identity_mode, "Localhost")

            ev_proxied = TieredAuthEngine.evaluate_request(
                headers={"X-Forwarded-For": "203.0.113.5"}, query_params={}, cookies={}, remote_ip="127.0.0.1", cfg=cfg, hmac_secret=secret
            )
            self.assertFalse(ev_proxied.is_authorized)
            self.assertEqual(ev_proxied.identity_mode, "Unauthorized")

            ev_ts_serve = TieredAuthEngine.evaluate_request(
                headers={"Tailscale-User-Login": "stream@example.net"}, query_params={}, cookies={}, remote_ip="::1", cfg=cfg, hmac_secret=secret
            )
            self.assertTrue(ev_ts_serve.is_authorized)
            self.assertEqual(ev_ts_serve.identity_mode, "TailscaleServe")
            self.assertTrue(TieredAuthEngine.is_tailscale_cgnat_ipv4("100.100.10.5"))
            self.assertTrue(TieredAuthEngine.is_tailscale_ula_ipv6("fd7a:115c:a1e0::1"))

    def test_companion_http_server_401_suite_manifest_and_sse_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "suite.manifest.json").write_text(json.dumps({"schemaVersion": 2, "suiteId": "greenroom"}), encoding="utf-8")
            sink = RollingLogSink(root / "logs", app_version=foundation_core.SDK_VERSION)
            first_line = sink.write_line("INFO", "Companion daemon booting")
            broker = BoundedSseLogBroker(recent_lines_provider=sink.recent_lines, max_clients=3, max_queue_size=8)
            secret = TieredAuthEngine.load_or_create_signing_key(root)
            cfg = TieredAuthConfig(trust_localhost=True, require_remote_password=True, api_token="sse_token_123")

            with FoundationCompanionHttpServer(
                app_id="greenroom",
                app_version=foundation_core.SDK_VERSION,
                auth_config=cfg,
                hmac_secret=secret,
                suite_manifest_factory=lambda: {"schemaVersion": 2, "suiteId": "fallback"},
                log_broker=broker,
                base_directory=root,
                sse_heartbeat_seconds=0.1,
            ) as srv:
                self.assertGreater(srv.port, 0)
                with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/api/v1/suite/manifest", timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode("utf-8"))["suiteId"], "greenroom")

                unauth_req = urllib.request.Request(
                    f"http://127.0.0.1:{srv.port}/api/v1/logs/stream",
                    headers={"X-Forwarded-For": "198.51.100.10"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(unauth_req, timeout=3.0)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3.0)
                conn.request("GET", "/api/v1/logs/stream", headers={"Authorization": "Bearer sse_token_123"})
                sse_resp = conn.getresponse()
                self.assertEqual(sse_resp.status, 200)
                replay_raw = sse_resp.fp.readline().decode("utf-8")
                _ = sse_resp.fp.readline()
                self.assertIn("Companion daemon booting", replay_raw)
                self.assertIn(first_line, replay_raw)
                self.assertEqual(broker.active_clients, 1)

                broker.publish("LIVE_SSE_LINE_42")
                live_raw = sse_resp.fp.readline().decode("utf-8")
                _ = sse_resp.fp.readline()
                self.assertIn("LIVE_SSE_LINE_42", live_raw)

                for idx in range(20):
                    broker.publish(f"BURST_{idx}")
                self.assertGreater(broker.dropped_events_count, 0)

                sse_resp.close()
                conn.close()
                deadline = time.monotonic() + 2.0
                while broker.active_clients > 0 and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(broker.active_clients, 0)

    def test_tray_daemon_host_zombie_cleanup_tooltip_clamp_and_teardown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp).resolve() / "tray.lock"
            lock_path.write_text(
                json.dumps(
                    {
                        "$schema": "https://schemas.local/lockfile.v1.json",
                        "schemaVersion": 1,
                        "appId": "dead-daemon",
                        "pid": 999991,
                        "processStartTimeUtc": "2020-01-01T00:00:00.000Z",
                        "hostName": socket.gethostname(),
                        "operation": "tray-daemon",
                        "targetPath": tmp,
                        "acquiredAtUtc": "2020-01-01T00:00:00.000Z",
                        "heartbeatAtUtc": "2020-01-01T00:00:00.000Z",
                        "expiresAtUtc": "2020-01-02T00:00:00.000Z",
                    }
                ),
                encoding="utf-8",
            )
            clicked: list[str] = []
            backend = HeadlessTrayBackend()
            opts = TrayDaemonOptions(
                app_id="foundation-py-daemon",
                display_name="X" * 80,
                lock_file_path=lock_path,
                heartbeat_interval_seconds=0.5,
            )
            host = TrayDaemonHost(opts, backend=backend, menu_items=[TrayMenuItem("ping", "Ping", on_click=lambda: clicked.append("pong"))])
            self.assertTrue(host.start())
            self.assertTrue(host.is_running)
            self.assertTrue(backend.visible)
            self.assertEqual(len(backend.tooltip), 63)
            self.assertTrue(backend.invoke_menu_item("ping"))
            self.assertEqual(clicked, ["pong"])
            self.assertTrue(host.refresh_heartbeat())

            dup_backend = HeadlessTrayBackend()
            dup_host = TrayDaemonHost(opts, backend=dup_backend)
            self.assertFalse(dup_host.start())
            self.assertFalse(dup_backend.visible)

            host.stop()
            self.assertFalse(host.is_running)
            self.assertFalse(backend.visible)
            self.assertTrue(backend.disposed)
            self.assertFalse(lock_path.exists())
            dup_host.stop()


if __name__ == "__main__":
    unittest.main()
