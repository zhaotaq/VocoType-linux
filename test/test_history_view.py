from __future__ import annotations

from datetime import datetime, timedelta
import json

from app.dictation_history import (
    DictationHistory,
    HistoryEntry,
    HistoryReadResult,
    load_persisted_history_entries,
)
from app.history_view import history_center_view_model


def _entry(entry_id: str, text: str, created_at: float, mode: str) -> HistoryEntry:
    return HistoryEntry(entry_id, text, created_at, mode)


def test_disabled_history_discloses_residual_disk_records_without_showing_text():
    model = history_center_view_model(
        HistoryReadResult(
            (_entry("one", "不应显示", 1.0, "normal"),),
            True,
        ),
        enabled=False,
    )

    assert model["status"] == "attention"
    assert model["entries"] == []
    assert model["total_count"] == 1
    assert "不应显示" not in json.dumps(model, ensure_ascii=False)
    assert "默认不将" in model["privacy_note"]


def test_disabled_history_without_residual_file_keeps_memory_only_default():
    model = history_center_view_model(
        HistoryReadResult((), False),
        enabled=False,
    )

    assert model["status"] == "disabled"
    assert "内存" in model["detail"]


def test_ready_history_is_newest_first_with_mode_and_human_time():
    now = datetime(2026, 7, 29, 12, 0).timestamp()
    yesterday = (datetime(2026, 7, 29, 12, 0) - timedelta(days=1)).timestamp()
    model = history_center_view_model(
        HistoryReadResult(
            (
                _entry("old", "旧记录", yesterday, "normal"),
                _entry("new", "新记录", now - 60, "submit"),
            ),
            True,
        ),
        enabled=True,
        now=now,
    )

    assert model["status"] == "ready"
    assert [item["id"] for item in model["entries"]] == ["new", "old"]
    assert model["entries"][0]["mode_label"] == "Alt+3 自动发送"
    assert model["entries"][0]["time_label"].startswith("今天")
    assert model["entries"][1]["time_label"].startswith("昨天")


def test_search_is_case_insensitive_and_does_not_change_source_entries():
    entries = (
        _entry("one", "Hello VoCoType", 1.0, "normal"),
        _entry("two", "中文语音", 2.0, "long"),
    )
    source = HistoryReadResult(entries, True)

    model = history_center_view_model(
        source,
        enabled=True,
        query="vocotype",
        now=3.0,
    )

    assert model["visible_count"] == 1
    assert model["total_count"] == 2
    assert model["entries"][0]["id"] == "one"
    assert source.entries == entries


def test_no_match_and_empty_are_distinct_states():
    empty = history_center_view_model(
        HistoryReadResult((), False),
        enabled=True,
    )
    no_match = history_center_view_model(
        HistoryReadResult((_entry("one", "abc", 1.0, "normal"),), True),
        enabled=True,
        query="xyz",
    )

    assert empty["status"] == "empty"
    assert no_match["status"] == "no_matches"


def test_storage_error_is_human_readable_and_never_contains_a_path():
    model = history_center_view_model(
        HistoryReadResult((), True, "permissions_too_open"),
        enabled=True,
    )
    serialized = json.dumps(model, ensure_ascii=False)

    assert model["status"] == "error"
    assert "权限不安全" in model["summary"]
    assert "/home/" not in serialized
    assert "dictation-history.json" not in serialized


def test_large_entry_has_bounded_preview_but_keeps_exact_character_count():
    text = "语" * 5000
    model = history_center_view_model(
        HistoryReadResult((_entry("large", text, 1.0, "ask"),), True),
        enabled=True,
        now=2.0,
    )
    item = model["entries"][0]

    assert item["truncated"] is True
    assert item["character_count"] == 5000
    assert len(item["text"]) == 4000
    assert item["text"].endswith("…")


def test_large_history_is_incrementally_rendered():
    entries = tuple(
        _entry(f"item-{index}", f"第 {index} 条", float(index + 1), "normal")
        for index in range(120)
    )

    model = history_center_view_model(
        HistoryReadResult(entries, True),
        enabled=True,
        visible_limit=50,
        now=200.0,
    )

    assert model["total_count"] == 120
    assert model["matched_count"] == 120
    assert model["visible_count"] == 50
    assert model["has_more"] is True
    assert model["entries"][0]["id"] == "item-119"


def test_history_center_uses_structured_cards_instead_of_a_raw_text_view():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "app/settings_app.py").read_text(
        encoding="utf-8"
    )

    assert "self.history_list = Gtk.ListBox()" in source
    assert "self.history_search = Gtk.SearchEntry()" in source
    assert "delete_persisted_history_entry" in source
    assert "restore_persisted_history_entry" in source
    assert "repair_persisted_history_permissions" in source
    assert "self.history_view = Gtk.TextView()" not in source
    assert "文件：{path}" not in source


def test_history_cards_render_in_gtk_when_a_display_is_available():
    import pytest
    from app.settings_app import SettingsWindow
    from gi.repository import Gtk

    ok, _ = Gtk.init_check()
    if not ok:
        pytest.skip("GTK display is unavailable")

    now = datetime.now().timestamp()
    stub = type("HistoryGtkStub", (), {})()
    stub._history_read_result = HistoryReadResult(
        (
            _entry("one", "第一条语音", now - 120, "normal"),
            _entry("two", "第二条语音", now - 60, "long"),
        ),
        True,
    )
    stub._history_visible_limit = 50
    stub._history_last_deleted = None
    stub.persist_history = Gtk.Switch()
    stub.persist_history.set_active(True)
    stub.history_search = Gtk.SearchEntry()
    stub.history_count_label = Gtk.Label()
    stub.history_summary = Gtk.Label()
    stub.history_list = Gtk.ListBox()
    stub.history_privacy = Gtk.Label()
    stub.history_copy_latest_button = Gtk.Button()
    stub.history_clear_button = Gtk.Button()
    stub.history_load_more_button = Gtk.Button()
    stub.history_undo_button = Gtk.Button()
    stub.history_repair_button = Gtk.Button()
    stub.copy_history_entry = lambda _entry_id: None
    stub.delete_history_entry = lambda _entry_id: None

    SettingsWindow._render_history_center(stub)

    assert len(stub.history_list.get_children()) == 2
    assert "2 条" in stub.history_summary.get_text()
    assert stub.history_copy_latest_button.get_sensitive()
    assert stub.history_clear_button.get_sensitive()
    assert not stub.history_load_more_button.get_visible()

    stub._history_read_result = HistoryReadResult(
        (),
        True,
        "permissions_too_open",
    )
    SettingsWindow._render_history_center(stub)
    assert stub.history_repair_button.get_visible()
    assert not stub.history_clear_button.get_sensitive()


def test_settings_single_delete_and_undo_round_trip(tmp_path):
    from app.settings_app import SettingsWindow

    path = tmp_path / "history.json"
    history = DictationHistory(10, persist_path=str(path))
    history.remember("可撤销的历史", "normal")
    assert history.flush()
    entry = history.entries_snapshot()[0]
    statuses = []
    stub = type("HistoryActionStub", (), {})()
    stub._history_entries_by_id = {entry.entry_id: entry}
    stub._history_last_deleted = None
    stub._history_path_from_config = lambda: str(path)
    stub._set_status = lambda text, error=False: statuses.append((text, error))
    stub.refresh_history = lambda: None
    stub.history_limit = type("Limit", (), {"get_value": lambda _self: 10})()

    SettingsWindow.delete_history_entry(stub, entry.entry_id)

    assert load_persisted_history_entries(str(path), 10) == ()
    assert stub._history_last_deleted == entry

    SettingsWindow.undo_delete_history_entry(stub)

    assert load_persisted_history_entries(str(path), 10) == (entry,)
    assert stub._history_last_deleted is None
    assert statuses[-1] == ("已恢复刚才删除的历史", False)


def test_full_settings_window_loads_history_center_without_showing(
    tmp_path,
    monkeypatch,
):
    import pytest
    from app import settings_app
    from gi.repository import Gio, Gtk

    ok, _ = Gtk.init_check()
    if not ok:
        pytest.skip("GTK display is unavailable")

    history_path = tmp_path / "history.json"
    history = DictationHistory(10, persist_path=str(history_path))
    history.remember("隐藏窗口验收", "normal")
    assert history.flush()
    config_path = tmp_path / "ibus.json"
    config_path.write_text(
        json.dumps(
            {
                "output": {
                    "persist_history": True,
                    "persistent_history_limit": 10,
                    "history_file": str(history_path),
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    monkeypatch.setattr(settings_app, "list_input_devices", lambda: [])
    monkeypatch.setattr(
        settings_app.SettingsWindow,
        "refresh_diagnostics",
        lambda _self: None,
    )
    monkeypatch.setattr(
        settings_app.SettingsWindow,
        "refresh_readiness_async",
        lambda _self: None,
    )
    application = Gtk.Application(
        application_id="org.vocotype.SettingsHistoryTest",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    assert application.register(None)
    window = settings_app.SettingsWindow(application, str(config_path))
    try:
        assert isinstance(window.page_sidebar, Gtk.StackSidebar)
        assert isinstance(window.page_stack, Gtk.Stack)
        assert window.page_stack.get_visible_child_name() == "welcome"
        assert all(
            window.page_stack.get_child_by_name(name) is not None
            for name in settings_app.SETTINGS_PAGE_TITLES
        )
        assert window.get_titlebar() is window.header_bar
        assert window.get_icon_name() == settings_app.APPLICATION_ICON
        assert window.save_button.get_action_name() == "win.save"
        assert window.preview_button.get_action_name() == "win.preview"
        assert not window.lookup_action("save").get_enabled()
        assert not window.lookup_action("preview").get_enabled()
        assert "<Primary>s" in application.get_accels_for_action("win.save")
        assert "<Primary><Shift>p" in application.get_accels_for_action(
            "win.preview"
        )
        assert window._show_settings_page("history")
        assert window.page_stack.get_visible_child_name() == "history"
        assert "语音历史" in window.header_bar.get_subtitle()
        assert window.more_actions_button.get_menu_model().get_n_items() == 3
        assert not window.apply_banner_revealer.get_reveal_child()
        assert "已保存并生效" in window.dirty_label.get_text()
        assert len(window.history_list.get_children()) == 1
        assert "1 条" in window.history_summary.get_text()
        assert window.persist_history.get_active()
        assert not window.get_visible()
    finally:
        window.destroy()


def test_full_settings_window_tracks_saved_settings_until_engine_confirms(
    tmp_path,
    monkeypatch,
):
    import pytest
    from app import settings_app
    from app.restart_state import clear_restart_required, mark_restart_required
    from gi.repository import Gio, Gtk

    ok, _ = Gtk.init_check()
    if not ok:
        pytest.skip("GTK display is unavailable")

    config_path = tmp_path / ".config/vocotype/ibus.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("{}\n", encoding="utf-8")
    config_path.chmod(0o600)
    marker = mark_restart_required("快捷键设置已保存", config_path=config_path)
    monkeypatch.setattr(settings_app, "list_input_devices", lambda: [])
    monkeypatch.setattr(
        settings_app.SettingsWindow,
        "refresh_diagnostics",
        lambda _self: None,
    )
    monkeypatch.setattr(
        settings_app.SettingsWindow,
        "refresh_readiness_async",
        lambda _self: None,
    )
    application = Gtk.Application(
        application_id="org.vocotype.SettingsApplyStateTest",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    window = settings_app.SettingsWindow(application, str(config_path))
    try:
        assert window.apply_banner_revealer.get_reveal_child()
        assert "等待应用" in window.apply_banner_title.get_text()
        assert window.apply_restart_button.get_sensitive()
        assert "待应用" in window.header_bar.get_subtitle()
        assert "待应用" in window.dirty_label.get_text()

        window.hotkey_normal.set_text("<Alt>9")
        assert not window.apply_restart_button.get_sensitive()
        assert window.apply_restart_button.get_label() == "请先保存当前修改"
        assert "未保存" in window.header_bar.get_subtitle()
        assert "待应用" in window.header_bar.get_subtitle()

        config_before = config_path.read_bytes()
        marker_before = marker.read_bytes()
        monkeypatch.setattr(
            settings_app,
            "save_audio_settings",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("simulated audio write failure")
            ),
        )
        assert not window.save()
        assert config_path.read_bytes() == config_before
        assert marker.read_bytes() == marker_before
        assert "已回滚" in window.status_label.get_text()

        window._change_tracker.reset(window._current_editor_state())
        window._update_dirty_state()
        window._apply_operation = "restarting"
        window._apply_restart_deadline = 9999999999.0
        clear_restart_required(str(marker))
        assert window._poll_apply_state()
        assert window._apply_operation == "applied"
        assert "新设置已生效" in window.apply_banner_title.get_text()
        assert "已保存并生效" in window.dirty_label.get_text()

        mark_restart_required("再次保存", config_path=config_path)
        window._apply_operation = "restarting"
        window._apply_restart_deadline = 1.0
        assert window._poll_apply_state()
        assert window._apply_operation == "failed"
        assert "尚未确认" in window.apply_banner_title.get_text()
        assert window.apply_diagnostics_button.get_visible()
        assert "应用未确认" in window.dirty_label.get_text()
    finally:
        clear_restart_required(str(marker))
        window.destroy()
