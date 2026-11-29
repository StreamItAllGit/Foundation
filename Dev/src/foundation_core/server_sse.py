# @module: foundation_core.server_sse
# @purpose: Pure-stdlib bounded SSE log-tailing broker and companion HTTP server with TieredAuthEngine 401 enforcement and suite.manifest.json routes.
# @depends-on: collections, contextlib, http.cookies, http.server, json, threading, typing, urllib.parse, .server
# @exports: BoundedSseLogBroker, FoundationCompanionHttpServer

from __future__ import annotations

from collections import deque
from contextlib import suppress
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .server import TieredAuthConfig, TieredAuthEngine, load_or_build_suite_manifest

_SSE_KEEPALIVE = b": keepalive\n\n"


class BoundedSseLogBroker:
    """Thread-safe bounded fan-out log broker supporting backpressure drop-oldest and clean client teardown."""

    def __init__(
        self,
        recent_lines_provider: Callable[[int], list[str]] | None = None,
        *,
        max_clients: int = 16,
        max_queue_size: int = 256,
        replay_limit: int = 50,
    ) -> None:
        self._recent_lines_provider = recent_lines_provider
        self.max_clients = max(1, int(max_clients))
        self.max_queue_size = max(8, int(max_queue_size))
        self.replay_limit = max(0, int(replay_limit))
        self._lock = threading.Lock()
        self._next_id = 1
        self._clients: dict[int, tuple[deque[str], threading.Condition]] = {}
        self._dropped_count = 0
        self._closed = False

    @property
    def active_clients(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def dropped_events_count(self) -> int:
        with self._lock:
            return self._dropped_count

    def subscribe(self) -> tuple[int, deque[str], threading.Condition, list[str]] | None:
        with self._lock:
            if self._closed or len(self._clients) >= self.max_clients:
                return None
            cid = self._next_id
            self._next_id += 1
            q: deque[str] = deque()
            cond = threading.Condition(self._lock)
            self._clients[cid] = (q, cond)
            replay = list(self._recent_lines_provider(self.replay_limit)) if (self._recent_lines_provider and self.replay_limit > 0) else []
            return (cid, q, cond, replay)

    def unsubscribe(self, client_id: int) -> None:
        with self._lock:
            entry = self._clients.pop(client_id, None)
            if entry is not None:
                entry[1].notify_all()

    def publish(self, line: str) -> int:
        text = (line or "").rstrip("\r\n")
        if not text:
            return 0
        with self._lock:
            if self._closed or not self._clients:
                return 0
            max_q = self.max_queue_size
            dropped = 0
            for q, cond in self._clients.values():
                if len(q) >= max_q:
                    q.popleft()
                    dropped += 1
                q.append(text)
                cond.notify()
            if dropped:
                self._dropped_count += dropped
            return len(self._clients)

    def wait_next(
        self,
        client_id: int,
        queue_buf: deque[str],
        cond: threading.Condition,
        timeout_s: float,
    ) -> tuple[str | None, bool]:
        with self._lock:
            if queue_buf:
                return (queue_buf.popleft(), False)
            if self._closed or client_id not in self._clients:
                return (None, True)
            cond.wait(timeout=max(0.02, timeout_s))
            if queue_buf:
                return (queue_buf.popleft(), False)
            return (None, self._closed or client_id not in self._clients)

    def wait_next_batch(
        self,
        client_id: int,
        queue_buf: deque[str],
        cond: threading.Condition,
        timeout_s: float,
        max_batch: int = 64,
    ) -> tuple[list[str], bool]:
        with self._lock:
            if not queue_buf:
                if self._closed or client_id not in self._clients:
                    return ([], True)
                cond.wait(timeout=max(0.02, timeout_s))
                if not queue_buf:
                    return ([], self._closed or client_id not in self._clients)
            popleft = queue_buf.popleft
            return ([popleft() for _ in range(min(len(queue_buf), max_batch))], False)

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            for _, cond in self._clients.values():
                cond.notify_all()
            self._clients.clear()


class _CompanionHttpServerImpl(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], owner: FoundationCompanionHttpServer) -> None:
        self.owner = owner
        super().__init__(server_address, handler_cls)


class FoundationCompanionHttpServer:
    """Pure-stdlib localhost HTTP + bounded SSE log-tailing server with TieredAuthEngine enforcement."""

    def __init__(
        self,
        *,
        app_id: str,
        app_version: str,
        auth_config: TieredAuthConfig,
        hmac_secret: bytes,
        suite_manifest_factory: Callable[[], dict[str, Any]],
        log_broker: BoundedSseLogBroker | None = None,
        base_directory: Path | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        sse_heartbeat_seconds: float = 10.0,
    ) -> None:
        self.app_id = app_id
        self.app_version = app_version
        self.auth_config = auth_config
        self.hmac_secret = hmac_secret
        self.suite_manifest_factory = suite_manifest_factory
        self.log_broker = log_broker if log_broker is not None else BoundedSseLogBroker()
        self.base_directory = base_directory
        self.host = host
        self.requested_port = int(port)
        self.sse_heartbeat_seconds = max(0.05, float(sse_heartbeat_seconds))
        self._server: _CompanionHttpServerImpl | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1]) if self._server is not None else 0

    def start(self) -> int:
        if self._server is not None:
            return self.port
        handler_cls = _make_handler(self)
        srv = _CompanionHttpServerImpl((self.host, self.requested_port), handler_cls, self)
        self._server = srv
        self._thread = threading.Thread(target=srv.serve_forever, name=f"FoundationHttp-{self.app_id}", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        self.log_broker.close_all()
        srv, th = self._server, self._thread
        self._server = None
        self._thread = None
        if srv is not None:
            with suppress(OSError):
                srv.shutdown()
            with suppress(OSError):
                srv.server_close()
        if th is not None and th is not threading.current_thread():
            th.join(timeout=3.0)

    def __enter__(self) -> FoundationCompanionHttpServer:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.stop()


def _parse_cookies(raw_cookie: str | None) -> dict[str, str]:
    if not raw_cookie:
        return {}
    jar: SimpleCookie[str] = SimpleCookie()
    with suppress(Exception):
        jar.load(raw_cookie)
    return {k: v.value for k, v in jar.items()}


def _make_handler(owner: FoundationCompanionHttpServer) -> type[BaseHTTPRequestHandler]:
    class CompanionHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = (json.dumps(payload) + "\n").encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorize(self) -> tuple[bool, dict[str, Any]]:
            parsed = urlparse(self.path)
            qs = {k: vals[-1] for k, vals in parse_qs(parsed.query).items() if vals} if parsed.query else None
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            cookies = _parse_cookies(hdrs.get("cookie"))
            remote_ip = self.client_address[0] if self.client_address else None
            ev = TieredAuthEngine.evaluate_request(
                headers=hdrs,
                query_params=qs,
                cookies=cookies,
                remote_ip=remote_ip,
                cfg=owner.auth_config,
                hmac_secret=owner.hmac_secret,
            )
            payload = {
                "isAuthorized": ev.is_authorized,
                "identityMode": ev.identity_mode,
                "userDisplay": ev.user_display,
                "isLoopback": ev.is_loopback,
                "isTailscale": ev.is_tailscale,
                "requiresInitialPasswordSetup": ev.requires_initial_password_setup,
            }
            return (ev.is_authorized, payload)

        def _write_sse(self, chunk: bytes) -> bool:
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return False

        def do_GET(self) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path == "/api/v1/health":
                self._send_json(200, {"isPassed": True, "status": "ok", "appId": owner.app_id, "version": owner.app_version, "activeSseClients": owner.log_broker.active_clients})
                return
            if path in ("/api/v1/suite/manifest", "/api/suite/manifest", "/suite.manifest.json"):
                manifest = load_or_build_suite_manifest(owner.suite_manifest_factory, owner.base_directory)
                self._send_json(200, manifest)
                return
            ok, auth_info = self._authorize()
            if not ok:
                self._send_json(401, {"isPassed": False, "status": "unauthorized", "errorMessage": "Authentication required.", **auth_info})
                return
            if path == "/api/v1/auth/status":
                self._send_json(200, auth_info)
                return
            if path == "/api/v1/logs/stream":
                sub = owner.log_broker.subscribe()
                if sub is None:
                    self._send_json(503, {"isPassed": False, "status": "busy", "errorMessage": "Maximum SSE client limit reached."})
                    return
                cid, q, cond, replay = sub
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if replay:
                        replay_chunk = "".join(f"data: {line}\n\n" for line in replay).encode("utf-8")
                        if not self._write_sse(replay_chunk):
                            return
                    while True:
                        msgs, closed = owner.log_broker.wait_next_batch(cid, q, cond, owner.sse_heartbeat_seconds)
                        if closed:
                            break
                        chunk = (
                            (f"data: {msgs[0]}\n\n" if len(msgs) == 1 else "".join(f"data: {m}\n\n" for m in msgs)).encode("utf-8")
                            if msgs
                            else _SSE_KEEPALIVE
                        )
                        if not self._write_sse(chunk):
                            break
                finally:
                    owner.log_broker.unsubscribe(cid)
                return
            self._send_json(404, {"isPassed": False, "status": "not_found", "errorMessage": f"Unknown route: {path}"})

    return CompanionHandler
