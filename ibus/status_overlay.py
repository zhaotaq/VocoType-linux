#!/usr/bin/env python3
"""Small non-focus-stealing GTK overlay used by the IBus status indicator.

The parent process sends JSON lines on stdin. Keeping this UI in a child
process isolates compositor or GTK failures from the input method engine.
"""

from __future__ import annotations

import json
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango

try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell
except (ImportError, ValueError):
    GtkLayerShell = None


CSS = b"""
.vocotype-card {
  background: rgba(20, 22, 29, 0.97);
  border: 2px solid rgba(255, 255, 255, 0.16);
  border-radius: 18px;
  padding: 11px 16px;
  color: #f9faff;
  box-shadow: 0 12px 34px rgba(0, 0, 0, 0.42);
}
.vocotype-recording { border-color: #ff5f6d; }
.vocotype-processing { border-color: #6aa8ff; }
.vocotype-success { border-color: #62d895; }
.vocotype-error { border-color: #ffb454; }
.vocotype-normal { background: rgba(20, 22, 29, 0.97); }
.vocotype-long { background: rgba(28, 22, 43, 0.97); }
.vocotype-submit { background: rgba(18, 33, 39, 0.97); }
.vocotype-ask { background: rgba(33, 23, 43, 0.97); }
.vocotype-translate { background: rgba(18, 31, 43, 0.97); }
.vocotype-symbol { font-size: 21px; color: #ff7180; }
.vocotype-summary { font-size: 15px; font-weight: 700; }
.vocotype-body { font-size: 12px; color: #c9ccd8; }
.vocotype-badge {
  background: rgba(255, 255, 255, 0.10);
  border-radius: 9px;
  padding: 3px 7px;
  font-family: monospace;
  font-size: 11px;
  font-weight: 700;
  color: #f3f5ff;
}
.vocotype-timer { font-family: monospace; font-size: 12px; color: #ff9aa3; }
"""


MODE_PRESENTATION = {
    "normal": ("●", "Alt+1"),
    "long": ("✦", "Alt+2"),
    "submit": ("↵", "Alt+3"),
    "ask": ("✦", "Alt+4"),
    "translate": ("文", "Alt+5"),
}


class StatusOverlay:
    def __init__(self) -> None:
        self._started_at = 0.0
        self._phase = "recording"
        self._mode = "normal"

        self.window = Gtk.Window(type=Gtk.WindowType.POPUP)
        self.window.set_name("vocotype-status-overlay")
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_keep_above(True)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_skip_pager_hint(True)
        self.window.set_accept_focus(False)
        self.window.set_focus_on_map(False)
        # The overlay is a status surface, never an input surface.  Keep both
        # the GTK toplevel and its child out of keyboard focus traversal on
        # desktops that expose this optional API.
        self.window.set_modal(False)
        if hasattr(self.window, "set_can_focus"):
            self.window.set_can_focus(False)
        self.window.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        self.window.set_gravity(Gdk.Gravity.NORTH)
        self.window.stick()
        self._layer_shell_enabled = self._configure_layer_shell()

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        card.get_style_context().add_class("vocotype-card")
        card.set_halign(Gtk.Align.CENTER)
        if hasattr(card, "set_can_focus"):
            card.set_can_focus(False)
        self.card = card
        self.window.add(card)

        self.symbol = Gtk.Label(label="●")
        self.symbol.get_style_context().add_class("vocotype-symbol")
        card.pack_start(self.symbol, False, False, 0)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        card.pack_start(text_box, True, True, 0)
        self.summary = Gtk.Label(label="VoCoType")
        self.summary.set_xalign(0.0)
        self.summary.get_style_context().add_class("vocotype-summary")
        text_box.pack_start(self.summary, False, False, 0)
        self.body = Gtk.Label(label="")
        self.body.set_xalign(0.0)
        self.body.set_max_width_chars(52)
        self.body.set_ellipsize(Pango.EllipsizeMode.END)
        self.body.get_style_context().add_class("vocotype-body")
        text_box.pack_start(self.body, False, False, 0)

        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        card.pack_start(right_box, False, False, 0)
        self.badge = Gtk.Label(label="Alt+1")
        self.badge.get_style_context().add_class("vocotype-badge")
        right_box.pack_start(self.badge, False, False, 0)
        self.timer = Gtk.Label(label="00:00")
        self.timer.get_style_context().add_class("vocotype-timer")
        right_box.pack_start(self.timer, False, False, 0)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        GLib.timeout_add(250, self._tick)

    def _configure_layer_shell(self) -> bool:
        """Use compositor-managed top-center placement on Wayland when available."""
        if GtkLayerShell is None:
            return False
        display = Gdk.Display.get_default()
        display_name = str(display.get_name() if display is not None else "").lower()
        if "wayland" not in display_name:
            return False
        try:
            GtkLayerShell.init_for_window(self.window)
            GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.TOP)
            GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.TOP, True)
            GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.LEFT, True)
            GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.RIGHT, True)
            GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.TOP, 34)
            if hasattr(GtkLayerShell, "set_keyboard_interactivity"):
                GtkLayerShell.set_keyboard_interactivity(self.window, False)
            return True
        except Exception:
            return False

    def handle(self, payload: dict) -> bool:
        command = str(payload.get("command", "show"))
        if command == "close":
            self.window.hide()
            return False
        if command == "exit":
            Gtk.main_quit()
            return False

        self._phase = str(payload.get("phase", "recording"))
        self._mode = str(payload.get("mode", "normal"))
        if self._mode not in MODE_PRESENTATION:
            self._mode = "normal"
        self._started_at = time.monotonic()
        self.summary.set_text(str(payload.get("summary", "VoCoType")))
        self.body.set_text(str(payload.get("body", "")))
        self.timer.set_visible(self._phase == "recording")
        symbol, badge = MODE_PRESENTATION[self._mode]
        if self._phase == "success":
            symbol = "✓"
        elif self._phase == "error":
            symbol = "!"
        elif self._phase == "processing":
            symbol = "◆"
        self.symbol.set_text(symbol)
        self.badge.set_text(badge)

        context = self.card.get_style_context()
        for class_name in (
            "vocotype-recording",
            "vocotype-processing",
            "vocotype-success",
            "vocotype-error",
            "vocotype-normal",
            "vocotype-long",
            "vocotype-submit",
            "vocotype-ask",
            "vocotype-translate",
        ):
            context.remove_class(class_name)
        context.add_class(f"vocotype-{self._phase}")
        context.add_class(f"vocotype-{self._mode}")

        self.window.show_all()
        self.timer.set_visible(self._phase == "recording")
        # Some GTK backends only expose pass-through after the native window
        # has been realized.  Best-effort enable it so clicks reach the
        # application behind the card; the NOTIFICATION hint remains the
        # fallback on older GDK versions.
        native_window = self.window.get_window()
        if native_window is not None and hasattr(native_window, "set_pass_through"):
            try:
                native_window.set_pass_through(True)
            except Exception:
                pass
        self._move_to_top_center()
        return False

    def _move_to_top_center(self) -> None:
        if self._layer_shell_enabled:
            return
        screen = self.window.get_screen()
        if screen is None:
            return
        monitor = screen.get_primary_monitor()
        if monitor < 0:
            monitor = 0
        geometry = screen.get_monitor_geometry(monitor)
        width, _ = self.window.get_size()
        x = geometry.x + max(12, (geometry.width - width) // 2)
        y = geometry.y + 34
        try:
            self.window.move(x, y)
        except Exception:
            pass

    def _tick(self) -> bool:
        if self.window.get_visible() and self._phase == "recording":
            elapsed = max(0, int(time.monotonic() - self._started_at))
            self.timer.set_text(f"{elapsed // 60:02d}:{elapsed % 60:02d}")
            self.symbol.set_opacity(1.0 if elapsed % 2 == 0 else 0.45)
        return True


def _read_commands(overlay: StatusOverlay) -> None:
    try:
        for line in sys.stdin:
            try:
                payload = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                GLib.idle_add(overlay.handle, payload)
    finally:
        GLib.idle_add(Gtk.main_quit)


def main() -> int:
    ok, _ = Gtk.init_check()
    if not ok:
        print("UNAVAILABLE", flush=True)
        return 2

    overlay = StatusOverlay()
    print("READY", flush=True)
    reader = threading.Thread(target=_read_commands, args=(overlay,), daemon=True)
    reader.start()
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
