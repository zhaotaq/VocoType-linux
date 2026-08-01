"""Disposable GTK text editor attached to the private candidate IBus bus."""

from __future__ import annotations

import argparse
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from app.latency_metrics import LatencyMetrics
from vocotype_version import __version__


class CandidateLabWindow(Gtk.ApplicationWindow):
    def __init__(
        self,
        application: Gtk.Application,
        *,
        engine: str,
        assistant_enabled: bool,
    ) -> None:
        super().__init__(application=application)
        self.engine = engine
        self.assistant_enabled = assistant_enabled
        self.metrics_path = Path.home() / ".local/state/vocotype/latency.json"
        self.set_title(f"VoCoType {__version__} 候选实验室（独立于当前输入法）")
        self.set_default_size(860, 620)
        self.set_border_width(18)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add(root)
        title = Gtk.Label()
        title.set_markup(
            "<span size='x-large' weight='bold'>VoCoType 候选实机验收</span>"
        )
        title.set_xalign(0.0)
        root.pack_start(title, False, False, 0)

        safety = Gtk.Label(
            label=(
                "这个窗口连接私有 D-Bus 与私有 IBus。关闭窗口即结束实验；"
                "桌面正在使用的 VoCoType 不会被注册、重启或切换。"
            )
        )
        safety.set_xalign(0.0)
        safety.set_line_wrap(True)
        root.pack_start(safety, False, False, 0)

        shortcuts = Gtk.Label(
            label=(
                "在下方输入框测试：Alt+1 普通输入 · Alt+2 长句 · Alt+3 自动回车 · "
                + (
                    "Alt+4 Ask AI · Alt+5 翻译"
                    if assistant_enabled
                    else "Alt+4/5 本次未复制 AI 凭据，保持关闭"
                )
            )
        )
        shortcuts.set_xalign(0.0)
        shortcuts.set_line_wrap(True)
        root.pack_start(shortcuts, False, False, 0)

        editor_frame = Gtk.Frame(label="候选输入框（内容仅存在于这个临时窗口）")
        root.pack_start(editor_frame, True, True, 0)
        scroll = Gtk.ScrolledWindow()
        scroll.set_hexpand(True)
        scroll.set_vexpand(True)
        editor_frame.add(scroll)
        self.editor = Gtk.TextView()
        self.editor.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.editor.set_left_margin(12)
        self.editor.set_right_margin(12)
        self.editor.set_top_margin(12)
        self.editor.set_bottom_margin(12)
        scroll.add(self.editor)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        root.pack_start(controls, False, False, 0)
        clear = Gtk.Button(label="清空测试输入框")
        clear.connect("clicked", lambda *_: self.editor.get_buffer().set_text(""))
        controls.pack_start(clear, False, False, 0)
        close = Gtk.Button(label="结束候选验收")
        close.get_style_context().add_class("suggested-action")
        close.connect("clicked", lambda *_: self.close())
        controls.pack_end(close, False, False, 0)

        self.metrics = Gtk.Label(label="尚无候选语音样本")
        self.metrics.set_xalign(0.0)
        self.metrics.set_line_wrap(True)
        root.pack_start(self.metrics, False, False, 0)
        GLib.timeout_add_seconds(1, self._refresh_metrics)
        GLib.idle_add(self.editor.grab_focus)

    def _refresh_metrics(self) -> bool:
        summary = LatencyMetrics(
            self.metrics_path,
            runtime_version=__version__,
        ).summary()
        count = int(summary.get("count", 0) or 0)
        modes = summary.get("modes", {})
        if count:
            order = ("normal", "long", "submit", "ask", "translate")
            labels = {
                "normal": "Alt+1",
                "long": "Alt+2",
                "submit": "Alt+3",
                "ask": "Alt+4",
                "translate": "Alt+5",
            }
            coverage = " · ".join(
                f"{labels[name]} {int(modes.get(name, 0))} 次" for name in order
            )
            self.metrics.set_text(
                f"本次候选会话：共 {count} 次 · {coverage}。只统计数字，不保存输入文字。"
            )
        else:
            self.metrics.set_text(
                "尚无候选语音样本；完成一次识别后这里会显示各快捷键次数，不显示文字。"
            )
        return True


class CandidateLabApplication(Gtk.Application):
    def __init__(self, *, engine: str, assistant_enabled: bool) -> None:
        super().__init__(application_id="org.vocotype.CandidateLab.Editor")
        self.engine = engine
        self.assistant_enabled = assistant_enabled

    def do_activate(self) -> None:
        window = self.get_active_window()
        if window is None:
            window = CandidateLabWindow(
                self,
                engine=self.engine,
                assistant_enabled=self.assistant_enabled,
            )
        window.show_all()
        window.present()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--assistant-enabled", default="0")
    args = parser.parse_args(argv)
    application = CandidateLabApplication(
        engine=args.engine,
        assistant_enabled=str(args.assistant_enabled).lower() in {"1", "true", "yes"},
    )
    return int(application.run([]))


if __name__ == "__main__":
    raise SystemExit(main())
