#!/usr/bin/env python3
"""GTK settings and diagnostics application for VoCoType."""

from __future__ import annotations

import argparse
import copy
from contextlib import contextmanager
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from .settings_manager import (
    ConfigValidationError,
    DEFAULT_IBUS_CONFIG_PATH,
    UserConfigStore,
    migrate_inline_api_key,
    runtime_diagnostics,
    validate_config,
)
from .config import DEFAULT_CONFIG, _merge_dict
from .asr_benchmark import extract_accuracy_study_sample, summarize_accuracy_study
from .diagnostics import (
    benchmark_ipc,
    collect_asr_status,
    collect_performance,
    collect_status,
    check_microphone,
    doctor,
    format_performance_report,
    inspect_installation,
    run_asr_benchmark,
    run_live_asr_benchmark,
    upgrade_plan,
)
from .diagnostics_view import (
    diagnostic_result_view_model,
    diagnostics_loading_view_model,
    diagnostics_overview_view_model,
)
from .desktop_identity import (
    APPLICATION_ICON,
    APPLICATION_ID,
    APPLICATION_NAME,
    ISSUE_TRACKER,
    PROJECT_HOMEPAGE,
)
from .microphone_probe import probe_microphone
from .audio_settings import (
    DEFAULT_AUDIO_CONFIG_PATH,
    audio_device_availability_view_model,
    backup_audio_settings,
    list_input_devices,
    load_audio_settings,
    rollback_audio_settings,
    save_audio_settings,
)
from .audio_utils import DEFAULT_NATIVE_SAMPLE_RATE
from .dictation_history import (
    DEFAULT_HISTORY_PATH,
    HistoryEntry,
    HistoryReadResult,
    clear_persisted_history,
    delete_persisted_history_entry,
    inspect_persisted_history,
    repair_persisted_history_permissions,
    restore_persisted_history_entry,
)
from .history_view import history_center_view_model
from .readiness import collect_readiness, readiness_view_model, version_status
from .restart_state import (
    apply_state_view_model,
    load_restart_state_for_config,
    mark_restart_required,
    mark_onboarding_completed,
    path_for_config,
)
from .rule_editor import (
    MAX_CORRECTION_LENGTH,
    MAX_CORRECTION_RULES,
    MAX_GLOSSARY_TERM_LENGTH,
    MAX_WORKFLOW_GLOSSARY,
    MAX_WORKFLOW_RULES,
    WORKFLOW_PROFILES,
    build_correction_rule,
    build_workflow_rule,
    correction_rule_view,
    split_terms,
    workflow_rule_view,
)
from .settings_state import SettingsChangeTracker, content_revision
from .settings_preview import change_preview_view_model
from .support_report import support_report_view_model
from .voice_test import voice_test_view_model
from .about_view import about_view_model
from .correction_capture import correction_capture_view_model
from .correction_preview import (
    analyze_correction_conflicts,
    correction_preview_view_model,
)
from vocotype_version import __version__


SETTINGS_PAGE_TITLES = {
    "welcome": "开始使用",
    "general": "常规与快捷键",
    "test": "语音试用",
    "history": "语音历史",
    "ai": "AI 与提示词",
    "automation": "工作流与纠错",
    "diagnostics": "诊断与恢复",
}


def _switch(active: bool = False) -> Gtk.Switch:
    widget = Gtk.Switch()
    widget.set_active(bool(active))
    widget.set_halign(Gtk.Align.START)
    return widget


def _entry(text: str = "") -> Gtk.Entry:
    widget = Gtk.Entry()
    widget.set_text(str(text or ""))
    widget.set_hexpand(True)
    return widget


def _combo(values: list[tuple[str, str]], active: str) -> Gtk.ComboBoxText:
    widget = Gtk.ComboBoxText()
    for value, label in values:
        widget.append(value, label)
    widget.set_active_id(active)
    if widget.get_active_id() is None:
        widget.set_active(0)
    return widget


def _restore_private_snapshot(path: Path, snapshot: bytes | None) -> None:
    """Restore one private settings file without exposing a partial write."""
    if snapshot is None:
        path.unlink(missing_ok=True)
        return

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".rollback",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(snapshot)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class SettingsWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Gtk.Application, config_path: str) -> None:
        super().__init__(application=application)
        self.store = UserConfigStore(config_path)
        self._base_title = "VoCoType 设置与诊断"
        self._change_tracker = SettingsChangeTracker()
        self._change_tracking_depth = 0
        self._restoring_rule_selection = False
        self._dirty_reasons: tuple[str, ...] = ()
        self._loaded_file_revisions: tuple[str, str] | None = None
        self._asr_accuracy_samples: list[dict[str, Any]] = []
        self._asr_accuracy_lock = threading.Lock()
        self._last_readiness: dict[str, Any] | None = None
        self._history_read_result = HistoryReadResult((), False, "")
        self._history_entries_by_id: dict[str, HistoryEntry] = {}
        self._history_last_deleted: HistoryEntry | None = None
        self._history_visible_limit = 50
        self._diagnostic_sequence = 0
        self._diagnostics_disposed = False
        self._voice_test_status_sequence = 0
        self._voice_test_runtime_status: dict[str, Any] | None = None
        self._voice_test_saved_config = copy.deepcopy(DEFAULT_CONFIG)
        self._voice_test_last_cleared: str | None = None
        self._support_report_sequence = 0
        self._last_support_report_text = ""
        self._restart_state: dict[str, Any] = {"required": False, "reasons": []}
        self._apply_operation = "idle"
        self._apply_restart_deadline = 0.0
        self._apply_success_until = 0.0
        self._apply_banner_dismissed = False
        self._apply_poll_source = 0
        self.set_title(self._base_title)
        self.set_icon_name(APPLICATION_ICON)
        self.set_default_size(980, 720)
        self.set_size_request(760, 560)

        self._install_window_actions(application)
        self.header_bar = Gtk.HeaderBar()
        self.header_bar.set_show_close_button(True)
        self.header_bar.set_title("VoCoType 设置")
        self.header_bar.set_subtitle(SETTINGS_PAGE_TITLES["welcome"])
        self.set_titlebar(self.header_bar)

        self.more_actions_button = Gtk.MenuButton()
        self.more_actions_button.set_tooltip_text("备份、回滚与重新加载")
        self.more_actions_button.add(
            Gtk.Image.new_from_icon_name(
                "open-menu-symbolic",
                Gtk.IconSize.BUTTON,
            )
        )
        self.more_actions_button.set_menu_model(self._build_window_menu())
        self.header_bar.pack_end(self.more_actions_button)

        self.save_button = Gtk.Button(label="保存")
        self.save_button.set_tooltip_text("保存所有设置（Ctrl+S）")
        self.save_button.set_action_name("win.save")
        self.save_button.get_style_context().add_class("suggested-action")
        self.header_bar.pack_end(self.save_button)

        self.preview_button = Gtk.Button(label="预览变更")
        self.preview_button.set_tooltip_text("保存前查看实际变化（Ctrl+Shift+P）")
        self.preview_button.set_action_name("win.preview")
        self.header_bar.pack_end(self.preview_button)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(root)
        notice = Gtk.Label(
            label="设置只会在点击“保存”后写入；需要重新载入时会显示“待应用”，不会自动中断当前输入。"
        )
        notice.set_xalign(0.0)
        notice.set_line_wrap(True)
        notice.set_margin_start(12)
        notice.set_margin_end(12)
        notice.set_margin_top(8)
        notice.get_style_context().add_class("dim-label")
        root.pack_start(notice, False, False, 0)

        self.apply_banner_revealer = Gtk.Revealer()
        self.apply_banner_revealer.set_transition_type(
            Gtk.RevealerTransitionType.SLIDE_DOWN
        )
        self.apply_banner_revealer.set_transition_duration(160)
        self.apply_banner = Gtk.InfoBar()
        self.apply_banner.set_show_close_button(True)
        self.apply_banner.connect("response", self._on_apply_banner_response)
        apply_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self.apply_banner_title = Gtk.Label()
        self.apply_banner_title.set_xalign(0.0)
        apply_content.pack_start(self.apply_banner_title, False, False, 0)
        self.apply_banner_detail = Gtk.Label()
        self.apply_banner_detail.set_xalign(0.0)
        self.apply_banner_detail.set_line_wrap(True)
        apply_content.pack_start(self.apply_banner_detail, False, False, 0)
        self.apply_banner.get_content_area().pack_start(
            apply_content,
            True,
            True,
            0,
        )
        self.apply_restart_button = self.apply_banner.add_button(
            "立即应用（重启 IBus）",
            Gtk.ResponseType.APPLY,
        )
        self.apply_diagnostics_button = self.apply_banner.add_button(
            "打开诊断",
            Gtk.ResponseType.HELP,
        )
        self.apply_diagnostics_button.set_no_show_all(True)
        self.apply_diagnostics_button.hide()
        self.apply_banner_revealer.add(self.apply_banner)
        root.pack_start(self.apply_banner_revealer, False, False, 0)

        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        content.set_hexpand(True)
        content.set_vexpand(True)
        root.pack_start(content, True, True, 0)

        sidebar_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar_frame.set_size_request(190, -1)
        sidebar_frame.set_border_width(6)
        self.page_sidebar = Gtk.StackSidebar()
        self.page_sidebar.set_vexpand(True)
        sidebar_frame.pack_start(self.page_sidebar, True, True, 0)
        content.pack_start(sidebar_frame, False, False, 0)
        content.pack_start(
            Gtk.Separator(orientation=Gtk.Orientation.VERTICAL),
            False,
            False,
            0,
        )

        self.page_stack = Gtk.Stack()
        self.page_stack.set_hexpand(True)
        self.page_stack.set_vexpand(True)
        self.page_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.page_stack.set_transition_duration(160)
        self.page_stack.connect(
            "notify::visible-child-name",
            self._on_settings_page_changed,
        )
        self.page_sidebar.set_stack(self.page_stack)
        content.pack_start(self.page_stack, True, True, 0)

        self._build_welcome_page()
        self._build_general_page()
        self._build_voice_test_page()
        self._build_history_page()
        self._build_ai_page()
        self._build_automation_page()
        self._build_diagnostics_page()
        self._show_settings_page("welcome")

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        footer.set_margin_start(12)
        footer.set_margin_end(12)
        footer.set_margin_bottom(8)
        root.pack_start(footer, False, False, 0)
        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        footer.pack_start(status_row, False, False, 0)
        self.dirty_label = Gtk.Label(label="")
        self.dirty_label.set_xalign(0.0)
        status_row.pack_start(self.dirty_label, False, False, 0)
        self.status_label = Gtk.Label(label="")
        self.status_label.set_xalign(0.0)
        self.status_label.set_hexpand(True)
        status_row.pack_start(self.status_label, True, True, 0)

        self._connect_change_tracking()
        self.connect("delete-event", self._on_delete_event)
        self.connect("destroy", self._on_diagnostics_window_destroyed)
        self.reload()
        self._apply_poll_source = GLib.timeout_add_seconds(
            1,
            self._poll_apply_state,
        )

    def _install_window_actions(self, application: Gtk.Application) -> None:
        callbacks = {
            "save": self.save,
            "preview": self.preview_changes,
            "reload": self.request_reload,
            "validate": self.validate_current,
            "backup": self.backup_current,
            "rollback": self.rollback_current,
            "about": self.show_about_dialog,
        }
        self._window_actions: dict[str, Gio.SimpleAction] = {}
        for name, callback in callbacks.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect(
                "activate",
                lambda _action, _parameter, handler=callback: handler(),
            )
            self.add_action(action)
            self._window_actions[name] = action
        application.set_accels_for_action("win.save", ["<Primary>s"])
        application.set_accels_for_action("win.preview", ["<Primary><Shift>p"])
        application.set_accels_for_action("win.reload", ["<Primary>r"])

    @staticmethod
    def _build_window_menu() -> Gio.Menu:
        menu = Gio.Menu()
        settings = Gio.Menu()
        settings.append("重新加载当前配置", "win.reload")
        settings.append("校验当前设置", "win.validate")
        menu.append_section(None, settings)
        recovery = Gio.Menu()
        recovery.append("立即备份", "win.backup")
        recovery.append("回滚最近备份", "win.rollback")
        menu.append_section(None, recovery)
        help_menu = Gio.Menu()
        help_menu.append("关于 VoCoType", "win.about")
        menu.append_section(None, help_menu)
        return menu

    def _build_about_dialog(self) -> Gtk.Dialog:
        model = about_view_model(
            version_status(),
            application_version=__version__,
        )
        dialog = Gtk.Dialog(
            title="关于 VoCoType",
            transient_for=self,
            modal=True,
            destroy_with_parent=True,
        )
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(560, 520)
        body = dialog.get_content_area()
        body.set_spacing(12)
        body.set_border_width(16)

        identity = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        icon = Gtk.Image.new_from_icon_name(APPLICATION_ICON, Gtk.IconSize.DIALOG)
        icon.set_pixel_size(72)
        icon.set_valign(Gtk.Align.START)
        identity.pack_start(icon, False, False, 0)
        identity_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        name = Gtk.Label()
        name.set_xalign(0.0)
        name.set_markup("<span size='xx-large' weight='bold'>VoCoType</span>")
        identity_text.pack_start(name, False, False, 0)
        description = Gtk.Label(
            label="Linux IBus 语音输入法 · 候选版本质量硬化中"
        )
        description.set_xalign(0.0)
        description.set_line_wrap(True)
        identity_text.pack_start(description, False, False, 0)
        app_id = Gtk.Label(label=APPLICATION_ID)
        app_id.set_xalign(0.0)
        app_id.set_selectable(True)
        app_id.get_style_context().add_class("dim-label")
        identity_text.pack_start(app_id, False, False, 0)
        identity.pack_start(identity_text, True, True, 0)
        body.pack_start(identity, False, False, 0)

        status_frame = Gtk.Frame(label="版本与安装状态")
        status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        status_box.set_border_width(10)
        status_frame.add(status_box)
        color = {
            "success": "#166534",
            "info": "#2563eb",
            "warning": "#b45309",
            "error": "#b91c1c",
        }.get(str(model["level"]), "#4b5563")
        status_title = Gtk.Label()
        status_title.set_xalign(0.0)
        status_title.set_line_wrap(True)
        escaped_title = GLib.markup_escape_text(str(model["title"]))
        status_title.set_markup(
            f"<span foreground='{color}' weight='bold'>{escaped_title}</span>"
        )
        status_box.pack_start(status_title, False, False, 0)
        status_detail = Gtk.Label(label=str(model["detail"]))
        status_detail.set_xalign(0.0)
        status_detail.set_line_wrap(True)
        status_box.pack_start(status_detail, False, False, 0)
        versions = Gtk.Grid(column_spacing=16, row_spacing=6)
        for row_index, row in enumerate(model["rows"]):
            caption = Gtk.Label(label=str(row["label"]))
            caption.set_xalign(0.0)
            caption.get_style_context().add_class("dim-label")
            versions.attach(caption, 0, row_index, 1, 1)
            value = Gtk.Label(label=str(row["value"]))
            value.set_xalign(0.0)
            value.set_selectable(True)
            versions.attach(value, 1, row_index, 1, 1)
        status_box.pack_start(versions, False, False, 0)
        body.pack_start(status_frame, False, False, 0)

        license_label = Gtk.Label(
            label="许可证：GPL-3.0-only · 开源 Linux IBus 集成"
        )
        license_label.set_xalign(0.0)
        license_label.set_selectable(True)
        body.pack_start(license_label, False, False, 0)

        actions = Gtk.FlowBox()
        actions.set_selection_mode(Gtk.SelectionMode.NONE)
        actions.set_min_children_per_line(1)
        actions.set_max_children_per_line(3)
        actions.set_column_spacing(8)
        copy_button = Gtk.Button(label="复制版本信息")
        copy_button.connect(
            "clicked",
            lambda *_: self.copy_about_version_info(str(model["copy_text"])),
        )
        actions.add(copy_button)
        homepage_button = Gtk.Button(label="项目主页（外部）")
        homepage_button.connect(
            "clicked",
            lambda *_: self.open_about_external_link(
                PROJECT_HOMEPAGE,
                "项目主页",
            ),
        )
        actions.add(homepage_button)
        issues_button = Gtk.Button(label="报告问题（外部）")
        issues_button.connect(
            "clicked",
            lambda *_: self.open_about_external_link(
                ISSUE_TRACKER,
                "问题页",
            ),
        )
        actions.add(issues_button)
        body.pack_start(actions, False, False, 0)

        privacy = Gtk.Label(label=str(model["privacy_note"]))
        privacy.set_xalign(0.0)
        privacy.set_line_wrap(True)
        privacy.get_style_context().add_class("dim-label")
        body.pack_start(privacy, False, False, 0)
        dialog.vocotype_about_model = model
        return dialog

    def show_about_dialog(self) -> None:
        dialog = self._build_about_dialog()
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def copy_about_version_info(self, text: str) -> None:
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(str(text), -1)
        self._set_status("已复制 VoCoType 版本信息")

    def open_about_external_link(self, uri: str, label: str) -> None:
        if uri not in {PROJECT_HOMEPAGE, ISSUE_TRACKER}:
            self._set_status("已拒绝未授权的外部链接", error=True)
            return
        try:
            opened = Gtk.show_uri_on_window(self, uri, Gdk.CURRENT_TIME)
            if opened is False:
                raise RuntimeError("desktop URI handler rejected request")
            self._set_status(f"已交给系统浏览器打开{label}")
        except Exception:  # noqa: BLE001
            self._set_status(f"无法打开{label}；请检查默认浏览器", error=True)

    def _add_settings_page(
        self,
        page_name: str,
        page: Gtk.Widget,
    ) -> None:
        try:
            title = SETTINGS_PAGE_TITLES[page_name]
        except KeyError as exc:
            raise ValueError(f"unknown settings page: {page_name}") from exc
        if self.page_stack.get_child_by_name(page_name) is not None:
            raise ValueError(f"duplicate settings page: {page_name}")
        self.page_stack.add_titled(page, page_name, title)
        # Gtk.Stack ignores an invisible child when selecting by name. Mark the
        # page itself visible even while the parent window stays hidden so
        # background/automated construction has the same initial page as the
        # real application window.
        page.show()

    def _show_settings_page(self, page_name: str) -> bool:
        if page_name not in SETTINGS_PAGE_TITLES:
            return False
        self.page_stack.set_visible_child_name(page_name)
        return True

    def _on_settings_page_changed(self, *_args) -> None:
        page_name = self.page_stack.get_visible_child_name() or "welcome"
        title = SETTINGS_PAGE_TITLES.get(page_name, "设置")
        states: list[str] = []
        if self._dirty_reasons:
            states.append("未保存")
        if self._apply_operation == "restarting":
            states.append("正在应用")
        elif self._apply_operation == "failed":
            states.append("应用未确认")
        elif self._restart_state.get("required"):
            states.append("待应用")
        if states:
            title += " · " + " · ".join(states)
        self.header_bar.set_subtitle(title)

    def _render_apply_state(self, *, force_show: bool = False) -> None:
        model = apply_state_view_model(
            self._restart_state,
            dirty=bool(self._dirty_reasons),
            operation=self._apply_operation,
        )
        escaped = GLib.markup_escape_text(str(model["summary"]))
        self.apply_banner_title.set_markup(f"<b>{escaped}</b>")
        self.apply_banner_detail.set_text(str(model["detail"]))
        message_type = {
            "warning": Gtk.MessageType.WARNING,
            "error": Gtk.MessageType.ERROR,
            "info": Gtk.MessageType.INFO,
            "success": Gtk.MessageType.INFO,
        }.get(str(model["level"]), Gtk.MessageType.INFO)
        self.apply_banner.set_message_type(message_type)
        self.apply_restart_button.set_label(str(model["action_label"]))
        self.apply_restart_button.set_sensitive(bool(model["can_restart"]))
        if model["status"] == "failed":
            self.apply_diagnostics_button.show()
        else:
            self.apply_diagnostics_button.hide()

        if model["show_banner"]:
            if force_show:
                self._apply_banner_dismissed = False
            self.apply_banner_revealer.set_reveal_child(
                not self._apply_banner_dismissed
            )
        else:
            self._apply_banner_dismissed = False
            self.apply_banner_revealer.set_reveal_child(False)

        if hasattr(self, "dirty_label"):
            if self._dirty_reasons:
                markup = "<span foreground='#d97706' weight='bold'>● 未保存</span>"
            else:
                color = {
                    "pending": "#d97706",
                    "restarting": "#2563eb",
                    "failed": "#b91c1c",
                }.get(str(model["status"]), "#166534")
                footer = GLib.markup_escape_text(str(model["footer"]))
                markup = f"<span foreground='{color}' weight='bold'>{footer}</span>"
            self.dirty_label.set_markup(markup)
        if hasattr(self, "voice_test_status_title"):
            self._refresh_voice_test_model()
        self._on_settings_page_changed()

    def _refresh_apply_state(self, *, force_show: bool = False) -> None:
        self._restart_state = load_restart_state_for_config(self.store.path)
        if not self._restart_state.get("required") and self._apply_operation in {
            "failed",
            "restarting",
        }:
            self._apply_operation = "applied"
            self._apply_success_until = time.monotonic() + 5.0
        self._render_apply_state(force_show=force_show)

    def _poll_apply_state(self) -> bool:
        if self._diagnostics_disposed:
            return False
        previous_required = bool(self._restart_state.get("required"))
        current = load_restart_state_for_config(self.store.path)
        required = bool(current.get("required"))
        now = time.monotonic()
        force_show = False
        applied = False

        if self._apply_operation == "restarting":
            if not required:
                self._apply_operation = "applied"
                self._apply_restart_deadline = 0.0
                self._apply_success_until = now + 5.0
                force_show = True
                applied = True
            elif self._apply_restart_deadline and now >= self._apply_restart_deadline:
                self._apply_operation = "failed"
                self._apply_restart_deadline = 0.0
                force_show = True
        elif previous_required and not required:
            self._apply_operation = "applied"
            self._apply_success_until = now + 5.0
            force_show = True
            applied = True
        elif not previous_required and required:
            self._apply_operation = "idle"
            force_show = True
        elif self._apply_operation == "applied" and now >= self._apply_success_until:
            self._apply_operation = "idle"

        self._restart_state = current
        self._render_apply_state(force_show=force_show)
        if applied:
            self._set_status("新的 IBus 进程已确认：保存的设置现在已经生效")
            self.refresh_readiness_async()
            self.refresh_diagnostics()
            self.refresh_voice_test_status_async()
        elif self._apply_operation == "failed" and force_show:
            self._set_status("IBus 重载未在预期时间内得到确认", error=True)
        return True

    def _on_apply_banner_response(
        self,
        _banner: Gtk.InfoBar,
        response: int,
    ) -> None:
        if response == Gtk.ResponseType.APPLY:
            self.restart_ibus()
        elif response == Gtk.ResponseType.HELP:
            self._show_settings_page("diagnostics")
            self.refresh_diagnostics()
        elif response in {Gtk.ResponseType.CLOSE, Gtk.ResponseType.DELETE_EVENT}:
            self._apply_banner_dismissed = True
            self.apply_banner_revealer.set_reveal_child(False)

    @staticmethod
    def _page_box() -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_border_width(14)
        return box

    @staticmethod
    def _grid() -> Gtk.Grid:
        grid = Gtk.Grid(column_spacing=16, row_spacing=10)
        grid.set_hexpand(True)
        return grid

    @staticmethod
    def _add_row(grid: Gtk.Grid, row: int, label: str, widget: Gtk.Widget) -> None:
        caption = Gtk.Label(label=label)
        caption.set_xalign(0.0)
        caption.set_valign(Gtk.Align.CENTER)
        grid.attach(caption, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)

    @contextmanager
    def _suspend_change_tracking(self):
        self._change_tracking_depth += 1
        try:
            yield
        finally:
            self._change_tracking_depth = max(0, self._change_tracking_depth - 1)

    def _current_editor_state(self) -> dict[str, Any]:
        return {
            "config": self.collect_patch(),
            "audio": {
                "device_name": self.audio_device.get_active_id() or "",
                "sample_rate": self.audio_sample_rate.get_text().strip(),
            },
        }

    @staticmethod
    def _optional_file_bytes(path: Path) -> bytes | None:
        return path.read_bytes() if path.exists() else None

    def _settings_file_revisions(self) -> tuple[str, str]:
        audio_path = Path(os.path.expanduser(DEFAULT_AUDIO_CONFIG_PATH)).resolve()
        return (
            content_revision(self._optional_file_bytes(self.store.path)),
            content_revision(self._optional_file_bytes(audio_path)),
        )

    def _connect_change_tracking(self) -> None:
        entries = (
            self.hotkey_normal,
            self.hotkey_long,
            self.hotkey_submit,
            self.hotkey_ask,
            self.hotkey_translate,
            self.audio_sample_rate,
            self.slm_endpoint,
            self.slm_model,
            self.slm_api_env,
            self.translation_target,
            self.workflow_default_glossary,
        )
        for widget in entries:
            widget.connect("changed", self._on_config_widget_changed)

        switches = (
            self.external_status,
            self.auto_stop_enabled,
            self.persist_history,
            self.slm_enabled,
            self.slm_fallback,
            self.typing_assistant_enabled,
            self.assistant_enabled,
            self.ask_requires_selection,
            self.workflows_enabled,
            self.voice_commands_enabled,
            self.corrections_enabled,
        )
        for widget in switches:
            widget.connect("notify::active", self._on_config_widget_changed)

        combos = (
            self.status_style,
            self.audio_device,
            self.slm_provider,
            self.slm_profile,
            self.workflow_default_profile,
        )
        for widget in combos:
            widget.connect("changed", self._on_config_widget_changed)

        for widget in (self.auto_stop_silence, self.history_limit):
            widget.connect("value-changed", self._on_config_widget_changed)
        self.glossary_view.get_buffer().connect(
            "changed", self._on_config_widget_changed
        )

        for widget in (
            self.workflow_name,
            self.workflow_terms,
            self.workflow_glossary,
        ):
            widget.connect("changed", self._on_workflow_draft_changed)
        self.workflow_profile.connect("changed", self._on_workflow_draft_changed)

        for widget in (self.correction_from, self.correction_to):
            widget.connect("changed", self._on_correction_draft_changed)
        for widget in (self.correction_case_sensitive, self.correction_whole_word):
            widget.connect("notify::active", self._on_correction_draft_changed)

    def _on_config_widget_changed(self, *_args) -> None:
        if (
            _args
            and hasattr(self, "audio_device")
            and _args[0] is self.audio_device
        ):
            self._render_audio_device_availability()
        if hasattr(self, "correction_preview_input"):
            self._refresh_correction_preview()
        self._update_dirty_state()

    def _on_workflow_draft_changed(self, *_args) -> None:
        if self._change_tracking_depth:
            return
        self._change_tracker.mark_workflow_draft()
        self._update_dirty_state()

    def _on_correction_draft_changed(self, *_args) -> None:
        if self._change_tracking_depth:
            return
        self._change_tracker.mark_correction_draft()
        self._refresh_correction_preview()
        self._update_dirty_state()

    def _update_dirty_state(self) -> None:
        if self._change_tracking_depth:
            return
        try:
            state = self._current_editor_state()
            reasons = self._change_tracker.dirty_reasons(state)
        except Exception:
            reasons = self._change_tracker.dirty_reasons(None, state_valid=False)
        self._dirty_reasons = reasons
        dirty = bool(reasons)
        self.set_title(
            f"{self._base_title} — 有未保存修改" if dirty else self._base_title
        )
        self.save_button.set_sensitive(dirty)
        self.preview_button.set_sensitive(dirty)
        self._window_actions["save"].set_enabled(dirty)
        self._window_actions["preview"].set_enabled(dirty)
        self._render_apply_state()

    def _confirm_discard_changes(self, action: str) -> bool:
        self._update_dirty_state()
        if not self._dirty_reasons:
            return True
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=f"放弃未保存修改并{action}？",
        )
        dialog.format_secondary_text(
            "尚未写入配置的设置和规则草稿会丢失；当前输入法不会受影响。"
        )
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def _confirm_discard_draft(self, label: str) -> bool:
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=f"放弃尚未应用的{label}修改？",
        )
        dialog.format_secondary_text(
            f"请先点击“更新{label}”或“添加{label}”把表单放入待保存列表。"
        )
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def request_reload(self) -> None:
        if self._confirm_discard_changes("重新加载"):
            self.reload()

    def _on_delete_event(self, *_args) -> bool:
        self._update_dirty_state()
        if not self._dirty_reasons:
            return False
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.NONE,
            text="设置还没有保存",
        )
        dialog.format_secondary_text(
            "可以先保存再关闭，或明确放弃本次修改。保存不会自动重启 IBus。"
        )
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        dialog.add_button("不保存并关闭", Gtk.ResponseType.REJECT)
        dialog.add_button("保存并关闭", Gtk.ResponseType.ACCEPT)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.REJECT:
            return False
        if response == Gtk.ResponseType.ACCEPT:
            return not self.save()
        return True

    def _build_welcome_page(self) -> None:
        page = self._page_box()
        intro = Gtk.Label(
            label=(
                "这里可以先确认 VoCoType 是否准备好：麦克风、IBus 输入源、安装文件、"
                "版本和待重启设置都会显示在同一页。首次使用建议按顺序检查，再开始说话。"
            )
        )
        intro.set_xalign(0.0)
        intro.set_line_wrap(True)
        page.pack_start(intro, False, False, 0)

        buttons = Gtk.FlowBox()
        buttons.set_selection_mode(Gtk.SelectionMode.NONE)
        buttons.set_row_spacing(8)
        buttons.set_column_spacing(8)
        buttons.set_min_children_per_line(1)
        buttons.set_max_children_per_line(4)
        refresh = Gtk.Button(label="刷新就绪状态")
        refresh.connect("clicked", lambda *_: self.refresh_readiness_async())
        buttons.add(refresh)
        general = Gtk.Button(label="去设置麦克风和快捷键")
        general.connect("clicked", lambda *_: self._show_settings_page("general"))
        buttons.add(general)
        trial = Gtk.Button(label="打开语音试用区")
        trial.connect("clicked", lambda *_: self._show_settings_page("test"))
        buttons.add(trial)
        self.complete_onboarding_button = Gtk.Button(label="完成首次设置")
        self.complete_onboarding_button.set_sensitive(False)
        self.complete_onboarding_button.connect(
            "clicked", lambda *_: self.complete_onboarding()
        )
        buttons.add(self.complete_onboarding_button)
        page.pack_start(buttons, False, False, 0)

        self.readiness_summary = Gtk.Label(label="正在检查…")
        self.readiness_summary.set_xalign(0.0)
        self.readiness_summary.set_line_wrap(True)
        page.pack_start(self.readiness_summary, False, False, 0)

        self.readiness_list = Gtk.ListBox()
        self.readiness_list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll = Gtk.ScrolledWindow()
        scroll.set_min_content_height(320)
        scroll.add(self.readiness_list)
        page.pack_start(scroll, True, True, 0)

        self.readiness_next_steps = Gtk.Label(label="")
        self.readiness_next_steps.set_xalign(0.0)
        self.readiness_next_steps.set_line_wrap(True)
        page.pack_start(self.readiness_next_steps, False, False, 0)

        privacy = Gtk.Label(
            label="就绪页不显示 API Key、语音文字或完整日志。"
        )
        privacy.set_xalign(0.0)
        privacy.get_style_context().add_class("dim-label")
        page.pack_start(privacy, False, False, 0)
        self._add_settings_page("welcome", page)

    def refresh_readiness_async(self) -> None:
        self._set_status("正在检查 VoCoType 就绪状态…")
        config_path = str(self.store.path)

        def worker() -> None:
            try:
                payload = {"ok": True, "result": collect_readiness(config_path)}
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": str(exc)}
            GLib.idle_add(self._apply_readiness, payload)

        threading.Thread(
            target=worker,
            name="vocotype-settings-readiness",
            daemon=True,
        ).start()

    def _apply_readiness(self, payload: dict[str, Any]) -> bool:
        if payload.get("ok") and isinstance(payload.get("result"), dict):
            self._last_readiness = payload["result"]
            model = readiness_view_model(self._last_readiness)
        else:
            self._last_readiness = None
            model = {
                "title": "无法完成就绪检查",
                "message": "请稍后重试，或在“诊断”页运行完整环境检查。",
                "checks": [
                    {
                        "label": "就绪检查",
                        "level": "error",
                        "state": "失败",
                        "summary": str(payload.get("error", "未知错误"))[:180],
                        "detail": "",
                    }
                ],
                "next_steps": ["点击“刷新就绪状态”重试"],
                "ready": False,
                "onboarding_completed": False,
            }
        self._render_readiness(model)
        self._set_status(
            "就绪状态检查完成" if payload.get("ok") else "就绪状态检查失败",
            error=not bool(payload.get("ok")),
        )
        return False

    def _render_readiness(self, model: dict[str, Any]) -> None:
        title = GLib.markup_escape_text(str(model.get("title", "")))
        message = GLib.markup_escape_text(str(model.get("message", "")))
        self.readiness_summary.set_markup(
            f"<span size='large' weight='bold'>{title}</span>\n{message}"
        )
        for child in self.readiness_list.get_children():
            self.readiness_list.remove(child)
        symbols = {"ok": "✓", "info": "•", "warn": "!", "error": "×"}
        for item in model.get("checks", []):
            if not isinstance(item, dict):
                continue
            row = Gtk.ListBoxRow()
            body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            body.set_border_width(10)
            row.add(body)
            level = str(item.get("level", "warn"))
            symbol = Gtk.Label(label=symbols.get(level, "!"))
            symbol.set_width_chars(2)
            symbol.set_valign(Gtk.Align.START)
            body.pack_start(symbol, False, False, 0)
            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            body.pack_start(text_box, True, True, 0)
            headline = Gtk.Label()
            headline.set_xalign(0.0)
            label = GLib.markup_escape_text(str(item.get("label", "未命名检查")))
            state = GLib.markup_escape_text(str(item.get("state", "")))
            headline.set_markup(f"<b>{label}</b>  <small>{state}</small>")
            text_box.pack_start(headline, False, False, 0)
            summary = Gtk.Label(label=str(item.get("summary", "")))
            summary.set_xalign(0.0)
            summary.set_line_wrap(True)
            text_box.pack_start(summary, False, False, 0)
            detail_text = str(item.get("detail", "") or "")
            if detail_text:
                detail = Gtk.Label(label=detail_text)
                detail.set_xalign(0.0)
                detail.set_line_wrap(True)
                detail.get_style_context().add_class("dim-label")
                text_box.pack_start(detail, False, False, 0)
            self.readiness_list.add(row)
        steps = [
            str(step)
            for step in model.get("next_steps", [])
            if str(step).strip()
        ]
        self.readiness_next_steps.set_text(
            "\n".join(
                ["接下来可以："]
                + [f"{index}. {step}" for index, step in enumerate(steps, 1)]
            )
            if steps
            else ""
        )
        completed = bool(model.get("onboarding_completed"))
        self.complete_onboarding_button.set_label(
            "首次设置已完成" if completed else "完成首次设置"
        )
        self.complete_onboarding_button.set_sensitive(
            bool(model.get("ready")) and not completed
        )
        self.readiness_list.show_all()

    def complete_onboarding(self) -> None:
        if self._last_readiness is None:
            self._set_status("请先刷新就绪状态", error=True)
            self.refresh_readiness_async()
            return
        if not self._last_readiness.get("ready"):
            self._set_status("还有阻断项需要处理，暂不能完成首次设置", error=True)
            return
        try:
            marker = mark_onboarding_completed(__version__)
            self._set_status(f"首次设置已完成（{marker}）；以后可在此页重新检查")
            self.refresh_readiness_async()
        except Exception as exc:
            self._set_status(f"无法保存首次设置状态：{exc}", error=True)

    def _build_general_page(self) -> None:
        page = self._page_box()
        grid = self._grid()
        page.pack_start(grid, False, False, 0)
        self.external_status = _switch(True)
        self.status_style = _combo(
            [
                ("auto", "自动：悬浮层失败时回退通知"),
                ("overlay", "常驻悬浮层"),
                ("notification", "桌面通知"),
            ],
            "auto",
        )
        self.hotkey_normal = _entry()
        self.hotkey_long = _entry()
        self.hotkey_submit = _entry()
        self.hotkey_ask = _entry()
        self.hotkey_translate = _entry()
        self.audio_device = Gtk.ComboBoxText()
        # The actual desktop/native rate is loaded in reload(); use the same
        # shared default here so a partially constructed window never shows a
        # misleading value before the first device probe completes.
        self.audio_sample_rate = _entry(str(DEFAULT_NATIVE_SAMPLE_RATE))
        self.auto_stop_enabled = _switch(False)
        self.auto_stop_silence = Gtk.SpinButton.new_with_range(400, 5000, 50)
        self.auto_stop_silence.set_value(900)
        self._populate_audio_devices()
        rows = [
            ("显示外部录音状态", self.external_status),
            ("状态样式", self.status_style),
            ("麦克风设备", self.audio_device),
            ("采样率", self.audio_sample_rate),
            ("说完自动停止（可选）", self.auto_stop_enabled),
            ("停止前静音时长（毫秒）", self.auto_stop_silence),
            ("普通语音", self.hotkey_normal),
            ("长句润色", self.hotkey_long),
            ("识别后自动回车", self.hotkey_submit),
            ("选中文本 Ask AI", self.hotkey_ask),
            ("语音翻译", self.hotkey_translate),
        ]
        for row, (label, widget) in enumerate(rows):
            self._add_row(grid, row, label, widget)
        self.audio_device_status = Gtk.Label()
        self.audio_device_status.set_xalign(0.0)
        self.audio_device_status.set_line_wrap(True)
        page.pack_start(self.audio_device_status, False, False, 0)
        self._render_audio_device_availability()
        note = Gtk.Label(
            label=(
                "“说完自动停止”默认关闭；启用后按一次 Alt+1/2/3 开始，说完并持续静音后自动识别。"
                "Ask AI 和翻译关闭时 Alt+4 / Alt+5 不会被 VoCoType 拦截。"
            )
        )
        note.set_xalign(0.0)
        note.set_line_wrap(True)
        page.pack_start(note, False, False, 0)
        self._add_settings_page("general", page)

    def _build_voice_test_page(self) -> None:
        page = self._page_box()

        intro = Gtk.Label(
            label=(
                "这是一个只在当前设置窗口存在的试用区。"
                "它不会主动打开麦克风，只接收正在运行的 VoCoType 输入。"
            )
        )
        intro.set_xalign(0.0)
        intro.set_line_wrap(True)
        page.pack_start(intro, False, False, 0)

        status_frame = Gtk.Frame()
        status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        status_box.set_border_width(10)
        status_frame.add(status_box)
        self.voice_test_status_title = Gtk.Label()
        self.voice_test_status_title.set_xalign(0.0)
        self.voice_test_status_title.set_line_wrap(True)
        status_box.pack_start(self.voice_test_status_title, False, False, 0)
        self.voice_test_status_detail = Gtk.Label()
        self.voice_test_status_detail.set_xalign(0.0)
        self.voice_test_status_detail.set_line_wrap(True)
        status_box.pack_start(self.voice_test_status_detail, False, False, 0)
        self.voice_test_config_scope = Gtk.Label()
        self.voice_test_config_scope.set_xalign(0.0)
        self.voice_test_config_scope.set_line_wrap(True)
        self.voice_test_config_scope.get_style_context().add_class("dim-label")
        status_box.pack_start(self.voice_test_config_scope, False, False, 0)
        page.pack_start(status_frame, False, False, 0)

        mode_heading = Gtk.Label()
        mode_heading.set_xalign(0.0)
        mode_heading.set_markup("<b>当前五种模式（显示已保存设置）</b>")
        page.pack_start(mode_heading, False, False, 0)
        modes = Gtk.FlowBox()
        modes.set_selection_mode(Gtk.SelectionMode.NONE)
        modes.set_row_spacing(8)
        modes.set_column_spacing(8)
        modes.set_min_children_per_line(1)
        modes.set_max_children_per_line(3)
        modes.set_homogeneous(True)
        self.voice_test_mode_widgets: dict[
            str, tuple[Gtk.Label, Gtk.Label, Gtk.Label]
        ] = {}
        initial_model = voice_test_view_model(
            self._voice_test_saved_config,
            None,
            self._restart_state,
        )
        for mode in initial_model["modes"]:
            frame = Gtk.Frame()
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            card.set_border_width(9)
            frame.add(card)
            headline = Gtk.Label()
            headline.set_xalign(0.0)
            headline.set_line_wrap(True)
            card.pack_start(headline, False, False, 0)
            description = Gtk.Label()
            description.set_xalign(0.0)
            description.set_line_wrap(True)
            card.pack_start(description, False, False, 0)
            usage = Gtk.Label()
            usage.set_xalign(0.0)
            usage.set_line_wrap(True)
            usage.get_style_context().add_class("dim-label")
            card.pack_start(usage, False, False, 0)
            self.voice_test_mode_widgets[str(mode["id"])] = (
                headline,
                description,
                usage,
            )
            modes.add(frame)
        page.pack_start(modes, False, False, 0)

        editor_frame = Gtk.Frame(label="临时试用文本框")
        editor_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        editor_box.set_border_width(10)
        editor_frame.add(editor_box)
        instruction = Gtk.Label(
            label=(
                "先确认 VoCoType 是当前输入源，再点击文本框。"
                "按对应快捷键开始，再按一次停止。"
            )
        )
        instruction.set_xalign(0.0)
        instruction.set_line_wrap(True)
        editor_box.pack_start(instruction, False, False, 0)
        self.voice_test_view = Gtk.TextView()
        self.voice_test_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.voice_test_view.set_accepts_tab(False)
        self.voice_test_view.set_hexpand(True)
        self.voice_test_view.set_vexpand(True)
        editor_scroll = Gtk.ScrolledWindow()
        editor_scroll.set_min_content_height(190)
        editor_scroll.set_hexpand(True)
        editor_scroll.set_vexpand(True)
        editor_scroll.add(self.voice_test_view)
        editor_box.pack_start(editor_scroll, True, True, 0)

        editor_actions = Gtk.FlowBox()
        editor_actions.set_selection_mode(Gtk.SelectionMode.NONE)
        editor_actions.set_row_spacing(8)
        editor_actions.set_column_spacing(8)
        editor_actions.set_min_children_per_line(2)
        editor_actions.set_max_children_per_line(4)
        focus_button = Gtk.Button(label="聚焦文本框")
        focus_button.connect("clicked", lambda *_: self.voice_test_view.grab_focus())
        editor_actions.add(focus_button)
        sample_button = Gtk.Button(label="载入选区示例")
        sample_button.connect("clicked", lambda *_: self.load_voice_test_selection())
        editor_actions.add(sample_button)
        self.voice_test_correction_button = Gtk.Button(label="从选区创建纠错")
        self.voice_test_correction_button.connect(
            "clicked",
            lambda *_: self.stage_voice_test_correction(),
        )
        editor_actions.add(self.voice_test_correction_button)
        self.voice_test_copy_button = Gtk.Button(label="复制全部")
        self.voice_test_copy_button.connect("clicked", lambda *_: self.copy_voice_test_text())
        editor_actions.add(self.voice_test_copy_button)
        self.voice_test_clear_button = Gtk.Button(label="清空试用区")
        self.voice_test_clear_button.connect("clicked", lambda *_: self.clear_voice_test_text())
        editor_actions.add(self.voice_test_clear_button)
        self.voice_test_undo_button = Gtk.Button(label="撤销清空")
        self.voice_test_undo_button.set_no_show_all(True)
        self.voice_test_undo_button.hide()
        self.voice_test_undo_button.connect("clicked", lambda *_: self.undo_clear_voice_test_text())
        editor_actions.add(self.voice_test_undo_button)
        editor_box.pack_start(editor_actions, False, False, 0)

        self.voice_test_correction_hint = Gtk.Label()
        self.voice_test_correction_hint.set_xalign(0.0)
        self.voice_test_correction_hint.set_line_wrap(True)
        self.voice_test_correction_hint.get_style_context().add_class("dim-label")
        editor_box.pack_start(self.voice_test_correction_hint, False, False, 0)

        self.voice_test_text_status = Gtk.Label()
        self.voice_test_text_status.set_xalign(0.0)
        self.voice_test_text_status.get_style_context().add_class("dim-label")
        editor_box.pack_start(self.voice_test_text_status, False, False, 0)
        page.pack_start(editor_frame, True, True, 0)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        refresh = Gtk.Button(label="刷新输入源状态")
        refresh.connect("clicked", lambda *_: self.refresh_voice_test_status_async())
        footer.pack_start(refresh, False, False, 0)
        self.voice_test_privacy = Gtk.Label()
        self.voice_test_privacy.set_xalign(0.0)
        self.voice_test_privacy.set_line_wrap(True)
        self.voice_test_privacy.set_hexpand(True)
        self.voice_test_privacy.get_style_context().add_class("dim-label")
        footer.pack_start(self.voice_test_privacy, True, True, 0)
        page.pack_start(footer, False, False, 0)

        buffer = self.voice_test_view.get_buffer()
        buffer.connect("changed", self._on_voice_test_buffer_changed)
        buffer.connect("mark-set", self._on_voice_test_buffer_mark_set)
        self._refresh_voice_test_model()
        self._update_voice_test_text_status()
        self._add_settings_page("test", page)

    def _refresh_voice_test_model(self) -> None:
        model = voice_test_view_model(
            self._voice_test_saved_config,
            self._voice_test_runtime_status,
            self._restart_state,
            dirty=bool(self._dirty_reasons),
        )
        color = {
            "success": "#166534",
            "warning": "#b45309",
            "error": "#b91c1c",
            "info": "#2563eb",
        }.get(str(model["level"]), "#4b5563")
        title = GLib.markup_escape_text(str(model["title"]))
        self.voice_test_status_title.set_markup(
            f"<span foreground='{color}' weight='bold'>{title}</span>"
        )
        self.voice_test_status_detail.set_text(str(model["detail"]))
        self.voice_test_config_scope.set_text("配置范围：" + str(model["scope"]))
        self.voice_test_privacy.set_text("隐私：" + str(model["privacy_note"]))

        for mode in model["modes"]:
            widgets = self.voice_test_mode_widgets.get(str(mode["id"]))
            if widgets is None:
                continue
            headline, description, usage = widgets
            mode_color = "#166534" if mode["available"] else "#6b7280"
            mode_title = GLib.markup_escape_text(str(mode["title"]))
            hotkey = GLib.markup_escape_text(str(mode["hotkey"]))
            availability = GLib.markup_escape_text(str(mode["availability"]))
            headline.set_markup(
                f"<b>{mode_title}</b>  <tt>{hotkey}</tt>  "
                f"<span foreground='{mode_color}'><small>{availability}</small></span>"
            )
            description.set_text(str(mode["description"]))
            usage.set_text(str(mode["usage"]))

    def refresh_voice_test_status_async(self) -> None:
        self._voice_test_status_sequence += 1
        sequence = self._voice_test_status_sequence
        self._voice_test_runtime_status = None
        self._refresh_voice_test_model()

        def worker() -> None:
            try:
                payload = {"ok": True, "result": collect_status()}
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": str(exc)}
            GLib.idle_add(self._apply_voice_test_status, sequence, payload)

        threading.Thread(
            target=worker,
            name="vocotype-settings-voice-test-status",
            daemon=True,
        ).start()

    def _apply_voice_test_status(
        self,
        sequence: int,
        payload: dict[str, Any],
    ) -> bool:
        if self._diagnostics_disposed or sequence != self._voice_test_status_sequence:
            return False
        if payload.get("ok") and isinstance(payload.get("result"), dict):
            self._voice_test_runtime_status = payload["result"]
            self._set_status("已刷新语音试用状态")
        else:
            self._voice_test_runtime_status = {
                "config_error": str(payload.get("error", "无法读取状态")),
                "vocotype_active": False,
            }
            self._set_status("语音试用状态检查失败", error=True)
        self._refresh_voice_test_model()
        return False

    @staticmethod
    def _voice_test_selection_text(buffer: Gtk.TextBuffer) -> str:
        bounds = buffer.get_selection_bounds()
        if len(bounds) == 2:
            start, end = bounds
        elif len(bounds) == 3 and bool(bounds[0]):
            start, end = bounds[1], bounds[2]
        else:
            return ""
        return buffer.get_text(start, end, True)

    @staticmethod
    def _voice_test_selection_length(buffer: Gtk.TextBuffer) -> int:
        return len(SettingsWindow._voice_test_selection_text(buffer))

    def _voice_test_text(self) -> str:
        return self._buffer_text(self.voice_test_view)

    def _on_voice_test_buffer_changed(self, *_args) -> None:
        if self._voice_test_last_cleared is not None and self._voice_test_text():
            self._voice_test_last_cleared = None
            self.voice_test_undo_button.hide()
        self._update_voice_test_text_status()

    def _on_voice_test_buffer_mark_set(self, *_args) -> None:
        self._update_voice_test_text_status()

    def _update_voice_test_text_status(self) -> None:
        text = self._voice_test_text()
        selection = self._voice_test_selection_text(self.voice_test_view.get_buffer())
        selected = len(selection)
        suffix = f" · 已选中 {selected} 字" if selected else ""
        self.voice_test_text_status.set_text(f"共 {len(text)} 字{suffix}")
        self.voice_test_copy_button.set_sensitive(bool(text))
        self.voice_test_clear_button.set_sensitive(bool(text))
        capture = correction_capture_view_model(
            selection,
            getattr(self, "_correction_rules", []),
            draft_present=bool(self._change_tracker.correction_draft),
        )
        self.voice_test_correction_button.set_label(str(capture["button_label"]))
        self.voice_test_correction_button.set_sensitive(bool(capture["can_continue"]))
        self.voice_test_correction_button.set_tooltip_text(str(capture["message"]))
        self.voice_test_correction_hint.set_text(str(capture["message"]))

    def stage_voice_test_correction(self) -> bool:
        selection = self._voice_test_selection_text(self.voice_test_view.get_buffer())
        model = correction_capture_view_model(
            selection,
            self._correction_rules,
            draft_present=bool(self._change_tracker.correction_draft),
        )
        if not model["can_continue"]:
            self._set_status(str(model["message"]), error=True)
            return False
        if model["requires_draft_confirmation"] and not self._confirm_discard_draft(
            "纠错"
        ):
            self._set_status("已保留原有纠错草稿")
            return False

        self._change_tracker.clear_correction_draft()
        action = str(model["action"])
        if action == "open_existing":
            index = model.get("existing_index")
            if not isinstance(index, int):
                self._set_status("已有纠错的位置无法确认", error=True)
                return False
            row = self.correction_rule_list.get_row_at_index(index)
            if row is None:
                self._set_status("纠错列表已变化，请重新选择错词", error=True)
                self._update_voice_test_text_status()
                return False
            self.correction_rule_list.unselect_all()
            self.correction_rule_list.select_row(row)
            self._show_settings_page("automation")
            self.correction_to.grab_focus()
            disabled = "；当前尚未启用个人纠错" if not self.corrections_enabled.get_active() else ""
            self._set_status(f"已打开该错词的现有纠错{disabled}")
            return True

        if action != "stage_new":
            self._set_status("无法确认纠错操作", error=True)
            return False
        source = str(model["source"])
        if len(source) > MAX_CORRECTION_LENGTH:
            self._set_status("选区超出个人纠错长度上限", error=True)
            return False
        self._selected_correction_index = None
        with self._suspend_change_tracking():
            self.correction_rule_list.unselect_all()
            self.correction_from.set_text(source)
            self.correction_to.set_text("")
            self.correction_case_sensitive.set_active(True)
            self.correction_whole_word.set_active(False)
        self.save_correction_button.set_label("添加纠错")
        self._change_tracker.mark_correction_draft()
        self._update_rule_button_states()
        self._refresh_correction_preview()
        self._update_dirty_state()
        self._show_settings_page("automation")
        self.correction_to.grab_focus()
        disabled = (
            "；添加后还需显式启用“个人纠错”"
            if not self.corrections_enabled.get_active()
            else ""
        )
        self._set_status(
            "已将选中错词带入草稿；请填写正确词、点击“添加纠错”并保存"
            + disabled
        )
        return True

    def load_voice_test_selection(self) -> None:
        sample = "这是一段用于测试选区改写和翻译的示例文字。"
        buffer = self.voice_test_view.get_buffer()
        existing = self._voice_test_text()
        end = buffer.get_end_iter()
        if existing and not existing.endswith("\n"):
            buffer.insert(end, "\n")
            end = buffer.get_end_iter()
        start_offset = end.get_offset()
        buffer.insert(end, sample)
        start = buffer.get_iter_at_offset(start_offset)
        finish = buffer.get_iter_at_offset(start_offset + len(sample))
        buffer.select_range(start, finish)
        self.voice_test_view.grab_focus()
        self._set_status("已加入并选中示例；可直接试用 Ask AI 或翻译")

    def copy_voice_test_text(self) -> None:
        text = self._voice_test_text()
        if not text:
            self._set_status("试用区还没有内容", error=True)
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(text, -1)
        self._set_status("已复制试用区全部文字")

    def clear_voice_test_text(self) -> None:
        text = self._voice_test_text()
        if not text:
            return
        self._voice_test_last_cleared = text
        self.voice_test_view.get_buffer().set_text("")
        self.voice_test_undo_button.show()
        self.voice_test_view.grab_focus()
        self._set_status("已清空临时试用区；可撤销")

    def undo_clear_voice_test_text(self) -> None:
        if self._voice_test_last_cleared is None:
            return
        if self._voice_test_text():
            self._voice_test_last_cleared = None
            self.voice_test_undo_button.hide()
            self._set_status("试用区已有新内容，为避免覆盖未恢复", error=True)
            return
        text = self._voice_test_last_cleared
        self._voice_test_last_cleared = None
        self.voice_test_view.get_buffer().set_text(text)
        self.voice_test_undo_button.hide()
        self.voice_test_view.grab_focus()
        self._set_status("已恢复刚才清空的试用文字")

    def _build_history_page(self) -> None:
        page = self._page_box()
        controls = self._grid()
        page.pack_start(controls, False, False, 0)
        self.persist_history = _switch(False)
        self.history_limit = Gtk.SpinButton.new_with_range(1, 1000, 1)
        self.history_limit.set_value(50)
        self._add_row(controls, 0, "持久保存最近语音", self.persist_history)
        self._add_row(controls, 1, "保存条数", self.history_limit)
        self.persist_history.connect(
            "notify::active",
            self._on_history_storage_setting_changed,
        )
        self.history_limit.connect(
            "value-changed",
            self._on_history_storage_setting_changed,
        )

        note = Gtk.Label(
            label=(
                "默认不落盘；启用后使用仅当前用户可读写的本地历史。"
                "搜索不会离开设置窗口。"
            )
        )
        note.set_xalign(0.0)
        note.set_line_wrap(True)
        page.pack_start(note, False, False, 0)

        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.history_search = Gtk.SearchEntry()
        self.history_search.set_placeholder_text("搜索已保存的语音…")
        self.history_search.set_hexpand(True)
        self.history_search.connect("search-changed", self._on_history_search_changed)
        search_row.pack_start(self.history_search, True, True, 0)
        self.history_count_label = Gtk.Label(label="")
        self.history_count_label.get_style_context().add_class("dim-label")
        search_row.pack_start(self.history_count_label, False, False, 0)
        page.pack_start(search_row, False, False, 0)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        refresh = Gtk.Button(label="刷新历史")
        refresh.connect("clicked", lambda *_: self.refresh_history())
        buttons.pack_start(refresh, False, False, 0)
        self.history_copy_latest_button = Gtk.Button(label="复制最近一条")
        self.history_copy_latest_button.connect(
            "clicked",
            lambda *_: self.copy_latest_history(),
        )
        buttons.pack_start(self.history_copy_latest_button, False, False, 0)
        self.history_clear_button = Gtk.Button(label="清空全部")
        self.history_clear_button.connect("clicked", lambda *_: self.clear_history())
        buttons.pack_start(self.history_clear_button, False, False, 0)
        self.history_undo_button = Gtk.Button(label="撤销删除")
        self.history_undo_button.connect(
            "clicked",
            lambda *_: self.undo_delete_history_entry(),
        )
        self.history_undo_button.set_no_show_all(True)
        self.history_undo_button.hide()
        buttons.pack_start(self.history_undo_button, False, False, 0)
        self.history_repair_button = Gtk.Button(label="修复历史权限")
        self.history_repair_button.connect(
            "clicked",
            lambda *_: self.repair_history_permissions(),
        )
        self.history_repair_button.set_no_show_all(True)
        self.history_repair_button.hide()
        buttons.pack_start(self.history_repair_button, False, False, 0)
        page.pack_start(buttons, False, False, 0)

        self.history_summary = Gtk.Label()
        self.history_summary.set_xalign(0.0)
        self.history_summary.set_line_wrap(True)
        page.pack_start(self.history_summary, False, False, 0)

        self.history_list = Gtk.ListBox()
        self.history_list.set_selection_mode(Gtk.SelectionMode.NONE)
        history_scroll = Gtk.ScrolledWindow()
        history_scroll.set_min_content_height(240)
        history_scroll.set_vexpand(True)
        history_scroll.add(self.history_list)
        page.pack_start(history_scroll, True, True, 0)

        self.history_load_more_button = Gtk.Button(label="显示更多")
        self.history_load_more_button.connect(
            "clicked",
            lambda *_: self.show_more_history(),
        )
        self.history_load_more_button.set_halign(Gtk.Align.CENTER)
        self.history_load_more_button.set_no_show_all(True)
        self.history_load_more_button.hide()
        page.pack_start(self.history_load_more_button, False, False, 0)

        self.history_privacy = Gtk.Label()
        self.history_privacy.set_xalign(0.0)
        self.history_privacy.set_line_wrap(True)
        self.history_privacy.get_style_context().add_class("dim-label")
        page.pack_start(self.history_privacy, False, False, 0)
        self._add_settings_page("history", page)

    def _build_ai_page(self) -> None:
        page = self._page_box()
        grid = self._grid()
        page.pack_start(grid, False, False, 0)
        self.slm_enabled = _switch(False)
        self.slm_provider = _combo(
            [("remote", "远程 OpenAI 兼容接口"), ("local_ephemeral", "本地临时模型")],
            "remote",
        )
        self.slm_endpoint = _entry()
        self.slm_model = _entry()
        self.slm_profile = _combo(
            [
                ("legacy", "legacy：保持当前行为"),
                ("safe", "safe：最小修改与安全校验"),
                ("chat", "chat：自然对话"),
                ("email", "email：邮件表达"),
                ("code", "code：技术文本"),
            ],
            "legacy",
        )
        self.slm_api_env = _entry()
        self.migrate_key_button = Gtk.Button(label="迁移明文密钥到安全存储")
        self.migrate_key_button.connect("clicked", lambda *_: self.migrate_api_key())
        self.slm_fallback = _switch(True)
        self.typing_assistant_enabled = _switch(False)
        self.assistant_enabled = _switch(False)
        self.ask_requires_selection = _switch(True)
        self.translation_target = _entry("English")
        rows = [
            ("启用 SLM/LLM", self.slm_enabled),
            ("提供方式", self.slm_provider),
            ("接口地址", self.slm_endpoint),
            ("模型", self.slm_model),
            ("提示词模式", self.slm_profile),
            ("API Key 环境变量", self.slm_api_env),
            ("密钥安全", self.migrate_key_button),
            ("失败时提交原始识别文本", self.slm_fallback),
            ("实体键盘纠错建议（Tab 接受，需输入框支持替换）", self.typing_assistant_enabled),
            ("启用 Ask AI / 翻译", self.assistant_enabled),
            ("Ask AI 必须先选中文字", self.ask_requires_selection),
            ("翻译目标语言", self.translation_target),
        ]
        for row, (label, widget) in enumerate(rows):
            self._add_row(grid, row, label, widget)

        glossary_label = Gtk.Label(label="SLM 术语表（每行一个术语，不改变 ASR 识别）")
        glossary_label.set_xalign(0.0)
        page.pack_start(glossary_label, False, False, 0)
        self.glossary_view = Gtk.TextView()
        self.glossary_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        glossary_scroll = Gtk.ScrolledWindow()
        glossary_scroll.set_min_content_height(105)
        glossary_scroll.add(self.glossary_view)
        page.pack_start(glossary_scroll, True, True, 0)
        self._add_settings_page("ai", page)

    def _build_automation_page(self) -> None:
        page = self._page_box()
        outer = Gtk.ScrolledWindow()
        outer.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        automation_viewport = Gtk.Viewport()
        automation_viewport.add(page)
        outer.add(automation_viewport)
        toggles = self._grid()
        page.pack_start(toggles, False, False, 0)
        self.workflows_enabled = _switch(False)
        self.voice_commands_enabled = _switch(False)
        self.corrections_enabled = _switch(False)
        self.workflow_default_profile = _combo(
            [
                ("", "跟随“AI 与提示词”页"),
                ("legacy", "legacy：保持当前行为"),
                ("safe", "safe：保守整理"),
                ("chat", "chat：日常对话"),
                ("email", "email：邮件表达"),
                ("code", "code：技术内容"),
            ],
            "",
        )
        self.workflow_default_glossary = _entry()
        self.workflow_default_glossary.set_placeholder_text(
            "可选：默认术语，用逗号分隔"
        )
        self._add_row(toggles, 0, "按应用自动切换工作流", self.workflows_enabled)
        self._add_row(toggles, 1, "确定性语音格式命令", self.voice_commands_enabled)
        self._add_row(toggles, 2, "个人纠错表", self.corrections_enabled)
        self._add_row(toggles, 3, "未匹配时的提示词", self.workflow_default_profile)
        self._add_row(toggles, 4, "工作流默认术语", self.workflow_default_glossary)

        workflow_label = Gtk.Label()
        workflow_label.set_markup("<b>应用工作流</b>")
        workflow_label.set_xalign(0.0)
        page.pack_start(workflow_label, False, False, 0)
        workflow_hint = Gtk.Label(
            label=(
                "规则按顺序匹配活动窗口摘要，只影响 Alt+2 长句润色；"
                "不读取输入框正文。"
            )
        )
        workflow_hint.set_xalign(0.0)
        workflow_hint.set_line_wrap(True)
        page.pack_start(workflow_hint, False, False, 0)

        self._workflow_rules: list[Any] = []
        self._workflow_rules_invalid_container: Any | None = None
        self._selected_workflow_index: int | None = None
        self.workflow_rule_list = Gtk.ListBox()
        self.workflow_rule_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.workflow_rule_list.connect("row-selected", self._on_workflow_rule_selected)
        workflow_scroll = Gtk.ScrolledWindow()
        workflow_scroll.set_min_content_height(135)
        workflow_scroll.add(self.workflow_rule_list)
        page.pack_start(workflow_scroll, False, False, 0)

        workflow_form = self._grid()
        self.workflow_name = _entry()
        self.workflow_name.set_placeholder_text("例如：终端")
        self.workflow_terms = _entry()
        self.workflow_terms.set_placeholder_text(
            "窗口类/标题/进程关键词，用逗号分隔"
        )
        self.workflow_profile = _combo(
            [
                ("legacy", "legacy"),
                ("safe", "safe"),
                ("chat", "chat"),
                ("email", "email"),
                ("code", "code"),
            ],
            "safe",
        )
        self.workflow_glossary = _entry()
        self.workflow_glossary.set_placeholder_text(
            "可选：本规则专用术语，用逗号分隔"
        )
        self._add_row(workflow_form, 0, "规则名称", self.workflow_name)
        self._add_row(workflow_form, 1, "匹配关键词", self.workflow_terms)
        self._add_row(workflow_form, 2, "提示词模式", self.workflow_profile)
        self._add_row(workflow_form, 3, "规则术语", self.workflow_glossary)
        page.pack_start(workflow_form, False, False, 0)

        workflow_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.save_workflow_button = Gtk.Button(label="添加工作流")
        self.save_workflow_button.connect("clicked", lambda *_: self.save_workflow_rule())
        workflow_buttons.pack_start(self.save_workflow_button, False, False, 0)
        new_workflow = Gtk.Button(label="新建/取消编辑")
        new_workflow.connect(
            "clicked", lambda *_: self.request_clear_workflow_form()
        )
        workflow_buttons.pack_start(new_workflow, False, False, 0)
        self.workflow_up_button = Gtk.Button(label="上移")
        self.workflow_up_button.connect(
            "clicked", lambda *_: self.move_workflow_rule(-1)
        )
        workflow_buttons.pack_start(self.workflow_up_button, False, False, 0)
        self.workflow_down_button = Gtk.Button(label="下移")
        self.workflow_down_button.connect(
            "clicked", lambda *_: self.move_workflow_rule(1)
        )
        workflow_buttons.pack_start(self.workflow_down_button, False, False, 0)
        self.delete_workflow_button = Gtk.Button(label="删除选中规则")
        self.delete_workflow_button.connect(
            "clicked", lambda *_: self.delete_workflow_rule()
        )
        workflow_buttons.pack_end(self.delete_workflow_button, False, False, 0)
        page.pack_start(workflow_buttons, False, False, 0)

        correction_label = Gtk.Label()
        correction_label.set_markup("<b>个人纠错规则</b>")
        correction_label.set_xalign(0.0)
        page.pack_start(correction_label, False, False, 0)
        correction_hint = Gtk.Label(
            label=(
                "只添加已经反复确认的 ASR 错词；规则按顺序应用，"
                "保存并重启 IBus 后生效。"
            )
        )
        correction_hint.set_xalign(0.0)
        correction_hint.set_line_wrap(True)
        page.pack_start(correction_hint, False, False, 0)

        self._correction_rules: list[Any] = []
        self._correction_rules_invalid_container: Any | None = None
        self._selected_correction_index: int | None = None
        self.correction_rule_list = Gtk.ListBox()
        self.correction_rule_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.correction_rule_list.connect(
            "row-selected", self._on_correction_rule_selected
        )
        correction_scroll = Gtk.ScrolledWindow()
        correction_scroll.set_min_content_height(125)
        correction_scroll.add(self.correction_rule_list)
        page.pack_start(correction_scroll, False, False, 0)

        correction_form = self._grid()
        self.correction_from = _entry()
        self.correction_from.set_placeholder_text("识别错词")
        self.correction_to = _entry()
        self.correction_to.set_placeholder_text("正确词")
        self.correction_case_sensitive = _switch(True)
        self.correction_whole_word = _switch(False)
        self._add_row(correction_form, 0, "识别错词", self.correction_from)
        self._add_row(correction_form, 1, "正确词", self.correction_to)
        self._add_row(correction_form, 2, "区分大小写", self.correction_case_sensitive)
        self._add_row(correction_form, 3, "只替换完整词", self.correction_whole_word)
        page.pack_start(correction_form, False, False, 0)

        correction_buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
        )
        self.save_correction_button = Gtk.Button(label="添加纠错")
        self.save_correction_button.connect(
            "clicked", lambda *_: self.save_correction_rule()
        )
        correction_buttons.pack_start(self.save_correction_button, False, False, 0)
        new_correction = Gtk.Button(label="新建/取消编辑")
        new_correction.connect(
            "clicked", lambda *_: self.request_clear_correction_form()
        )
        correction_buttons.pack_start(new_correction, False, False, 0)
        self.correction_up_button = Gtk.Button(label="上移")
        self.correction_up_button.connect(
            "clicked", lambda *_: self.move_correction_rule(-1)
        )
        correction_buttons.pack_start(self.correction_up_button, False, False, 0)
        self.correction_down_button = Gtk.Button(label="下移")
        self.correction_down_button.connect(
            "clicked", lambda *_: self.move_correction_rule(1)
        )
        correction_buttons.pack_start(self.correction_down_button, False, False, 0)
        self.delete_correction_button = Gtk.Button(label="删除选中纠错")
        self.delete_correction_button.connect(
            "clicked", lambda *_: self.delete_correction_rule()
        )
        correction_buttons.pack_end(self.delete_correction_button, False, False, 0)
        page.pack_start(correction_buttons, False, False, 0)

        preview_frame = Gtk.Frame(label="保存前纠错试验台（仅本地）")
        preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        preview_box.set_border_width(10)
        preview_frame.add(preview_box)
        preview_hint = Gtk.Label(
            label=(
                "输入一条临时测试句；VoCoType 会把当前表单作为候选规则，"
                "按列表顺序模拟最终替换，并检查重复、级联与顺序遮蔽。"
            )
        )
        preview_hint.set_xalign(0.0)
        preview_hint.set_line_wrap(True)
        preview_box.pack_start(preview_hint, False, False, 0)

        preview_input_label = Gtk.Label(label="测试句（临时，不会保存）")
        preview_input_label.set_xalign(0.0)
        preview_box.pack_start(preview_input_label, False, False, 0)
        self.correction_preview_input = Gtk.TextView()
        self.correction_preview_input.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.correction_preview_input.set_accepts_tab(False)
        self.correction_preview_input.get_buffer().connect(
            "changed",
            lambda *_: self._refresh_correction_preview(),
        )
        preview_input_scroll = Gtk.ScrolledWindow()
        preview_input_scroll.set_policy(
            Gtk.PolicyType.AUTOMATIC,
            Gtk.PolicyType.AUTOMATIC,
        )
        preview_input_scroll.set_min_content_height(72)
        preview_input_scroll.add(self.correction_preview_input)
        preview_box.pack_start(preview_input_scroll, False, False, 0)

        preview_output_label = Gtk.Label(label="模拟输出")
        preview_output_label.set_xalign(0.0)
        preview_box.pack_start(preview_output_label, False, False, 0)
        self.correction_preview_output = Gtk.TextView()
        self.correction_preview_output.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.correction_preview_output.set_editable(False)
        self.correction_preview_output.set_cursor_visible(False)
        preview_output_scroll = Gtk.ScrolledWindow()
        preview_output_scroll.set_policy(
            Gtk.PolicyType.AUTOMATIC,
            Gtk.PolicyType.AUTOMATIC,
        )
        preview_output_scroll.set_min_content_height(72)
        preview_output_scroll.add(self.correction_preview_output)
        preview_box.pack_start(preview_output_scroll, False, False, 0)

        self.correction_preview_summary = Gtk.Label()
        self.correction_preview_summary.set_xalign(0.0)
        self.correction_preview_summary.set_line_wrap(True)
        preview_box.pack_start(self.correction_preview_summary, False, False, 0)
        self.correction_preview_conflicts = Gtk.Label()
        self.correction_preview_conflicts.set_xalign(0.0)
        self.correction_preview_conflicts.set_line_wrap(True)
        self.correction_preview_conflicts.set_selectable(True)
        preview_box.pack_start(self.correction_preview_conflicts, False, False, 0)
        self.correction_preview_privacy = Gtk.Label()
        self.correction_preview_privacy.set_xalign(0.0)
        self.correction_preview_privacy.set_line_wrap(True)
        self.correction_preview_privacy.get_style_context().add_class("dim-label")
        preview_box.pack_start(self.correction_preview_privacy, False, False, 0)
        page.pack_start(preview_frame, False, False, 0)

        self._update_rule_button_states()
        self._refresh_correction_preview()
        self._add_settings_page("automation", outer)

    @staticmethod
    def _rule_row(title: str, subtitle: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_border_width(8)
        row.add(box)
        headline = Gtk.Label()
        headline.set_xalign(0.0)
        headline.set_markup(f"<b>{GLib.markup_escape_text(title)}</b>")
        box.pack_start(headline, False, False, 0)
        detail = Gtk.Label(label=subtitle)
        detail.set_xalign(0.0)
        detail.set_line_wrap(True)
        detail.get_style_context().add_class("dim-label")
        box.pack_start(detail, False, False, 0)
        return row

    def _refresh_workflow_rule_list(self, select_index: int | None = None) -> None:
        for child in self.workflow_rule_list.get_children():
            self.workflow_rule_list.remove(child)
        for index, rule in enumerate(self._workflow_rules):
            view = workflow_rule_view(rule, index)
            terms = "、".join(view["terms"][:4]) or "未设置匹配关键词"
            if len(view["terms"]) > 4:
                terms += f" 等 {len(view['terms'])} 项"
            profile = view["profile"] or "跟随默认"
            self.workflow_rule_list.add(
                self._rule_row(view["name"], f"匹配：{terms} · 模式：{profile}")
            )
        self.workflow_rule_list.show_all()
        if select_index is not None:
            row = self.workflow_rule_list.get_row_at_index(select_index)
            if row is not None:
                self.workflow_rule_list.select_row(row)
                return
        self.clear_workflow_form(unselect=False)

    def _on_workflow_rule_selected(self, _listbox, row) -> None:
        if self._restoring_rule_selection:
            return
        next_index = int(row.get_index()) if row is not None else None
        previous_index = self._selected_workflow_index
        if (
            not self._change_tracking_depth
            and self._change_tracker.workflow_draft
            and next_index != previous_index
        ):
            if not self._confirm_discard_draft("工作流"):
                self._restoring_rule_selection = True
                try:
                    with self._suspend_change_tracking():
                        if previous_index is None:
                            self.workflow_rule_list.unselect_all()
                        else:
                            previous_row = self.workflow_rule_list.get_row_at_index(
                                previous_index
                            )
                            if previous_row is not None:
                                self.workflow_rule_list.select_row(previous_row)
                finally:
                    self._restoring_rule_selection = False
                return
            self._change_tracker.clear_workflow_draft()
        if row is None:
            self._selected_workflow_index = None
            self._update_rule_button_states()
            self._update_dirty_state()
            return
        index = next_index
        if index is None:
            return
        if not 0 <= index < len(self._workflow_rules):
            return
        self._selected_workflow_index = index
        view = workflow_rule_view(self._workflow_rules[index], index)
        with self._suspend_change_tracking():
            self.workflow_name.set_text(view["name"])
            self.workflow_terms.set_text("，".join(view["terms"]))
            self.workflow_profile.set_active_id(
                view["profile"] if view["profile"] in WORKFLOW_PROFILES else "safe"
            )
            self.workflow_glossary.set_text("，".join(view["glossary"]))
        self.save_workflow_button.set_label("更新工作流")
        self._change_tracker.clear_workflow_draft()
        self._update_rule_button_states()
        self._update_dirty_state()

    def request_clear_workflow_form(self) -> None:
        if (
            self._change_tracker.workflow_draft
            and not self._confirm_discard_draft("工作流")
        ):
            return
        self.clear_workflow_form()

    def clear_workflow_form(self, *, unselect: bool = True) -> None:
        self._selected_workflow_index = None
        with self._suspend_change_tracking():
            if unselect:
                self.workflow_rule_list.unselect_all()
            self.workflow_name.set_text("")
            self.workflow_terms.set_text("")
            self.workflow_profile.set_active_id("safe")
            self.workflow_glossary.set_text("")
        self.save_workflow_button.set_label("添加工作流")
        self._change_tracker.clear_workflow_draft()
        self._update_rule_button_states()
        self._update_dirty_state()

    def save_workflow_rule(self) -> bool:
        index = self._selected_workflow_index
        if index is None and len(self._workflow_rules) >= MAX_WORKFLOW_RULES:
            self._set_status(f"最多支持 {MAX_WORKFLOW_RULES} 条工作流", error=True)
            return False
        name = self.workflow_name.get_text().strip()
        for other_index, raw in enumerate(self._workflow_rules):
            if other_index == index:
                continue
            if workflow_rule_view(raw, other_index)["name"].casefold() == name.casefold():
                self._set_status("工作流名称已存在", error=True)
                return False
        existing = self._workflow_rules[index] if index is not None else None
        try:
            rule = build_workflow_rule(
                existing,
                name=name,
                terms=self.workflow_terms.get_text(),
                profile=self.workflow_profile.get_active_id() or "safe",
                glossary=self.workflow_glossary.get_text(),
            )
        except ValueError as exc:
            self._set_status(f"无法保存工作流：{exc}", error=True)
            return False
        if index is None:
            self._workflow_rules.append(rule)
            index = len(self._workflow_rules) - 1
            action = "已添加"
        else:
            self._workflow_rules[index] = rule
            action = "已更新"
        self._workflow_rules_invalid_container = None
        self._change_tracker.clear_workflow_draft()
        self._refresh_workflow_rule_list(index)
        self._update_dirty_state()
        self._set_status(f"工作流{action}；点击“保存”后才会写入配置")
        return True

    def delete_workflow_rule(self) -> None:
        index = self._selected_workflow_index
        if index is None or not 0 <= index < len(self._workflow_rules):
            return
        del self._workflow_rules[index]
        self._workflow_rules_invalid_container = None
        self._refresh_workflow_rule_list()
        self._update_dirty_state()
        self._set_status("工作流已从待保存列表移除")

    def move_workflow_rule(self, delta: int) -> None:
        index = self._selected_workflow_index
        if index is None:
            return
        target = index + int(delta)
        if not 0 <= target < len(self._workflow_rules):
            return
        self._workflow_rules[index], self._workflow_rules[target] = (
            self._workflow_rules[target],
            self._workflow_rules[index],
        )
        self._workflow_rules_invalid_container = None
        self._refresh_workflow_rule_list(target)
        self._update_dirty_state()
        self._set_status("工作流优先级已调整；点击“保存”后生效")

    def _current_correction_preview_draft(self) -> dict[str, Any] | None:
        source = self.correction_from.get_text().strip()
        target = self.correction_to.get_text().strip()
        if self._selected_correction_index is None and not source and not target:
            return None
        return {
            "from": source,
            "to": target,
            "case_sensitive": self.correction_case_sensitive.get_active(),
            "whole_word": self.correction_whole_word.get_active(),
        }

    @staticmethod
    def _short_preview_term(value: Any, maximum: int = 26) -> str:
        text = " ".join(str(value or "").split())
        return text if len(text) <= maximum else text[: maximum - 1] + "…"

    def _refresh_correction_preview(self) -> None:
        if not hasattr(self, "correction_preview_input"):
            return
        model = correction_preview_view_model(
            self._buffer_text(self.correction_preview_input),
            self._correction_rules,
            draft=self._current_correction_preview_draft(),
            selected_index=self._selected_correction_index,
            corrections_enabled=self.corrections_enabled.get_active(),
        )
        self._correction_preview_model = model
        self._set_buffer_text(
            self.correction_preview_output,
            str(model["output"]),
        )

        summary_lines = [str(model["summary"])]
        steps = model.get("steps", [])
        if isinstance(steps, list) and steps:
            visible_steps = []
            for step in steps[:6]:
                visible_steps.append(
                    "第 {number} 条“{source}”→“{target}” × {count}".format(
                        number=step["rule_number"],
                        source=self._short_preview_term(step["source"]),
                        target=self._short_preview_term(step["target"]),
                        count=step["replacement_count"],
                    )
                )
            trace = "；".join(visible_steps)
            if len(steps) > len(visible_steps):
                trace += f"；另有 {len(steps) - len(visible_steps)} 条命中"
            summary_lines.append("执行轨迹：" + trace)
        summary_lines.append(str(model["runtime_note"]))
        self.correction_preview_summary.set_text("\n".join(summary_lines))

        conflicts = model.get("conflicts", [])
        focus_conflicts = model.get("focus_conflicts", [])
        ordered: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for item in list(focus_conflicts) + list(conflicts):
            key = (item.get("code"), tuple(item.get("rule_indexes", ())))
            if key in seen:
                continue
            seen.add(key)
            ordered.append(item)
        conflict_lines = [str(model["conflict_summary"])]
        symbols = {"conflict": "●", "warning": "▲", "info": "•"}
        for item in ordered[:5]:
            symbol = symbols.get(str(item.get("level", "info")), "•")
            conflict_lines.append(
                f"{symbol} {item.get('title', '顺序风险')}：{item.get('detail', '')}"
            )
        remaining = int(model.get("conflict_count", 0)) - min(
            len(ordered),
            5,
        )
        if remaining > 0:
            conflict_lines.append(f"… 另有 {remaining} 项；可逐条选择规则查看相关风险。")
        self.correction_preview_conflicts.set_text("\n".join(conflict_lines))
        self.correction_preview_privacy.set_text(str(model["privacy_note"]))

    def _refresh_correction_rule_list(self, select_index: int | None = None) -> None:
        for child in self.correction_rule_list.get_children():
            self.correction_rule_list.remove(child)
        analysis = analyze_correction_conflicts(self._correction_rules)
        risk_counts: dict[int, int] = {}
        for conflict in analysis["conflicts"]:
            for index in conflict["rule_indexes"]:
                risk_counts[index] = risk_counts.get(index, 0) + 1
        ignored = set(analysis["ignored_rule_indexes"])
        for index, rule in enumerate(self._correction_rules):
            view = correction_rule_view(rule)
            source = view["source"] or f"无效纠错 {index + 1}"
            target = view["target"] or "未设置正确词"
            options = []
            if not view["case_sensitive"]:
                options.append("不区分大小写")
            if view["whole_word"]:
                options.append("完整词")
            if index in ignored:
                options.append("运行时会忽略")
            elif risk_counts.get(index):
                options.append(f"⚠ {risk_counts[index]} 项顺序风险")
            suffix = f" · {', '.join(options)}" if options else ""
            self.correction_rule_list.add(
                self._rule_row(source, f"替换为：{target}{suffix}")
            )
        self.correction_rule_list.show_all()
        if select_index is not None:
            row = self.correction_rule_list.get_row_at_index(select_index)
            if row is not None:
                self.correction_rule_list.select_row(row)
                self._refresh_correction_preview()
                self._update_voice_test_text_status()
                return
        self.clear_correction_form(unselect=False)
        self._refresh_correction_preview()
        self._update_voice_test_text_status()

    def _on_correction_rule_selected(self, _listbox, row) -> None:
        if self._restoring_rule_selection:
            return
        next_index = int(row.get_index()) if row is not None else None
        previous_index = self._selected_correction_index
        if (
            not self._change_tracking_depth
            and self._change_tracker.correction_draft
            and next_index != previous_index
        ):
            if not self._confirm_discard_draft("纠错"):
                self._restoring_rule_selection = True
                try:
                    with self._suspend_change_tracking():
                        if previous_index is None:
                            self.correction_rule_list.unselect_all()
                        else:
                            previous_row = self.correction_rule_list.get_row_at_index(
                                previous_index
                            )
                            if previous_row is not None:
                                self.correction_rule_list.select_row(previous_row)
                finally:
                    self._restoring_rule_selection = False
                return
            self._change_tracker.clear_correction_draft()
        if row is None:
            self._selected_correction_index = None
            self._update_rule_button_states()
            self._refresh_correction_preview()
            self._update_dirty_state()
            return
        index = next_index
        if index is None:
            return
        if not 0 <= index < len(self._correction_rules):
            return
        self._selected_correction_index = index
        view = correction_rule_view(self._correction_rules[index])
        with self._suspend_change_tracking():
            self.correction_from.set_text(view["source"])
            self.correction_to.set_text(view["target"])
            self.correction_case_sensitive.set_active(view["case_sensitive"])
            self.correction_whole_word.set_active(view["whole_word"])
        self.save_correction_button.set_label("更新纠错")
        self._change_tracker.clear_correction_draft()
        self._update_rule_button_states()
        self._refresh_correction_preview()
        self._update_dirty_state()

    def request_clear_correction_form(self) -> None:
        if (
            self._change_tracker.correction_draft
            and not self._confirm_discard_draft("纠错")
        ):
            return
        self.clear_correction_form()

    def clear_correction_form(self, *, unselect: bool = True) -> None:
        self._selected_correction_index = None
        with self._suspend_change_tracking():
            if unselect:
                self.correction_rule_list.unselect_all()
            self.correction_from.set_text("")
            self.correction_to.set_text("")
            self.correction_case_sensitive.set_active(True)
            self.correction_whole_word.set_active(False)
        self.save_correction_button.set_label("添加纠错")
        self._change_tracker.clear_correction_draft()
        self._update_rule_button_states()
        self._refresh_correction_preview()
        self._update_dirty_state()

    def save_correction_rule(self) -> bool:
        index = self._selected_correction_index
        if index is None and len(self._correction_rules) >= MAX_CORRECTION_RULES:
            self._set_status(f"最多支持 {MAX_CORRECTION_RULES} 条纠错", error=True)
            return False
        source = self.correction_from.get_text().strip()
        for other_index, raw in enumerate(self._correction_rules):
            if other_index == index:
                continue
            if correction_rule_view(raw)["source"] == source:
                self._set_status("这个识别错词已存在", error=True)
                return False
        existing = self._correction_rules[index] if index is not None else None
        try:
            rule = build_correction_rule(
                existing,
                source=source,
                target=self.correction_to.get_text(),
                case_sensitive=self.correction_case_sensitive.get_active(),
                whole_word=self.correction_whole_word.get_active(),
            )
        except ValueError as exc:
            self._set_status(f"无法保存纠错：{exc}", error=True)
            return False
        if index is None:
            self._correction_rules.append(rule)
            index = len(self._correction_rules) - 1
            action = "已添加"
        else:
            self._correction_rules[index] = rule
            action = "已更新"
        self._correction_rules_invalid_container = None
        self._change_tracker.clear_correction_draft()
        self._refresh_correction_rule_list(index)
        self._update_dirty_state()
        self._set_status(f"纠错{action}；点击“保存”后才会写入配置")
        return True

    def delete_correction_rule(self) -> None:
        index = self._selected_correction_index
        if index is None or not 0 <= index < len(self._correction_rules):
            return
        del self._correction_rules[index]
        self._correction_rules_invalid_container = None
        self._refresh_correction_rule_list()
        self._update_dirty_state()
        self._set_status("纠错已从待保存列表移除")

    def move_correction_rule(self, delta: int) -> None:
        index = self._selected_correction_index
        if index is None:
            return
        target = index + int(delta)
        if not 0 <= target < len(self._correction_rules):
            return
        self._correction_rules[index], self._correction_rules[target] = (
            self._correction_rules[target],
            self._correction_rules[index],
        )
        self._correction_rules_invalid_container = None
        self._refresh_correction_rule_list(target)
        self._update_dirty_state()
        self._set_status("纠错顺序已调整；点击“保存”后生效")

    def _update_rule_button_states(self) -> None:
        workflow = self._selected_workflow_index
        self.delete_workflow_button.set_sensitive(workflow is not None)
        self.workflow_up_button.set_sensitive(workflow is not None and workflow > 0)
        self.workflow_down_button.set_sensitive(
            workflow is not None and workflow < len(self._workflow_rules) - 1
        )
        correction = self._selected_correction_index
        self.delete_correction_button.set_sensitive(correction is not None)
        self.correction_up_button.set_sensitive(correction is not None and correction > 0)
        self.correction_down_button.set_sensitive(
            correction is not None and correction < len(self._correction_rules) - 1
        )

    def _apply_pending_rule_drafts(self) -> bool:
        if self._change_tracker.workflow_draft and not self.save_workflow_rule():
            self._show_settings_page("automation")
            return False
        if self._change_tracker.correction_draft and not self.save_correction_rule():
            self._show_settings_page("automation")
            return False
        return True

    def _build_diagnostics_page(self) -> None:
        page = self._page_box()
        buttons = Gtk.FlowBox()
        buttons.set_selection_mode(Gtk.SelectionMode.NONE)
        buttons.set_row_spacing(8)
        buttons.set_column_spacing(8)
        buttons.set_min_children_per_line(2)
        buttons.set_max_children_per_line(4)
        page.pack_start(buttons, False, False, 0)
        refresh = Gtk.Button(label="刷新诊断")
        refresh.connect("clicked", lambda *_: self.refresh_diagnostics())
        buttons.add(refresh)
        doctor_button = Gtk.Button(label="完整环境检查")
        doctor_button.connect("clicked", lambda *_: self._run_async_diagnostic("环境检查", doctor))
        buttons.add(doctor_button)
        microphone_button = Gtk.Button(label="测试麦克风信号")
        microphone_button.connect(
            "clicked",
            lambda *_: self._run_async_diagnostic(
                "麦克风信号测试",
                probe_microphone,
                status_message="请现在对麦克风说一句话（测试约 0.8 秒）…",
            ),
        )
        buttons.add(microphone_button)
        asr_button = Gtk.Button(label="查看 ASR 能力")
        asr_button.connect(
            "clicked",
            lambda *_: self._run_async_diagnostic("ASR 能力", collect_asr_status),
        )
        buttons.add(asr_button)
        benchmark_asr_button = Gtk.Button(label="基准 ASR 模型")
        benchmark_asr_button.connect("clicked", lambda *_: self.choose_asr_benchmark_audio())
        buttons.add(benchmark_asr_button)
        live_asr_button = Gtk.Button(label="录制准确率样本（不保留）")
        live_asr_button.connect(
            "clicked",
            lambda *_: self.record_asr_accuracy_sample(),
        )
        buttons.add(live_asr_button)
        clear_asr_study_button = Gtk.Button(label="清空本次准确率研究")
        clear_asr_study_button.connect(
            "clicked",
            lambda *_: self.clear_asr_accuracy_study(),
        )
        buttons.add(clear_asr_study_button)
        benchmark_button = Gtk.Button(label="测试 Overlay IPC")
        benchmark_button.connect(
            "clicked",
            lambda *_: self._run_async_diagnostic(
                "Overlay IPC 基准",
                lambda: benchmark_ipc(200),
            ),
        )
        buttons.add(benchmark_button)
        performance_button = Gtk.Button(label="查看语音延迟")
        performance_button.connect(
            "clicked",
            lambda *_: self._run_async_diagnostic(
                "语音体验验收",
                collect_performance,
                formatter=format_performance_report,
            ),
        )
        buttons.add(performance_button)
        install_button = Gtk.Button(label="验证安装完整性")
        install_button.connect(
            "clicked",
            lambda *_: self._run_async_diagnostic("安装完整性", inspect_installation),
        )
        buttons.add(install_button)
        plan_button = Gtk.Button(label="预览升级计划")
        plan_button.connect(
            "clicked",
            lambda *_: self._run_async_diagnostic("升级计划", upgrade_plan),
        )
        buttons.add(plan_button)
        restart = Gtk.Button(label="重载 IBus（故障恢复）")
        restart.connect("clicked", lambda *_: self.restart_ibus())
        buttons.add(restart)
        config_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        export_button = Gtk.Button(label="导出配置（不含密钥）")
        export_button.connect("clicked", lambda *_: self.export_config_dialog())
        config_buttons.pack_start(export_button, False, False, 0)
        import_button = Gtk.Button(label="预览并导入配置")
        import_button.connect("clicked", lambda *_: self.import_config_dialog())
        config_buttons.pack_start(import_button, False, False, 0)
        self.support_report_button = Gtk.Button(label="复制安全支持摘要")
        self.support_report_button.set_tooltip_text(
            "只复制版本、状态和匿名化检查结果，不打开麦克风"
        )
        self.support_report_button.connect(
            "clicked",
            lambda *_: self.copy_support_report_async(),
        )
        config_buttons.pack_start(self.support_report_button, False, False, 0)
        page.pack_start(config_buttons, False, False, 0)
        scroll = Gtk.ScrolledWindow()
        scroll.set_hexpand(True)
        scroll.set_vexpand(True)
        self.diagnostics_content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
        )
        self.diagnostics_content.set_border_width(8)
        self.diagnostics_summary = Gtk.Label()
        self.diagnostics_summary.set_xalign(0.0)
        self.diagnostics_summary.set_line_wrap(True)
        self.diagnostics_content.pack_start(
            self.diagnostics_summary,
            False,
            False,
            0,
        )
        self.diagnostics_list = Gtk.ListBox()
        self.diagnostics_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.diagnostics_content.pack_start(self.diagnostics_list, False, False, 0)
        self.diagnostics_next_steps = Gtk.Label()
        self.diagnostics_next_steps.set_xalign(0.0)
        self.diagnostics_next_steps.set_line_wrap(True)
        self.diagnostics_content.pack_start(
            self.diagnostics_next_steps,
            False,
            False,
            0,
        )
        self.diagnostics_privacy = Gtk.Label()
        self.diagnostics_privacy.set_xalign(0.0)
        self.diagnostics_privacy.set_line_wrap(True)
        self.diagnostics_privacy.get_style_context().add_class("dim-label")
        self.diagnostics_content.pack_start(
            self.diagnostics_privacy,
            False,
            False,
            0,
        )
        diagnostics_viewport = Gtk.Viewport()
        diagnostics_viewport.add(self.diagnostics_content)
        scroll.add(diagnostics_viewport)
        page.pack_start(scroll, True, True, 0)
        self._add_settings_page("diagnostics", page)

    def copy_support_report_async(self) -> None:
        """Copy an allow-listed report; collection is read-only and off-thread."""
        self._support_report_sequence += 1
        sequence = self._support_report_sequence
        self.support_report_button.set_sensitive(False)
        self.support_report_button.set_label("正在生成…")
        self._set_status("正在生成隐私安全的支持摘要…")
        config_path = str(self.store.path)
        saved_config = copy.deepcopy(self._voice_test_saved_config)
        dirty = bool(self._dirty_reasons)
        generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        def worker() -> None:
            try:
                model = support_report_view_model(
                    collect_readiness(config_path),
                    runtime_diagnostics(config_path),
                    saved_config,
                    application_version=__version__,
                    dirty=dirty,
                    generated_at=generated_at,
                )
                payload = {"ok": True, "model": model}
            except Exception:  # noqa: BLE001
                # Raw exception text may contain a private path or device name.
                payload = {"ok": False}
            GLib.idle_add(self._apply_support_report, sequence, payload)

        threading.Thread(
            target=worker,
            name="vocotype-settings-support-report",
            daemon=True,
        ).start()

    def _apply_support_report(
        self,
        sequence: int,
        payload: dict[str, Any],
    ) -> bool:
        if self._diagnostics_disposed or sequence != self._support_report_sequence:
            return False
        self.support_report_button.set_sensitive(True)
        self.support_report_button.set_label("复制安全支持摘要")
        model = payload.get("model")
        if not payload.get("ok") or not isinstance(model, dict):
            self._set_status("无法生成支持摘要；请先刷新诊断后重试", error=True)
            return False
        report = str(model.get("text", "") or "")
        if not report:
            self._set_status("支持摘要为空，未写入剪贴板", error=True)
            return False
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(report, -1)
        self._last_support_report_text = report
        self._set_status(str(model.get("summary", "已复制安全支持摘要")))
        return False

    def _render_diagnostics_model(self, model: dict[str, Any]) -> None:
        """Render a bounded diagnostics model without exposing raw JSON."""
        status = str(model.get("status", "attention") or "attention")
        title = GLib.markup_escape_text(str(model.get("title", "VoCoType 诊断")))
        summary = GLib.markup_escape_text(str(model.get("summary", "")))
        color = {
            "healthy": "#166534",
            "ok": "#166534",
            "attention": "#b45309",
            "error": "#b91c1c",
            "loading": "#2563eb",
        }.get(status, "#4b5563")
        self.diagnostics_summary.set_markup(
            f"<span size='large' weight='bold'>{title}</span>\n"
            f"<span foreground='{color}'>{summary}</span>"
        )

        for child in self.diagnostics_list.get_children():
            self.diagnostics_list.remove(child)
        card_style = {
            "ok": ("●", "#166534"),
            "info": ("●", "#2563eb"),
            "warn": ("▲", "#b45309"),
            "error": ("●", "#b91c1c"),
        }
        cards = model.get("cards", [])
        for card in cards if isinstance(cards, list) else []:
            if not isinstance(card, dict):
                continue
            level = str(card.get("level", "info"))
            symbol, card_color = card_style.get(level, card_style["info"])
            row = Gtk.ListBoxRow()
            row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            row_box.set_border_width(10)
            row.add(row_box)
            headline = Gtk.Label()
            headline.set_xalign(0.0)
            headline.set_line_wrap(True)
            card_title = GLib.markup_escape_text(str(card.get("title", "诊断项")))
            card_state = GLib.markup_escape_text(str(card.get("state", "")))
            headline.set_markup(
                f"<span foreground='{card_color}' weight='bold'>{symbol}</span>  "
                f"<b>{card_title}</b>  "
                f"<span foreground='{card_color}'>{card_state}</span>"
            )
            row_box.pack_start(headline, False, False, 0)
            card_summary = Gtk.Label(label=str(card.get("summary", "")))
            card_summary.set_xalign(0.0)
            card_summary.set_line_wrap(True)
            row_box.pack_start(card_summary, False, False, 0)
            detail_text = str(card.get("detail", "") or "")
            if detail_text:
                detail = Gtk.Label(label=detail_text)
                detail.set_xalign(0.0)
                detail.set_line_wrap(True)
                detail.set_selectable(True)
                detail.get_style_context().add_class("dim-label")
                row_box.pack_start(detail, False, False, 0)
            self.diagnostics_list.add(row)

        next_steps = model.get("next_steps", [])
        if isinstance(next_steps, list) and next_steps:
            lines = [
                f"{index}. {step}"
                for index, step in enumerate(next_steps, start=1)
            ]
            self.diagnostics_next_steps.set_markup(
                "<b>建议下一步</b>\n"
                + GLib.markup_escape_text("\n".join(lines))
            )
            self.diagnostics_next_steps.show()
        else:
            self.diagnostics_next_steps.set_text("")
            self.diagnostics_next_steps.hide()
        privacy = str(model.get("privacy_note", "") or "")
        self.diagnostics_privacy.set_text(f"隐私说明：{privacy}" if privacy else "")
        self.diagnostics_privacy.set_visible(bool(privacy))
        self.diagnostics_content.show_all()
        if not next_steps:
            self.diagnostics_next_steps.hide()
        if not privacy:
            self.diagnostics_privacy.hide()

    @staticmethod
    def _buffer_text(view: Gtk.TextView) -> str:
        buffer = view.get_buffer()
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)

    @staticmethod
    def _set_buffer_text(view: Gtk.TextView, text: str) -> None:
        view.get_buffer().set_text(str(text or ""))

    def collect_patch(self) -> dict[str, Any]:
        glossary = [
            line.strip()
            for line in self._buffer_text(self.glossary_view).splitlines()
            if line.strip()
        ]
        workflow_glossary = split_terms(
            self.workflow_default_glossary.get_text(),
            label="工作流默认术语",
            maximum=MAX_WORKFLOW_GLOSSARY,
            maximum_length=MAX_GLOSSARY_TERM_LENGTH,
        )
        workflow_rules = (
            copy.deepcopy(self._workflow_rules_invalid_container)
            if self._workflow_rules_invalid_container is not None
            else copy.deepcopy(self._workflow_rules)
        )
        correction_rules = (
            copy.deepcopy(self._correction_rules_invalid_container)
            if self._correction_rules_invalid_container is not None
            else copy.deepcopy(self._correction_rules)
        )
        typing_widget = getattr(self, "typing_assistant_enabled", None)
        typing_enabled = bool(
            typing_widget is not None and typing_widget.get_active()
        )
        return {
            "hotkeys": {
                "ibus_normal_toggle": self.hotkey_normal.get_text().strip(),
                "ibus_long_toggle": self.hotkey_long.get_text().strip(),
                "ibus_submit_toggle": self.hotkey_submit.get_text().strip(),
                "ibus_ask_toggle": self.hotkey_ask.get_text().strip(),
                "ibus_translate_toggle": self.hotkey_translate.get_text().strip(),
            },
            "ui": {
                "external_status": self.external_status.get_active(),
                "status_style": self.status_style.get_active_id() or "auto",
            },
            "vad": {
                "auto_stop_enabled": self.auto_stop_enabled.get_active(),
                "auto_stop_silence_ms": int(self.auto_stop_silence.get_value()),
            },
            "output": {
                "persist_history": self.persist_history.get_active(),
                "persistent_history_limit": int(self.history_limit.get_value()),
            },
            "slm": {
                "enabled": self.slm_enabled.get_active(),
                "provider": self.slm_provider.get_active_id() or "remote",
                "endpoint": self.slm_endpoint.get_text().strip(),
                "model": self.slm_model.get_text().strip(),
                "prompt_profile": self.slm_profile.get_active_id() or "legacy",
                "api_key_env": self.slm_api_env.get_text().strip(),
                "fallback_to_original": self.slm_fallback.get_active(),
                "glossary": glossary,
            },
            "assistant": {
                "enabled": self.assistant_enabled.get_active(),
                "ask_requires_selection": self.ask_requires_selection.get_active(),
                "translation_target": self.translation_target.get_text().strip(),
            },
            "typing_assistant": {
                "enabled": typing_enabled,
                "mode": "suggest",
            },
            "workflows": {
                "enabled": self.workflows_enabled.get_active(),
                "default_profile": self.workflow_default_profile.get_active_id() or "",
                "glossary": workflow_glossary,
                "rules": workflow_rules,
            },
            "voice_commands": {"enabled": self.voice_commands_enabled.get_active()},
            "corrections": {
                "enabled": self.corrections_enabled.get_active(),
                "rules": correction_rules,
            },
        }

    def reload(self) -> None:
        try:
            overrides = self.store.load_overrides()
            config = _merge_dict(DEFAULT_CONFIG, overrides)
        except Exception as exc:
            self._set_status(f"读取配置失败：{exc}", error=True)
            return
        try:
            with self._suspend_change_tracking():
                self._apply_loaded_config(overrides, config)
            state = self._current_editor_state()
        except Exception as exc:
            self._set_status(f"配置无法显示：{exc}", error=True)
            self._update_dirty_state()
            return
        self._change_tracker.reset(state)
        try:
            self._loaded_file_revisions = self._settings_file_revisions()
        except OSError as exc:
            self._loaded_file_revisions = None
            self._set_status(f"无法记录配置版本：{exc}", error=True)
            self._update_dirty_state()
            return
        self._update_dirty_state()
        self._refresh_apply_state(force_show=True)
        self._set_status("已加载当前配置")
        self.refresh_history()
        self.refresh_diagnostics()
        self.refresh_readiness_async()
        self.refresh_voice_test_status_async()

    def _apply_loaded_config(
        self,
        overrides: dict[str, Any],
        config: dict[str, Any],
    ) -> None:
        self._voice_test_saved_config = copy.deepcopy(config)
        hotkeys = config["hotkeys"]
        ui = config["ui"]
        vad = config["vad"]
        slm = config["slm"]
        assistant = config["assistant"]
        typing_assistant = config["typing_assistant"]
        output = config["output"]
        workflows = config["workflows"]
        corrections = config["corrections"]
        self.external_status.set_active(bool(ui.get("external_status", True)))
        self.status_style.set_active_id(str(ui.get("status_style", "auto")))
        self.auto_stop_enabled.set_active(bool(vad.get("auto_stop_enabled", False)))
        try:
            self.auto_stop_silence.set_value(
                float(vad.get("auto_stop_silence_ms", 900))
            )
        except (TypeError, ValueError):
            self.auto_stop_silence.set_value(900)
        self.hotkey_normal.set_text(str(hotkeys.get("ibus_normal_toggle", "Alt+1")))
        self.hotkey_long.set_text(str(hotkeys.get("ibus_long_toggle", "Alt+2")))
        self.hotkey_submit.set_text(str(hotkeys.get("ibus_submit_toggle", "Alt+3")))
        self.hotkey_ask.set_text(str(hotkeys.get("ibus_ask_toggle", "Alt+4")))
        self.hotkey_translate.set_text(str(hotkeys.get("ibus_translate_toggle", "Alt+5")))
        self.slm_enabled.set_active(bool(slm.get("enabled", False)))
        provider = str(slm.get("provider", "remote")).lower()
        self.slm_provider.set_active_id("local_ephemeral" if provider != "remote" else "remote")
        self.slm_endpoint.set_text(str(slm.get("endpoint", "")))
        self.slm_model.set_text(str(slm.get("model", "")))
        self.slm_profile.set_active_id(str(slm.get("prompt_profile", "legacy")))
        self.slm_api_env.set_text(str(slm.get("api_key_env", "VOCOTYPE_SLM_API_KEY")))
        raw_slm = overrides.get("slm", {}) if isinstance(overrides, dict) else {}
        self.migrate_key_button.set_sensitive(
            bool(isinstance(raw_slm, dict) and str(raw_slm.get("api_key", "")).strip())
        )
        self.slm_fallback.set_active(bool(slm.get("fallback_to_original", True)))
        self.typing_assistant_enabled.set_active(
            bool(typing_assistant.get("enabled", False))
        )
        glossary_lines = []
        for item in slm.get("glossary", []):
            if isinstance(item, dict):
                item = item.get("term", item.get("surface", item.get("text", "")))
            value = str(item or "").strip()
            if value:
                glossary_lines.append(value)
        self._set_buffer_text(self.glossary_view, "\n".join(glossary_lines))
        self.assistant_enabled.set_active(bool(assistant.get("enabled", False)))
        self.ask_requires_selection.set_active(bool(assistant.get("ask_requires_selection", True)))
        self.translation_target.set_text(str(assistant.get("translation_target", "English")))
        self.workflows_enabled.set_active(bool(workflows.get("enabled", False)))
        default_profile = str(workflows.get("default_profile", "") or "").lower()
        self.workflow_default_profile.set_active_id(
            default_profile if default_profile in WORKFLOW_PROFILES else ""
        )
        default_glossary = workflow_rule_view(
            {"glossary": workflows.get("glossary", [])}
        )["glossary"]
        self.workflow_default_glossary.set_text("，".join(default_glossary))
        self.voice_commands_enabled.set_active(bool(config["voice_commands"].get("enabled", False)))
        self.corrections_enabled.set_active(bool(corrections.get("enabled", False)))
        raw_workflow_rules = workflows.get("rules", [])
        self._workflow_rules_invalid_container = (
            copy.deepcopy(raw_workflow_rules)
            if not isinstance(raw_workflow_rules, list)
            else None
        )
        self._workflow_rules = (
            copy.deepcopy(raw_workflow_rules)
            if isinstance(raw_workflow_rules, list)
            else []
        )
        self._refresh_workflow_rule_list()
        raw_correction_rules = corrections.get("rules", [])
        self._correction_rules_invalid_container = (
            copy.deepcopy(raw_correction_rules)
            if not isinstance(raw_correction_rules, list)
            else None
        )
        self._correction_rules = (
            copy.deepcopy(raw_correction_rules)
            if isinstance(raw_correction_rules, list)
            else []
        )
        self._refresh_correction_rule_list()
        audio = load_audio_settings()
        self._populate_audio_devices(audio.device_name)
        self.audio_sample_rate.set_text(str(audio.sample_rate))
        self.persist_history.set_active(bool(output.get("persist_history", False)))
        try:
            self.history_limit.set_value(float(output.get("persistent_history_limit", 50)))
        except (TypeError, ValueError):
            self.history_limit.set_value(50)

    def _populate_audio_devices(self, selected: str | None = None) -> None:
        configured = str(selected or "").strip()
        if selected is None:
            try:
                configured = load_audio_settings().device_name
            except Exception:
                configured = ""
        self.audio_device.remove_all()
        self.audio_device.append("", "系统默认麦克风")
        devices = list_input_devices()
        self._input_devices_snapshot = copy.deepcopy(devices)
        valid_names: set[str] = set()
        for device in devices:
            if "error" in device:
                continue
            name = str(device.get("name", "")).strip()
            if not name or name in valid_names:
                continue
            valid_names.add(name)
            suffix = "（系统默认）" if device.get("is_default") else ""
            self.audio_device.append(name, f"{name}{suffix}")
        if configured and configured not in valid_names:
            self.audio_device.append(configured, f"{configured}（当前配置但暂不可用）")
        self.audio_device.set_active_id(configured if configured else "")
        if hasattr(self, "audio_device_status"):
            self._render_audio_device_availability()

    def _render_audio_device_availability(self) -> None:
        if not hasattr(self, "audio_device_status"):
            return
        model = audio_device_availability_view_model(
            self.audio_device.get_active_id() or "",
            getattr(self, "_input_devices_snapshot", []),
        )
        self._audio_device_availability_model = model
        color = {
            "ok": "#166534",
            "warning": "#b45309",
            "error": "#b91c1c",
        }.get(str(model.get("level", "warning")), "#4b5563")
        message = GLib.markup_escape_text(str(model.get("message", "")))
        self.audio_device_status.set_markup(
            f"<span foreground='{color}'>{message}</span>"
        )

    def _history_path_from_config(self) -> str:
        try:
            output = self.store.load_effective().get("output", {})
            return str(output.get("history_file", DEFAULT_HISTORY_PATH) or DEFAULT_HISTORY_PATH)
        except Exception:
            return DEFAULT_HISTORY_PATH

    def _on_history_storage_setting_changed(self, *_args) -> None:
        if self._change_tracking_depth:
            return
        self._history_visible_limit = 50
        self.refresh_history()

    def _on_history_search_changed(self, *_args) -> None:
        self._history_visible_limit = 50
        self._render_history_center()

    def refresh_history(self) -> None:
        path = self._history_path_from_config()
        self._history_read_result = inspect_persisted_history(
            path,
            int(self.history_limit.get_value()),
        )
        self._history_entries_by_id = {
            entry.entry_id: entry for entry in self._history_read_result.entries
        }
        self._render_history_center()

    def _render_history_center(self) -> None:
        model = history_center_view_model(
            self._history_read_result,
            enabled=self.persist_history.get_active(),
            query=self.history_search.get_text(),
            visible_limit=self._history_visible_limit,
        )
        status = str(model.get("status", "empty"))
        color = {
            "ready": "#166534",
            "empty": "#4b5563",
            "no_matches": "#4b5563",
            "disabled": "#4b5563",
            "attention": "#b45309",
            "error": "#b91c1c",
        }.get(status, "#4b5563")
        summary = GLib.markup_escape_text(str(model.get("summary", "")))
        detail = GLib.markup_escape_text(str(model.get("detail", "")))
        self.history_summary.set_markup(
            f"<span foreground='{color}' weight='bold'>{summary}</span>\n{detail}"
        )
        self.history_count_label.set_text(
            f"{int(model.get('total_count', 0) or 0)} 条"
        )

        for child in self.history_list.get_children():
            self.history_list.remove(child)
        entries = model.get("entries", [])
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict):
                continue
            entry_id = str(item.get("id", ""))
            row = Gtk.ListBoxRow()
            row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            row_box.set_border_width(10)
            row.add(row_box)

            meta = Gtk.Label()
            meta.set_xalign(0.0)
            time_label = GLib.markup_escape_text(str(item.get("time_label", "")))
            mode_label = GLib.markup_escape_text(str(item.get("mode_label", "")))
            character_count = int(item.get("character_count", 0) or 0)
            meta.set_markup(
                f"<b>{time_label}</b>  <span foreground='#6b7280'>"
                f"{mode_label} · {character_count} 字</span>"
            )
            row_box.pack_start(meta, False, False, 0)

            content = Gtk.Label(label=str(item.get("text", "")))
            content.set_xalign(0.0)
            content.set_line_wrap(True)
            content.set_selectable(True)
            row_box.pack_start(content, False, False, 0)
            if item.get("truncated"):
                truncated = Gtk.Label(label="卡片只显示前 4000 字；复制会使用完整内容。")
                truncated.set_xalign(0.0)
                truncated.get_style_context().add_class("dim-label")
                row_box.pack_start(truncated, False, False, 0)

            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            actions.set_halign(Gtk.Align.END)
            copy_button = Gtk.Button(label="复制")
            copy_button.connect(
                "clicked",
                lambda _button, selected_id=entry_id: self.copy_history_entry(
                    selected_id
                ),
            )
            actions.pack_start(copy_button, False, False, 0)
            delete_button = Gtk.Button(label="删除")
            delete_button.get_style_context().add_class("destructive-action")
            delete_button.connect(
                "clicked",
                lambda _button, selected_id=entry_id: self.delete_history_entry(
                    selected_id
                ),
            )
            actions.pack_start(delete_button, False, False, 0)
            row_box.pack_start(actions, False, False, 0)
            self.history_list.add(row)

        next_steps = model.get("next_steps", [])
        privacy = str(model.get("privacy_note", "") or "")
        if isinstance(next_steps, list) and next_steps:
            privacy = privacy + "\n建议：" + "；".join(str(item) for item in next_steps)
        self.history_privacy.set_text(privacy)

        enabled = self.persist_history.get_active()
        total = int(model.get("total_count", 0) or 0)
        has_error = bool(self._history_read_result.error)
        self.history_search.set_sensitive(enabled and not has_error and total > 0)
        self.history_copy_latest_button.set_sensitive(
            enabled and not has_error and total > 0
        )
        self.history_clear_button.set_sensitive(not has_error and total > 0)
        self.history_load_more_button.set_visible(bool(model.get("has_more", False)))
        self.history_undo_button.set_visible(self._history_last_deleted is not None)
        self.history_repair_button.set_visible(
            self._history_read_result.error == "permissions_too_open"
        )
        self.history_list.show_all()

    def show_more_history(self) -> None:
        self._history_visible_limit = min(1000, self._history_visible_limit + 50)
        self._render_history_center()

    def copy_history_entry(self, entry_id: str) -> None:
        entry = self._history_entries_by_id.get(str(entry_id or ""))
        if entry is None:
            self._set_status("这条历史已不存在，请刷新", error=True)
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(entry.text, -1)
        self._set_status("已复制这条语音历史")

    @staticmethod
    def _history_operation_error(exc: Exception) -> str:
        code = str(getattr(exc, "code", "") or "")
        return f"历史存储错误：{code}" if code else "历史存储操作失败"

    def copy_latest_history(self) -> None:
        self.refresh_history()
        if not self._history_read_result.entries:
            self._set_status("没有可复制的已保存语音历史", error=True)
            return
        self.copy_history_entry(self._history_read_result.entries[-1].entry_id)

    def delete_history_entry(self, entry_id: str) -> None:
        entry = self._history_entries_by_id.get(str(entry_id or ""))
        if entry is None:
            self._set_status("这条历史已不存在，请刷新", error=True)
            return
        try:
            deleted = delete_persisted_history_entry(
                entry.entry_id,
                self._history_path_from_config(),
            )
        except Exception as exc:
            self._set_status(self._history_operation_error(exc), error=True)
            return
        if not deleted:
            self._set_status("这条历史已被其他进程修改，已刷新", error=True)
            self.refresh_history()
            return
        self._history_last_deleted = entry
        self.refresh_history()
        self._set_status("已删除这条历史；可点击“撤销删除”")

    def undo_delete_history_entry(self) -> None:
        entry = self._history_last_deleted
        if entry is None:
            return
        try:
            restored = restore_persisted_history_entry(
                entry,
                self._history_path_from_config(),
                int(self.history_limit.get_value()),
            )
        except Exception as exc:
            self._set_status(self._history_operation_error(exc), error=True)
            return
        if not restored:
            self._set_status("无法撤销：历史文件已继续变化", error=True)
            self._history_last_deleted = None
            self.refresh_history()
            return
        self._history_last_deleted = None
        self.refresh_history()
        self._set_status("已恢复刚才删除的历史")

    def repair_history_permissions(self) -> None:
        try:
            repaired = repair_persisted_history_permissions(
                self._history_path_from_config()
            )
        except Exception as exc:
            self._set_status(self._history_operation_error(exc), error=True)
            return
        self.refresh_history()
        if repaired:
            self._set_status("已将语音历史权限收紧为仅当前用户可读写")
        else:
            self._set_status("没有可修复的历史文件", error=True)

    def clear_history(self) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text="清空已保存的语音历史？",
        )
        dialog.format_secondary_text(
            "全部历史文字会从私有存储中移除。此操作不会关闭以后的历史记录。"
        )
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            clear_persisted_history(self._history_path_from_config())
            self._history_last_deleted = None
            self.refresh_history()
            self._set_status("已清空语音历史；运行中的 VoCoType 不会写回旧记录")
        except Exception as exc:
            self._set_status(self._history_operation_error(exc), error=True)

    def _merged_current(self) -> dict[str, Any]:
        return _merge_dict(self.store.load_overrides(), self.collect_patch())

    def _build_change_preview_dialog(self, title: str, payload: Any) -> Gtk.Dialog:
        model = change_preview_view_model(payload)
        dialog = Gtk.Dialog(
            title=title,
            transient_for=self,
            modal=True,
            destroy_with_parent=True,
        )
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(760, 620)
        body = dialog.get_content_area()
        body.set_spacing(10)

        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        header.set_border_width(12)
        summary = Gtk.Label()
        summary.set_xalign(0.0)
        summary.set_line_wrap(True)
        summary_color = {
            "error": "#b91c1c",
            "warning": "#b45309",
            "ready": "#166534",
            "empty": "#4b5563",
        }.get(str(model.get("status", "")), "#4b5563")
        summary_text = GLib.markup_escape_text(str(model.get("summary", "")))
        summary.set_markup(
            f"<span size='large' weight='bold' foreground='{summary_color}'>"
            f"{summary_text}</span>"
        )
        header.pack_start(summary, False, False, 0)
        source_name = str(model.get("source_name", "") or "")
        if source_name:
            source = Gtk.Label(label=f"导入文件：{source_name}")
            source.set_xalign(0.0)
            source.get_style_context().add_class("dim-label")
            header.pack_start(source, False, False, 0)
        body.pack_start(header, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_hexpand(True)
        scroll.set_vexpand(True)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_border_width(12)
        preview_viewport = Gtk.Viewport()
        preview_viewport.add(content)
        scroll.add(preview_viewport)

        issues = model.get("issues", [])
        if issues:
            issue_frame = Gtk.Frame(label=f"需要检查（{len(issues)}）")
            issue_list = Gtk.ListBox()
            issue_list.set_selection_mode(Gtk.SelectionMode.NONE)
            issue_frame.add(issue_list)
            for issue in issues:
                row = Gtk.ListBoxRow()
                row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                row_box.set_border_width(9)
                row.add(row_box)
                level = str(issue.get("level", "warning"))
                level_text = "错误" if level == "error" else "提醒"
                level_color = "#b91c1c" if level == "error" else "#b45309"
                headline = Gtk.Label()
                headline.set_xalign(0.0)
                issue_label = GLib.markup_escape_text(str(issue.get("label", "")))
                headline.set_markup(
                    f"<span foreground='{level_color}' weight='bold'>"
                    f"{level_text}</span>  <b>{issue_label}</b>"
                )
                row_box.pack_start(headline, False, False, 0)
                message = Gtk.Label(label=str(issue.get("message", "")))
                message.set_xalign(0.0)
                message.set_line_wrap(True)
                row_box.pack_start(message, False, False, 0)
                issue_path = Gtk.Label(label=str(issue.get("path", "")))
                issue_path.set_xalign(0.0)
                issue_path.set_selectable(True)
                issue_path.get_style_context().add_class("dim-label")
                row_box.pack_start(issue_path, False, False, 0)
                issue_list.add(row)
            content.pack_start(issue_frame, False, False, 0)

        for group in model.get("groups", []):
            items = group.get("items", []) if isinstance(group, dict) else []
            frame = Gtk.Frame(
                label=f"{group.get('label', '其他设置')}（{len(items)}）"
            )
            rows = Gtk.ListBox()
            rows.set_selection_mode(Gtk.SelectionMode.NONE)
            frame.add(rows)
            for item in items:
                row = Gtk.ListBoxRow()
                row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
                row_box.set_border_width(9)
                row.add(row_box)
                item_label = Gtk.Label()
                item_label.set_xalign(0.0)
                escaped_label = GLib.markup_escape_text(str(item.get("label", "")))
                item_label.set_markup(f"<b>{escaped_label}</b>")
                row_box.pack_start(item_label, False, False, 0)

                path_label = Gtk.Label(label=str(item.get("path", "")))
                path_label.set_xalign(0.0)
                path_label.set_selectable(True)
                path_label.get_style_context().add_class("dim-label")
                row_box.pack_start(path_label, False, False, 0)

                values = Gtk.Grid(column_spacing=12, row_spacing=4)
                values.set_hexpand(True)
                before_caption = Gtk.Label(label="原来")
                before_caption.set_xalign(0.0)
                before_caption.get_style_context().add_class("dim-label")
                values.attach(before_caption, 0, 0, 1, 1)
                before = Gtk.Label(label=str(item.get("before", "")))
                before.set_xalign(0.0)
                before.set_line_wrap(True)
                before.set_selectable(True)
                values.attach(before, 1, 0, 1, 1)
                after_caption = Gtk.Label(label="现在")
                after_caption.set_xalign(0.0)
                after_caption.get_style_context().add_class("dim-label")
                values.attach(after_caption, 0, 1, 1, 1)
                after = Gtk.Label()
                after.set_xalign(0.0)
                after.set_line_wrap(True)
                after.set_selectable(True)
                escaped_after = GLib.markup_escape_text(str(item.get("after", "")))
                after.set_markup(f"<b>{escaped_after}</b>")
                values.attach(after, 1, 1, 1, 1)
                row_box.pack_start(values, False, False, 0)
                rows.add(row)
            content.pack_start(frame, False, False, 0)

        if not model.get("groups"):
            empty = Gtk.Label(label="当前界面与已保存配置一致。")
            empty.set_xalign(0.0)
            content.pack_start(empty, False, False, 0)

        privacy = Gtk.Label(label=str(model.get("privacy_note", "")))
        privacy.set_xalign(0.0)
        privacy.set_line_wrap(True)
        privacy.get_style_context().add_class("dim-label")
        content.pack_start(privacy, False, False, 0)
        body.pack_start(scroll, True, True, 0)
        return dialog

    def _show_change_preview_dialog(self, title: str, payload: Any) -> None:
        dialog = self._build_change_preview_dialog(title, payload)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def preview_changes(self) -> None:
        if not self._apply_pending_rule_drafts():
            return
        try:
            sample_rate = int(self.audio_sample_rate.get_text().strip())
            if not 8000 <= sample_rate <= 192000:
                raise ValueError("采样率必须是 8000–192000")
            preview = self.store.preview(self.collect_patch())
            current_audio = load_audio_settings()
            desired_device = self.audio_device.get_active_id() or ""
            preview["audio_changes"] = []
            if current_audio.device_name != desired_device:
                preview["audio_changes"].append(
                    {
                        "path": "audio.device_name",
                        "before": current_audio.device_name,
                        "after": desired_device,
                    }
                )
            if current_audio.sample_rate != sample_rate:
                preview["audio_changes"].append(
                    {
                        "path": "audio.sample_rate",
                        "before": current_audio.sample_rate,
                        "after": sample_rate,
                    }
                )
            self._show_change_preview_dialog("未保存配置变更", preview)
            self._set_status("变更预览完成；尚未写入任何配置")
        except Exception as exc:
            self._set_status(f"无法生成变更预览：{exc}", error=True)

    def backup_current(self) -> None:
        try:
            paths = [str(self.store.backup())]
            try:
                paths.append(str(backup_audio_settings()))
            except FileNotFoundError:
                pass
            self._set_status("已备份：" + "，".join(paths))
        except Exception as exc:
            self._set_status(f"备份失败：{exc}", error=True)

    def rollback_current(self) -> None:
        if not self._confirm_discard_changes("回滚"):
            return
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text="回滚到最近一次配置备份？",
        )
        dialog.format_secondary_text(
            "当前配置会先保存为 pre-rollback 备份。回滚不会自动重启 IBus。"
        )
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            preserved = [str(self.store.rollback())]
            try:
                preserved.append(str(rollback_audio_settings()))
            except FileNotFoundError:
                pass
            self.reload()
            self._set_status("回滚完成；回滚前配置保存在：" + "，".join(preserved))
        except Exception as exc:
            self._set_status(f"回滚失败：{exc}", error=True)

    def validate_current(self) -> None:
        if not self._apply_pending_rule_drafts():
            return
        try:
            issues = validate_config(self._merged_current())
        except Exception as exc:
            self._set_status(f"配置内容无效：{exc}", error=True)
            return
        errors = [item for item in issues if item.level == "error"]
        warnings = [item for item in issues if item.level == "warning"]
        if errors:
            self._show_issues("发现配置错误", errors, Gtk.MessageType.ERROR)
        elif warnings:
            self._show_issues("配置可保存，但有提醒", warnings, Gtk.MessageType.WARNING)
        else:
            self._set_status("校验通过")

    def save(self) -> bool:
        if not self._apply_pending_rule_drafts():
            return False
        try:
            sample_rate = int(self.audio_sample_rate.get_text().strip())
            if not 8000 <= sample_rate <= 192000:
                raise ValueError
        except (TypeError, ValueError):
            self._set_status("保存失败：采样率必须是 8000–192000 的整数", error=True)
            return False
        config_path = self.store.path
        audio_path = Path(os.path.expanduser(DEFAULT_AUDIO_CONFIG_PATH)).resolve()
        restart_marker_path = path_for_config(config_path)
        try:
            config_snapshot = self._optional_file_bytes(config_path)
            audio_snapshot = self._optional_file_bytes(audio_path)
            restart_snapshot = (
                self._optional_file_bytes(restart_marker_path)
                if restart_marker_path is not None
                else None
            )
        except OSError as exc:
            self._set_status(f"保存失败：无法读取现有配置或应用状态快照：{exc}", error=True)
            return False
        current_revisions = (
            content_revision(config_snapshot),
            content_revision(audio_snapshot),
        )
        if (
            self._loaded_file_revisions is not None
            and current_revisions != self._loaded_file_revisions
        ):
            self._set_status(
                "保存已取消：配置在窗口打开后被其他程序修改；请重新加载后再编辑",
                error=True,
            )
            self._update_dirty_state()
            return False

        config_write_attempted = False
        audio_write_attempted = False
        try:
            config_write_attempted = True
            updated = self.store.update(self.collect_patch())
            audio_write_attempted = True
            save_audio_settings(self.audio_device.get_active_id() or "", sample_rate)
            mark_restart_required(
                "设置窗口已保存配置与麦克风",
                config_path=config_path,
            )
            warnings = [item for item in validate_config(updated) if item.level == "warning"]
        except ConfigValidationError as exc:
            self._rollback_save_snapshots(
                config_path,
                audio_path,
                config_snapshot,
                audio_snapshot,
                restart_marker_path,
                restart_snapshot,
                config_write_attempted,
                audio_write_attempted,
            )
            self._show_issues("保存失败：配置错误", exc.issues, Gtk.MessageType.ERROR)
            return False
        except (ValueError, json.JSONDecodeError) as exc:
            self._rollback_save_snapshots(
                config_path,
                audio_path,
                config_snapshot,
                audio_snapshot,
                restart_marker_path,
                restart_snapshot,
                config_write_attempted,
                audio_write_attempted,
            )
            self._set_status(f"保存失败：{exc}", error=True)
            return False
        except Exception as exc:
            rollback_ok = self._rollback_save_snapshots(
                config_path,
                audio_path,
                config_snapshot,
                audio_snapshot,
                restart_marker_path,
                restart_snapshot,
                config_write_attempted,
                audio_write_attempted,
            )
            suffix = "；已回滚" if rollback_ok else "；回滚也失败，请检查配置文件"
            self._set_status(f"保存失败：{exc}{suffix}", error=True)
            return False
        self._voice_test_saved_config = copy.deepcopy(updated)
        try:
            self._loaded_file_revisions = self._settings_file_revisions()
        except OSError:
            # The write already succeeded. Revision tracking is an extra
            # overwrite guard and must not turn success into a false failure.
            self._loaded_file_revisions = None
        self._change_tracker.reset(self._current_editor_state())
        self._update_dirty_state()
        self._refresh_apply_state(force_show=True)
        if warnings:
            self._show_issues("保存成功，但有提醒", warnings, Gtk.MessageType.WARNING)
        else:
            self._set_status("保存成功；重启 IBus 后生效")
        self.refresh_diagnostics()
        return True

    def _rollback_save_snapshots(
        self,
        config_path: Path,
        audio_path: Path,
        config_snapshot: bytes | None,
        audio_snapshot: bytes | None,
        restart_marker_path: Path | None,
        restart_snapshot: bytes | None,
        config_write_attempted: bool,
        audio_write_attempted: bool,
    ) -> bool:
        """Best-effort rollback for config, audio and their apply marker."""
        ok = True
        if restart_marker_path is not None and (
            config_write_attempted or audio_write_attempted
        ):
            try:
                _restore_private_snapshot(restart_marker_path, restart_snapshot)
            except OSError:
                ok = False
        if audio_write_attempted:
            try:
                _restore_private_snapshot(audio_path, audio_snapshot)
            except OSError:
                ok = False
        if config_write_attempted:
            try:
                _restore_private_snapshot(config_path, config_snapshot)
            except OSError:
                ok = False
        return ok

    def migrate_api_key(self) -> None:
        if not self._confirm_discard_changes("迁移密钥"):
            return
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text="迁移主配置中的明文密钥？",
        )
        dialog.format_secondary_text(
            "密钥将写入权限为 0600 的独立 secrets.json，主配置及自动备份中的明文会被清除。保存后需要重启 IBus。"
        )
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            result = migrate_inline_api_key(str(self.store.path))
        except Exception as exc:
            self._set_status(f"密钥迁移失败：{exc}", error=True)
            return
        self.reload()
        self._set_status(result.message)

    def _show_issues(self, title: str, issues: Any, message_type: Gtk.MessageType) -> None:
        body = "\n".join(f"• {item.path}: {item.message}" for item in issues)
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=message_type,
            buttons=Gtk.ButtonsType.OK,
            text=title,
        )
        dialog.format_secondary_text(body)
        dialog.run()
        dialog.destroy()
        self._set_status(title, error=message_type == Gtk.MessageType.ERROR)

    def _set_status(self, text: str, *, error: bool = False) -> None:
        color = "#d33" if error else "#487d48"
        escaped = GLib.markup_escape_text(str(text or ""))
        self.status_label.set_markup(f"<span foreground='{color}'>{escaped}</span>")

    def choose_asr_benchmark_audio(self) -> None:
        """Select a user-provided audio file for an explicit ASR comparison."""
        dialog = Gtk.FileChooserDialog(
            title="选择用于 ASR 路线基准的音频",
            transient_for=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.add_buttons(
            "取消",
            Gtk.ResponseType.CANCEL,
            "开始基准",
            Gtk.ResponseType.OK,
        )
        audio_filter = Gtk.FileFilter()
        audio_filter.set_name("音频文件")
        for pattern in ("*.wav", "*.flac", "*.mp3", "*.m4a", "*.ogg", "*.opus"):
            audio_filter.add_pattern(pattern)
        dialog.add_filter(audio_filter)
        response = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if response != Gtk.ResponseType.OK or not filename:
            return
        accepted, reference, _duration_ms = self._prompt_asr_reference(
            include_duration=False
        )
        if not accepted:
            return
        if not reference:
            self._set_status(
                "请填写音频中实际说出的原文，才能比较识别准确率",
                error=True,
            )
            return
        self._run_async_diagnostic(
            "ASR 路线基准",
            lambda: run_asr_benchmark(
                filename,
                include_cached=True,
                reference=reference,
            ),
            status_message="正在顺序加载缓存中的 ASR 模型；不会修改当前输入法…",
        )

    def _prompt_asr_reference(
        self,
        *,
        include_duration: bool,
    ) -> tuple[bool, str, int]:
        dialog = Gtk.Dialog(
            title="ASR 准确率参考原文",
            transient_for=self,
            modal=True,
        )
        dialog.add_buttons(
            "取消",
            Gtk.ResponseType.CANCEL,
            "开始",
            Gtk.ResponseType.OK,
        )
        content = dialog.get_content_area()
        content.set_spacing(8)
        explanation = Gtk.Label(
            label=(
                "先输入准备朗读的句子；点击开始后立即朗读。临时音频在本地比较结束后自动删除。"
                if include_duration
                else "请输入音频中实际说出的文字。它只在当前进程内计算字符错误率，不会写入配置或日志。"
            )
        )
        explanation.set_xalign(0.0)
        explanation.set_line_wrap(True)
        content.pack_start(explanation, False, False, 0)
        reference_entry = Gtk.Entry()
        reference_entry.set_placeholder_text("实际说出的原文（必填）")
        content.pack_start(reference_entry, False, False, 0)
        duration = Gtk.SpinButton.new_with_range(3, 15, 1)
        duration.set_value(5)
        if include_duration:
            duration_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            duration_row.pack_start(Gtk.Label(label="录音秒数"), False, False, 0)
            duration_row.pack_start(duration, False, False, 0)
            content.pack_start(duration_row, False, False, 0)
        dialog.show_all()
        response = dialog.run()
        reference = reference_entry.get_text().strip()
        duration_ms = int(duration.get_value()) * 1000
        dialog.destroy()
        return response == Gtk.ResponseType.OK, reference, duration_ms

    def record_asr_accuracy_sample(self) -> None:
        """Run a one-shot local comparison without retaining microphone audio."""
        accepted, reference, duration_ms = self._prompt_asr_reference(
            include_duration=True
        )
        if not accepted:
            return
        if not reference:
            self._set_status("请先填写准备朗读的原文", error=True)
            return
        def run_sample() -> dict[str, Any]:
            result = run_live_asr_benchmark(
                duration_ms=duration_ms,
                reference=reference,
                include_cached=True,
            )
            if not result.get("ok"):
                return result
            benchmark = result.get("benchmark")
            if not isinstance(benchmark, dict):
                return result
            study_sample = extract_accuracy_study_sample(benchmark)
            if not study_sample["routes"]:
                return result
            with self._asr_accuracy_lock:
                self._asr_accuracy_samples.append(study_sample)
                self._asr_accuracy_samples = self._asr_accuracy_samples[-20:]
                study = summarize_accuracy_study(self._asr_accuracy_samples)
            combined = dict(result)
            combined["study"] = study
            return combined

        self._run_async_diagnostic(
            "ASR 单次准确率样本",
            run_sample,
            status_message=(
                f"请现在朗读参考句（录音 {duration_ms // 1000} 秒）；"
                "完成后音频会自动删除…"
            ),
        )

    def clear_asr_accuracy_study(self) -> None:
        with self._asr_accuracy_lock:
            self._asr_accuracy_samples.clear()
        self._apply_async_diagnostic(
            "ASR 准确率研究",
            {
                "ok": True,
                "result": {
                    "study": summarize_accuracy_study([]),
                    "message": "本次设置窗口内的数字样本已清空",
                },
            },
        )

    def _next_diagnostic_sequence(self) -> int:
        self._diagnostic_sequence += 1
        return self._diagnostic_sequence

    def _on_diagnostics_window_destroyed(self, *_args) -> None:
        self._diagnostics_disposed = True
        self._diagnostic_sequence += 1
        self._voice_test_status_sequence += 1
        self._support_report_sequence += 1
        source = getattr(self, "_apply_poll_source", 0)
        if source:
            GLib.source_remove(source)
            self._apply_poll_source = 0

    def _apply_diagnostics_model(
        self,
        sequence: int,
        model: dict[str, Any],
        label: str,
    ) -> bool:
        if getattr(self, "_diagnostics_disposed", False):
            return False
        if sequence != self._diagnostic_sequence:
            return False
        self._render_diagnostics_model(model)
        failed = str(model.get("status", "")) == "error"
        self._set_status(f"{label}完成", error=failed)
        return False

    def refresh_diagnostics(self) -> None:
        """Refresh the health overview off the GTK thread without opening audio."""
        sequence = self._next_diagnostic_sequence()
        self._render_diagnostics_model(diagnostics_loading_view_model("健康概览"))
        self._set_status("正在后台刷新健康概览…")

        def worker() -> None:
            try:
                runtime = runtime_diagnostics(str(self.store.path))
                try:
                    issues = validate_config(self.store.load_overrides())
                except Exception as exc:  # noqa: BLE001
                    issues = []
                    runtime["config_read_error"] = str(exc)
                payload = {
                    "runtime": runtime,
                    "status": collect_status(),
                    # This query only inspects the selected device. It never
                    # opens an input stream; recording remains explicit.
                    "microphone": check_microphone(),
                    "validation": [item.to_dict() for item in issues],
                }
                model = diagnostics_overview_view_model(payload)
            except Exception as exc:  # noqa: BLE001
                model = diagnostic_result_view_model(
                    "健康概览",
                    None,
                    ok=False,
                    error=str(exc),
                )
            GLib.idle_add(
                self._apply_diagnostics_model,
                sequence,
                model,
                "健康概览",
            )

        threading.Thread(
            target=worker,
            name="vocotype-settings-health-overview",
            daemon=True,
        ).start()

    def _run_async_diagnostic(
        self,
        label: str,
        callback,
        *,
        status_message: str | None = None,
        formatter=None,
    ) -> None:
        """Run device/IPC checks off the GTK thread and show a redacted result."""
        sequence = self._next_diagnostic_sequence()
        self._render_diagnostics_model(diagnostics_loading_view_model(label))
        self._set_status(status_message or f"{label}进行中…")

        def worker() -> None:
            try:
                result = callback()
                result_ok = (
                    bool(result.get("ok", True))
                    if isinstance(result, dict)
                    else True
                )
                payload = {"ok": result_ok, "result": result}
                if formatter is not None:
                    payload["display_text"] = str(formatter(result))
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": str(exc)}
            GLib.idle_add(
                self._apply_async_diagnostic,
                label,
                payload,
                sequence,
            )

        threading.Thread(
            target=worker,
            name="vocotype-settings-diagnostic",
            daemon=True,
        ).start()

    def export_config_dialog(self) -> None:
        dialog = Gtk.FileChooserDialog(
            title="导出 VoCoType 配置",
            transient_for=self,
            action=Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons(
            "取消",
            Gtk.ResponseType.CANCEL,
            "导出",
            Gtk.ResponseType.OK,
        )
        dialog.set_current_name("vocotype-config.json")
        dialog.set_do_overwrite_confirmation(True)
        response = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if response != Gtk.ResponseType.OK or not filename:
            return
        try:
            path = self.store.export(filename)
            self._set_status(f"配置已导出（不含密钥）：{path}")
        except Exception as exc:
            self._set_status(f"导出失败：{exc}", error=True)

    def import_config_dialog(self) -> None:
        if not self._confirm_discard_changes("导入配置"):
            return
        dialog = Gtk.FileChooserDialog(
            title="选择要导入的 VoCoType 配置",
            transient_for=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.add_buttons(
            "取消",
            Gtk.ResponseType.CANCEL,
            "预览",
            Gtk.ResponseType.OK,
        )
        response = dialog.run()
        filename = dialog.get_filename()
        dialog.destroy()
        if response != Gtk.ResponseType.OK or not filename:
            return
        try:
            preview = self.store.preview_import(filename)
        except Exception as exc:
            self._set_status(f"无法读取导入文件：{exc}", error=True)
            return
        self._show_change_preview_dialog(
            "配置导入预览（密钥不会被导入）",
            preview,
        )
        errors = [item for item in preview["issues"] if item["level"] == "error"]
        if errors:
            self._set_status("导入文件包含配置错误，未应用", error=True)
            return
        if not preview["changes"]:
            self._set_status("导入配置与当前配置相同，未写入")
            return
        confirm = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text="应用刚才预览的配置？",
        )
        confirm.format_secondary_text(
            "现有密钥和密钥文件路径会保留；当前配置会先自动备份。"
        )
        apply_response = confirm.run()
        confirm.destroy()
        if apply_response != Gtk.ResponseType.OK:
            self._set_status("已取消配置导入")
            return
        try:
            self.store.apply_import(
                filename,
                expected_fingerprint=preview["fingerprint"],
            )
            self.reload()
            self._set_status("配置导入完成；重启 IBus 后生效")
        except Exception as exc:
            self._set_status(f"导入失败：{exc}", error=True)

    def _apply_async_diagnostic(
        self,
        label: str,
        payload: dict[str, Any],
        sequence: int | None = None,
    ) -> bool:
        if sequence is None:
            sequence = self._next_diagnostic_sequence()
        if sequence != self._diagnostic_sequence:
            return False
        model = diagnostic_result_view_model(
            label,
            payload.get("result"),
            ok=bool(payload.get("ok", False)),
            error=str(payload.get("error", "") or ""),
            display_text=str(payload.get("display_text", "") or ""),
        )
        return self._apply_diagnostics_model(sequence, model, label)

    def restart_ibus(self) -> None:
        self._update_dirty_state()
        pending = bool(self._restart_state.get("required"))
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=("现在应用已保存的设置？" if pending else "现在重启 IBus？"),
        )
        secondary = "输入法会短暂中断几秒，请先保存正在输入的内容。"
        if self._dirty_reasons:
            secondary += " 当前窗口还有未保存修改，它们不会随这次重启生效。"
        elif pending:
            secondary += " 设置窗口会等待新进程确认，不能确认时不会误报已生效。"
        dialog.format_secondary_text(secondary)
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            subprocess.Popen(
                ["ibus", "restart"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            if pending:
                self._apply_operation = "restarting"
                self._apply_restart_deadline = time.monotonic() + 12.0
                self._apply_success_until = 0.0
                self._apply_banner_dismissed = False
                self._render_apply_state(force_show=True)
                self._set_status("正在重新载入 IBus，等待新进程确认设置已生效…")
            else:
                self._set_status("已请求重启 IBus；当前没有等待应用的设置")
        except Exception as exc:
            if pending:
                self._apply_operation = "failed"
                self._render_apply_state(force_show=True)
            self._set_status(f"无法重启 IBus：{exc}", error=True)


class SettingsApplication(Gtk.Application):
    def __init__(self, config_path: str) -> None:
        GLib.set_application_name(APPLICATION_NAME)
        Gtk.Window.set_default_icon_name(APPLICATION_ICON)
        super().__init__(
            application_id=APPLICATION_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self.config_path = config_path

    def do_activate(self) -> None:
        window = self.props.active_window
        if window is None:
            window = SettingsWindow(self, self.config_path)
        window.show_all()
        window.present()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VoCoType settings and diagnostics")
    parser.add_argument("--config", default=DEFAULT_IBUS_CONFIG_PATH)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--readiness", action="store_true")
    parser.add_argument("--migrate-key", action="store_true")
    parser.add_argument("--export-config", metavar="PATH")
    parser.add_argument("--import-config", metavar="PATH")
    parser.add_argument("--apply-import", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    store = UserConfigStore(args.config)
    if args.export_config:
        try:
            path = store.export(args.export_config)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        print(json.dumps({"ok": True, "exported": str(path), "secrets": "omitted"}, ensure_ascii=False, indent=2))
        return 0
    if args.import_config:
        try:
            if args.apply_import:
                preview = store.apply_import(args.import_config)
                applied = True
            else:
                preview = store.preview_import(args.import_config)
                applied = False
        except ConfigValidationError as exc:
            print(
                json.dumps(
                    {"ok": False, "issues": [item.to_dict() for item in exc.issues]},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        print(
            json.dumps(
                {"ok": True, "applied": applied, "preview": preview},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.migrate_key:
        try:
            result = migrate_inline_api_key(args.config)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        print(
            json.dumps(
                {
                    "ok": True,
                    "migrated": result.migrated,
                    "credential_source": result.credential_source,
                    "secret_path": result.secret_path,
                    "message": result.message,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.validate:
        try:
            issues = validate_config(store.load_overrides())
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        print(
            json.dumps(
                {
                    "ok": not any(item.level == "error" for item in issues),
                    "issues": [item.to_dict() for item in issues],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if any(item.level == "error" for item in issues) else 0
    if args.diagnose:
        diagnostics = runtime_diagnostics(args.config)
        try:
            diagnostics["validation"] = [
                item.to_dict() for item in validate_config(store.load_overrides())
            ]
        except Exception as exc:
            diagnostics["config_read_error"] = str(exc)
        print(json.dumps(diagnostics, ensure_ascii=False, indent=2))
        return 0
    if args.readiness:
        try:
            from .readiness import collect_readiness

            result = collect_readiness(str(store.path))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ready") else 1

    application = SettingsApplication(args.config)
    return int(application.run([sys.argv[0]]))


if __name__ == "__main__":
    raise SystemExit(main())
