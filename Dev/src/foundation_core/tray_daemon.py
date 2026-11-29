# @module: foundation_core.tray_daemon
# @purpose: Shared Python TrayDaemonHost with PidSentinelLock zombie cleanup, 63-char tooltip clamp, heartbeat thread, and guaranteed teardown.
# @depends-on: atexit, contextlib, ctypes, dataclasses, os, pathlib, signal, threading, typing, .locks
# @exports: TrayMenuItem, TrayDaemonOptions, HeadlessTrayBackend, Win32TrayBackend, TrayDaemonHost, clamp_notify_tooltip

from __future__ import annotations

import atexit
from contextlib import suppress
import ctypes
from dataclasses import dataclass, field
import os
from pathlib import Path
import signal
import threading
from typing import Any, Callable, Protocol, Sequence

from .locks import PidSentinelLock


def clamp_notify_tooltip(raw_tooltip: str | None) -> str:
    """Clamps a Windows NotifyIcon tooltip cleanly to the Win32 63-character ceiling."""
    text = raw_tooltip or ""
    return text[:63] if len(text) > 63 else text


if os.name == "nt":
    class _NotifyIconDataW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint32),
            ("hWnd", ctypes.c_void_p),
            ("uID", ctypes.c_uint32),
            ("uFlags", ctypes.c_uint32),
            ("uCallbackMessage", ctypes.c_uint32),
            ("hIcon", ctypes.c_void_p),
            ("szTip", ctypes.c_wchar * 128),
        ]

    _NOTIFY_ICON_STRUCT_SIZE = ctypes.sizeof(_NotifyIconDataW)
    _SHELL_NOTIFY_ICON_W = getattr(getattr(ctypes, "windll", None), "shell32", None)
    _SHELL_NOTIFY_ICON_W = getattr(_SHELL_NOTIFY_ICON_W, "Shell_NotifyIconW", None) if _SHELL_NOTIFY_ICON_W is not None else None
else:
    _NotifyIconDataW = None
    _NOTIFY_ICON_STRUCT_SIZE = 0
    _SHELL_NOTIFY_ICON_W = None


@dataclass(slots=True)
class TrayMenuItem:
    item_id: str
    label: str
    on_click: Callable[[], None] | None = None
    is_separator: bool = False
    is_enabled: bool = True


@dataclass(slots=True)
class TrayDaemonOptions:
    app_id: str
    display_name: str
    lock_file_path: str | Path
    app_version: str = "0.6.0"
    heartbeat_interval_seconds: float = 60.0
    lease_seconds: float = 900.0
    tooltip: str | None = None
    install_signal_handlers: bool = False


class TrayBackendAdapter(Protocol):
    visible: bool
    is_busy: bool
    tooltip: str

    def set_menu_items(self, items: Sequence[TrayMenuItem]) -> None: ...
    def show_balloon(self, title: str, text: str, timeout_ms: int = 3000) -> None: ...
    def dispose(self) -> None: ...


@dataclass
class HeadlessTrayBackend:
    """Deterministic in-memory tray adapter for daemon tests and non-interactive hosts."""

    visible: bool = False
    is_busy: bool = False
    tooltip: str = ""
    disposed: bool = False
    menu_items: list[TrayMenuItem] = field(default_factory=list)
    last_balloon: tuple[str, str, int] | None = None

    def set_menu_items(self, items: Sequence[TrayMenuItem]) -> None:
        self.menu_items = list(items)

    def show_balloon(self, title: str, text: str, timeout_ms: int = 3000) -> None:
        self.last_balloon = (str(title), str(text), int(timeout_ms))

    def invoke_menu_item(self, item_id: str) -> bool:
        for item in self.menu_items:
            if item.item_id == item_id and item.is_enabled and not item.is_separator:
                if item.on_click is not None:
                    item.on_click()
                return True
        return False

    def dispose(self) -> None:
        self.visible = False
        self.disposed = True


class Win32TrayBackend:
    """Minimal pure-ctypes Shell_NotifyIconW tray backend with guaranteed NIM_DELETE cleanup."""

    _NIM_ADD, _NIM_MODIFY, _NIM_DELETE, _NIF_TIP = 0x00000000, 0x00000001, 0x00000002, 0x00000004

    def __init__(self, uid: int | None = None) -> None:
        self._uid = int(uid if uid is not None else (os.getpid() & 0xFFFF))
        self._visible = False
        self._tooltip = ""
        self.is_busy = False
        self.menu_items: list[TrayMenuItem] = []

    @property
    def visible(self) -> bool:
        return self._visible

    @visible.setter
    def visible(self, value: bool) -> None:
        want = bool(value)
        if want and not self._visible:
            self._notify(self._NIM_ADD)
        elif not want and self._visible:
            self._notify(self._NIM_DELETE)
        self._visible = want

    @property
    def tooltip(self) -> str:
        return self._tooltip

    @tooltip.setter
    def tooltip(self, value: str) -> None:
        clamped = clamp_notify_tooltip(value)
        if clamped != self._tooltip:
            self._tooltip = clamped
            if self._visible:
                self._notify(self._NIM_MODIFY)

    def set_menu_items(self, items: Sequence[TrayMenuItem]) -> None:
        self.menu_items = list(items)

    def show_balloon(self, title: str, text: str, timeout_ms: int = 3000) -> None:
        _ = (title, text, timeout_ms)

    def _notify(self, msg: int) -> None:
        if _NotifyIconDataW is None or _SHELL_NOTIFY_ICON_W is None:
            return
        with suppress(OSError, AttributeError):
            nid = _NotifyIconDataW(cbSize=_NOTIFY_ICON_STRUCT_SIZE, hWnd=None, uID=self._uid, uFlags=self._NIF_TIP, uCallbackMessage=0, hIcon=None, szTip=self._tooltip)
            _SHELL_NOTIFY_ICON_W(msg, ctypes.byref(nid))

    def dispose(self) -> None:
        self.visible = False


class TrayDaemonHost:
    """Single-instance tray daemon coordinator backed by PidSentinelLock and clean teardown hooks."""

    def __init__(
        self,
        options: TrayDaemonOptions,
        backend: TrayBackendAdapter | None = None,
        menu_items: Sequence[TrayMenuItem] = (),
    ) -> None:
        if not options.app_id.strip():
            raise ValueError("options.app_id must be non-empty.")
        if not options.display_name.strip():
            raise ValueError("options.display_name must be non-empty.")
        self.options = options
        self.backend: TrayBackendAdapter = backend if backend is not None else HeadlessTrayBackend()
        self._menu_items: list[TrayMenuItem] = list(menu_items)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        lock_path = Path(options.lock_file_path).resolve()
        self._sentinel = PidSentinelLock(
            target_dir=lock_path.parent,
            app_id=options.app_id,
            operation="tray-daemon",
            lock_filename=lock_path.name,
            lease_seconds=options.lease_seconds,
            lock_type="tray-daemon",
            version=options.app_version,
        )
        self._running = False
        self._disposed = False
        self._atexit_registered = False

    @property
    def is_running(self) -> bool:
        return self._running and not self._disposed

    @property
    def lock_path(self) -> Path:
        return self._sentinel.lock_path

    def start(self) -> bool:
        with self._lock:
            if self._disposed:
                raise RuntimeError("TrayDaemonHost has already been stopped/disposed.")
            if self._running:
                return True
            if not self._sentinel.acquire():
                return False

            self.backend.tooltip = clamp_notify_tooltip(self.options.tooltip or self.options.display_name)
            self.backend.set_menu_items(self._menu_items)
            self.backend.is_busy = False
            self.backend.visible = True
            self._running = True
            self._stop_event.clear()

            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True
            if self.options.install_signal_handlers and threading.current_thread() is threading.main_thread():
                for sig_name in ("SIGINT", "SIGTERM"):
                    sig = getattr(signal, sig_name, None)
                    if sig is not None:
                        with suppress(ValueError, OSError):
                            signal.signal(sig, self._handle_signal)

            interval = max(0.05, float(self.options.heartbeat_interval_seconds))
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(interval,),
                name=f"TrayHeartbeat-{self.options.app_id}",
                daemon=True,
            )
            self._heartbeat_thread.start()
            return True

    def set_tooltip(self, tooltip: str | None) -> None:
        clamped = clamp_notify_tooltip(tooltip)
        with self._lock:
            if not self._disposed and self.backend.tooltip != clamped:
                self.backend.tooltip = clamped

    def set_busy(self, busy: bool) -> None:
        b = bool(busy)
        with self._lock:
            if not self._disposed and self.backend.is_busy != b:
                self.backend.is_busy = b

    def set_menu_items(self, items: Sequence[TrayMenuItem]) -> None:
        with self._lock:
            self._menu_items = list(items)
            if self._running and not self._disposed:
                self.backend.set_menu_items(self._menu_items)

    def refresh_heartbeat(self) -> bool:
        with self._lock:
            if self._running and not self._disposed:
                return self._sentinel.refresh_heartbeat(self.options.lease_seconds)
            return False

    def stop(self) -> None:
        with self._lock:
            if self._disposed and not self._running:
                return
            self._running = False
            self._disposed = True
            self._stop_event.set()
            hb = self._heartbeat_thread
            self._heartbeat_thread = None

        if hb is not None and hb is not threading.current_thread():
            hb.join(timeout=2.0)

        with self._lock:
            with suppress(Exception):
                self.backend.visible = False
            with suppress(Exception):
                self.backend.dispose()
            self._sentinel.release()
            if self._atexit_registered:
                with suppress(Exception):
                    atexit.unregister(self.stop)
                self._atexit_registered = False

    def _heartbeat_loop(self, interval: float) -> None:
        while not self._stop_event.wait(interval):
            with suppress(Exception):
                self.refresh_heartbeat()

    def _handle_signal(self, _signum: int, _frame: Any) -> None:
        self.stop()

    def __enter__(self) -> TrayDaemonHost:
        if not self.start():
            raise RuntimeError(f"Tray daemon '{self.options.app_id}' is already running.")
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.stop()
