"""Desktop status indicator for VoCoType recording and transcription.

The indicator uses the freedesktop notification service so it stays outside the
client input widget and remains visible when the text field loses focus.  It is
intentionally independent from IBus preedit text: recording state must never be
committed as user input.
"""

from __future__ import annotations

import logging
import json
import queue
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

from app.desktop_identity import APPLICATION_ID
from app.overlay_ipc import SOCKET_MAX_BYTES, resolve_overlay_socket


logger = logging.getLogger(__name__)


class RecordingStatusIndicator:
    """Show and replace a single transient desktop notification."""

    OVERLAY_RETRY_INTERVAL_SEC = 2.0

    BUS_NAME = "org.freedesktop.Notifications"
    OBJECT_PATH = "/org/freedesktop/Notifications"
    INTERFACE = "org.freedesktop.Notifications"

    def __init__(
        self,
        enabled: bool = True,
        style: str = "auto",
        overlay_command: Optional[list[str]] = None,
        overlay_socket: Optional[str] = None,
    ) -> None:
        self.enabled = bool(enabled)
        normalized_style = str(style or "auto").strip().lower()
        self.style = (
            normalized_style
            if normalized_style in {"auto", "overlay", "notification"}
            else "auto"
        )
        self._overlay_command = list(overlay_command or [])
        # An explicit command is retained only for isolated compatibility
        # tests. Production Overlay v2 uses the resident Unix datagram
        # service and never starts a child from the IBus process.
        self._overlay_socket = resolve_overlay_socket(overlay_socket)
        self._overlay_datagram: Optional[socket.socket] = None
        self._overlay_proc: Optional[subprocess.Popen[str]] = None
        self._overlay_unavailable = False
        self._overlay_retry_at = 0.0
        self._overlay_sequence = 0
        self._overlay_queue: queue.Queue[dict] = queue.Queue(maxsize=8)
        self._overlay_worker: Optional[threading.Thread] = None
        self._overlay_worker_lock = threading.Lock()
        self._proxy: Optional[Gio.DBusProxy] = None
        self._notification_id = 0
        self._unavailable_logged = False

    def show(
        self,
        summary: str,
        body: str = "",
        *,
        icon: str = "audio-input-microphone-symbolic",
        session_id: Optional[int] = None,
        sequence: Optional[int] = None,
    ) -> bool:
        """Show a persistent external status box, replacing the previous one."""
        if not self.enabled:
            return False

        if self.style in {"auto", "overlay"} and self._show_overlay(
            summary,
            body,
            icon=icon,
            session_id=session_id,
            sequence=sequence,
        ):
            return True

        return self._show_notification(summary, body, icon=icon)

    def _show_notification(
        self,
        summary: str,
        body: str = "",
        *,
        icon: str = "audio-input-microphone-symbolic",
    ) -> bool:
        """Show one system notification on the caller's GLib thread."""

        proxy = self._ensure_proxy()
        if proxy is None:
            return False

        hints = {
            "category": GLib.Variant("s", "device"),
            "desktop-entry": GLib.Variant("s", APPLICATION_ID),
            "resident": GLib.Variant("b", True),
            "transient": GLib.Variant("b", True),
            "urgency": GLib.Variant("y", 1),
        }
        parameters = GLib.Variant(
            "(susssasa{sv}i)",
            (
                "VoCoType",
                int(self._notification_id),
                icon,
                summary,
                body,
                [],
                hints,
                0,
            ),
        )

        try:
            result = proxy.call_sync(
                "Notify",
                parameters,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            self._notification_id = int(result.unpack()[0])
            return True
        except Exception as exc:
            self._log_unavailable(exc)
            self._proxy = None
            return False

    def close(
        self,
        *,
        session_id: Optional[int] = None,
        sequence: Optional[int] = None,
    ) -> None:
        """Close the active status notification, if one exists."""
        close_payload = {"command": "close"}
        if session_id is not None:
            close_payload["session_id"] = int(session_id)
        if sequence is not None:
            close_payload["sequence"] = int(sequence)
        self._send_overlay(close_payload)
        notification_id = self._notification_id
        self._notification_id = 0
        if not notification_id:
            return

        proxy = self._ensure_proxy()
        if proxy is None:
            return

        try:
            proxy.call_sync(
                "CloseNotification",
                GLib.Variant("(u)", (int(notification_id),)),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except Exception as exc:
            logger.debug("关闭录音状态通知失败: %s", exc)

    def shutdown(self) -> None:
        """Close optional overlay transports and stop compatibility workers."""
        worker = self._overlay_worker
        if worker is not None and worker.is_alive():
            self._enqueue_overlay({"command": "exit"})
            worker.join(timeout=0.8)

        proc = self._overlay_proc
        self._overlay_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        datagram = self._overlay_datagram
        self._overlay_datagram = None
        if datagram is not None:
            try:
                datagram.close()
            except OSError:
                pass

    @staticmethod
    def _phase_for_summary(summary: str) -> str:
        text = str(summary or "")
        if any(word in text for word in ("失败", "错误", "未完成", "没有检测", "太短")):
            return "error"
        if any(word in text for word in ("完成", "成功")):
            return "success"
        if any(word in text for word in ("识别", "润色", "处理", "翻译", "编辑", "发送")):
            return "processing"
        return "recording"

    @staticmethod
    def _mode_for_summary(summary: str, body: str = "") -> str:
        text = f"{summary or ''} {body or ''}"
        if "Ask AI" in text or "AI 回答" in text or "向 AI" in text:
            return "ask"
        if "翻译" in text:
            return "translate"
        if "自动发送" in text or "自动回车" in text or "已输入并发送" in text:
            return "submit"
        if "长句" in text or "润色" in text:
            return "long"
        return "normal"

    def _show_overlay(
        self,
        summary: str,
        body: str,
        *,
        icon: str = "audio-input-microphone-symbolic",
        session_id: Optional[int] = None,
        sequence: Optional[int] = None,
    ) -> bool:
        self._overlay_sequence += 1
        if sequence is None:
            sequence = self._overlay_sequence
        else:
            sequence = int(sequence)
        return self._send_overlay(
            {
                "command": "show",
                "summary": str(summary or "VoCoType"),
                "body": str(body or ""),
                "phase": self._phase_for_summary(summary),
                "mode": self._mode_for_summary(summary, body),
                "icon": str(icon or "audio-input-microphone-symbolic"),
                "session_id": int(session_id) if session_id is not None else None,
                "sequence": sequence,
            }
        )

    def _send_overlay(self, payload: dict) -> bool:
        """Queue an overlay update without blocking the IBus input thread."""
        if self.style == "notification":
            return False
        if self._overlay_unavailable:
            if time.monotonic() < self._overlay_retry_at:
                return False
            # A resident service may have been restarted since the last
            # failure. Retrying is still one non-blocking datagram send, so
            # recovery does not add latency to the hot path.
            self._overlay_unavailable = False
        if not self._overlay_command:
            return self._send_overlay_datagram(payload)
        if (
            payload.get("command") in {"close", "exit"}
            and self._overlay_proc is None
            and (
                self._overlay_worker is None
                or not self._overlay_worker.is_alive()
            )
        ):
            return False

        self._ensure_overlay_worker()
        return self._enqueue_overlay(dict(payload))

    def _send_overlay_datagram(self, payload: dict) -> bool:
        """Send one latest-state datagram to the resident service."""

        try:
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > SOCKET_MAX_BYTES:
                raise ValueError("overlay status payload is too large")
            datagram = self._overlay_datagram
            if datagram is None:
                datagram = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                datagram.setblocking(False)
                self._overlay_datagram = datagram
            datagram.sendto(encoded, str(self._overlay_socket))
            return True
        except (BlockingIOError, FileNotFoundError, ConnectionRefusedError, OSError, ValueError) as exc:
            logger.info("Overlay v2 不可用，回退系统通知: %s", exc)
            self._overlay_unavailable = True
            self._overlay_retry_at = time.monotonic() + self.OVERLAY_RETRY_INTERVAL_SEC
            datagram = self._overlay_datagram
            self._overlay_datagram = None
            if datagram is not None:
                try:
                    datagram.close()
                except OSError:
                    pass
            return False

    def _ensure_overlay_worker(self) -> None:
        worker = self._overlay_worker
        if worker is not None and worker.is_alive():
            return

        with self._overlay_worker_lock:
            worker = self._overlay_worker
            if worker is not None and worker.is_alive():
                return
            worker = threading.Thread(
                target=self._overlay_worker_main,
                name="vocotype-status-overlay",
                daemon=True,
            )
            self._overlay_worker = worker
            worker.start()

    def _enqueue_overlay(self, payload: dict) -> bool:
        try:
            self._overlay_queue.put_nowait(payload)
            return True
        except queue.Full:
            # UI states are replaceable. Drop stale states and keep only the
            # newest one rather than ever waiting in the keyboard callback.
            try:
                while True:
                    self._overlay_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._overlay_queue.put_nowait(payload)
                return True
            except queue.Full:
                return False

    def _overlay_worker_main(self) -> None:
        try:
            while True:
                payload = self._overlay_queue.get()
                command = str(payload.get("command", "show"))

                proc = self._ensure_overlay()

                # GTK startup can be slow. Coalesce everything that arrived
                # while it was starting so an obsolete recording card never
                # delays a newer close/processing state.
                try:
                    while True:
                        payload = self._overlay_queue.get_nowait()
                        command = str(payload.get("command", "show"))
                except queue.Empty:
                    pass

                if proc is None or proc.stdin is None:
                    if command == "show":
                        GLib.idle_add(self._fallback_overlay_notification, payload)
                    if command == "exit":
                        return
                    continue

                if not self._write_overlay_payload(proc, payload):
                    if command == "show":
                        GLib.idle_add(self._fallback_overlay_notification, payload)
                    if command == "exit":
                        return
                    continue

                if command == "exit":
                    try:
                        proc.stdin.close()
                        proc.wait(timeout=0.5)
                    except Exception:
                        self._discard_overlay(proc)
                    self._overlay_proc = None
                    return
        finally:
            with self._overlay_worker_lock:
                if self._overlay_worker is threading.current_thread():
                    self._overlay_worker = None

    def _write_overlay_payload(
        self,
        proc: subprocess.Popen[str],
        payload: dict,
    ) -> bool:
        try:
            if proc.stdin is None:
                return False
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError) as exc:
            logger.info("录音悬浮层不可用，回退桌面通知: %s", exc)
            self._discard_overlay(proc)
            self._overlay_unavailable = True
            self._overlay_retry_at = time.monotonic() + self.OVERLAY_RETRY_INTERVAL_SEC
            return False

    def _fallback_overlay_notification(self, payload: dict) -> bool:
        self._show_notification(
            str(payload.get("summary", "VoCoType")),
            str(payload.get("body", "")),
            icon=str(payload.get("icon", "audio-input-microphone-symbolic")),
        )
        return False

    def _ensure_overlay(self) -> Optional[subprocess.Popen[str]]:
        proc = self._overlay_proc
        if proc is not None and proc.poll() is None:
            return proc
        if self._overlay_unavailable:
            return None

        command = self._overlay_command or [
            sys.executable,
            str(Path(__file__).with_name("status_overlay.py")),
        ]
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                close_fds=True,
            )
            if proc.stdout is None:
                raise RuntimeError("overlay stdout unavailable")
            ready, _, _ = select.select([proc.stdout], [], [], 0.4)
            marker = proc.stdout.readline().strip() if ready else ""
            if marker != "READY":
                raise RuntimeError(marker or "overlay startup timeout")
            self._overlay_proc = proc
            return proc
        except Exception as exc:
            logger.info("无法启动录音悬浮层，回退桌面通知: %s", exc)
            if 'proc' in locals():
                self._discard_overlay(proc)
            self._overlay_unavailable = True
            self._overlay_retry_at = time.monotonic() + self.OVERLAY_RETRY_INTERVAL_SEC
            return None

    def _discard_overlay(self, proc: subprocess.Popen[str]) -> None:
        if self._overlay_proc is proc:
            self._overlay_proc = None
        try:
            proc.terminate()
        except Exception:
            pass

    def _ensure_proxy(self) -> Optional[Gio.DBusProxy]:
        if self._proxy is not None:
            return self._proxy
        try:
            self._proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION,
                Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
                None,
                self.BUS_NAME,
                self.OBJECT_PATH,
                self.INTERFACE,
                None,
            )
        except Exception as exc:
            self._log_unavailable(exc)
            self._proxy = None
        return self._proxy

    def _log_unavailable(self, exc: Exception) -> None:
        if self._unavailable_logged:
            logger.debug("桌面录音状态通知暂不可用: %s", exc)
            return
        self._unavailable_logged = True
        logger.warning("桌面录音状态通知不可用，将回退到 IBus 辅助提示: %s", exc)
