#!/usr/bin/env python3
"""Resident Overlay v2 service for VoCoType.

This process owns the GTK window and its compositor interaction.  The IBus
engine talks to it with non-blocking Unix datagrams and never starts, waits
for, or writes to a GTK process in its input thread.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
from pathlib import Path
from typing import Optional

import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from app.overlay_ipc import (
    SOCKET_MAX_BYTES,
    ensure_private_socket_dir,
    remove_owned_socket,
    resolve_overlay_socket,
)
from ibus.status_overlay import StatusOverlay


logger = logging.getLogger("vocotype.overlay_v2")


class OverlayService:
    """Own a socket and coalesce state updates before painting one frame."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = socket_path
        self.socket: Optional[socket.socket] = None
        self.overlay: Optional[StatusOverlay] = None
        self._stopping = False
        self._active_session_id: Optional[int] = None
        self._last_sequence = -1
        self._pending_payload: Optional[dict] = None
        self._paint_source_id = 0
        self._watchdog_source_id = 0

    def start(self) -> None:
        ensure_private_socket_dir(self.socket_path)
        remove_owned_socket(self.socket_path)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        self.socket = sock

        self.overlay = StatusOverlay()
        GLib.io_add_watch(
            sock,
            GLib.IOCondition.IN | GLib.IOCondition.ERR | GLib.IOCondition.HUP,
            self._on_socket_ready,
        )
        print("READY", flush=True)

    def _on_socket_ready(self, _source, condition) -> bool:
        if condition & (GLib.IOCondition.ERR | GLib.IOCondition.HUP):
            self.stop()
            return False

        latest: Optional[dict] = None
        while True:
            try:
                raw = self.socket.recv(SOCKET_MAX_BYTES) if self.socket else b""
            except BlockingIOError:
                break
            except OSError:
                self.stop()
                return False
            if not raw:
                break
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                latest = payload

        if latest is None or self.overlay is None:
            return not self._stopping
        if str(latest.get("command", "show")) == "exit":
            self.stop()
            return False

        if not self._accept_payload(latest):
            return not self._stopping

        # Keep collecting only the latest accepted state.  A short idle
        # callback gives GLib one frame boundary to merge bursts that arrive
        # in separate readiness notifications as well.
        self._pending_payload = latest
        if not self._paint_source_id:
            self._paint_source_id = GLib.timeout_add(16, self._paint_pending)
        return not self._stopping

    @staticmethod
    def _systemd_notify(message: str) -> bool:
        """Best-effort sd_notify without adding a runtime dependency."""
        notify_socket = os.environ.get("NOTIFY_SOCKET", "").strip()
        if not notify_socket:
            return False
        address = notify_socket
        if address.startswith("@"):
            address = "\0" + address[1:]
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            sock.sendto(message.encode("ascii"), address)
            return True
        except OSError:
            return False
        finally:
            sock.close()

    def _notify_watchdog(self) -> bool:
        if self._stopping:
            return False
        self._systemd_notify("WATCHDOG=1")
        return True

    def _accept_payload(self, payload: dict) -> bool:
        """Reject stale session/sequence updates before they reach GTK."""
        raw_session = payload.get("session_id")
        raw_sequence = payload.get("sequence")
        if raw_session is None and raw_sequence is None:
            return True
        try:
            session_id = int(raw_session) if raw_session is not None else 0
            sequence = int(raw_sequence) if raw_sequence is not None else 0
        except (TypeError, ValueError):
            return False

        if self._active_session_id is not None:
            if session_id < self._active_session_id:
                return False
            if session_id == self._active_session_id and sequence <= self._last_sequence:
                return False
        if self._active_session_id != session_id:
            self._active_session_id = session_id
            self._last_sequence = -1
        self._last_sequence = sequence
        return True

    def _paint_pending(self) -> bool:
        self._paint_source_id = 0
        payload = self._pending_payload
        self._pending_payload = None
        if self._stopping or payload is None or self.overlay is None:
            return False
        self.overlay.handle(payload)
        return False

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._pending_payload = None
        self._paint_source_id = 0
        self._systemd_notify("STOPPING=1")
        try:
            Gtk.main_quit()
        except Exception:
            pass

    def close(self) -> None:
        sock = self.socket
        self.socket = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._watchdog_source_id:
            try:
                GLib.source_remove(self._watchdog_source_id)
            except Exception:
                pass
            self._watchdog_source_id = 0
        try:
            remove_owned_socket(self.socket_path)
        except (FileNotFoundError, PermissionError):
            logger.debug("overlay socket cleanup skipped: %s", self.socket_path)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default="", help="Overlay v2 Unix socket path")
    args = parser.parse_args(argv)
    socket_path = resolve_overlay_socket(args.socket or None)

    ok, _ = Gtk.init_check()
    if not ok:
        logger.error("GTK 初始化失败，Overlay v2 将由客户端回退到系统通知")
        return 2

    service = OverlayService(socket_path)
    try:
        service.start()
        service._systemd_notify("READY=1")
        watchdog_usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
        if watchdog_usec > 0:
            interval_ms = max(1000, min(5000, watchdog_usec // 3000))
            service._watchdog_source_id = GLib.timeout_add(
                interval_ms,
                service._notify_watchdog,
            )
        Gtk.main()
        return 0
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
