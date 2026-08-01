from __future__ import annotations

import json

from app.voice_test import VOICE_TEST_MODE_IDS, voice_test_view_model


def _modes(model):
    return {item["id"]: item for item in model["modes"]}


def test_default_trial_model_exposes_all_five_real_hotkeys_without_enabling_ai():
    model = voice_test_view_model(
        {},
        {"vocotype_active": True, "active_engine": "vocotype"},
        {"required": False},
    )
    modes = _modes(model)

    assert tuple(modes) == VOICE_TEST_MODE_IDS
    assert [modes[mode]["hotkey"] for mode in VOICE_TEST_MODE_IDS] == [
        "Alt+1",
        "Alt+2",
        "Alt+3",
        "Alt+4",
        "Alt+5",
    ]
    assert modes["normal"]["available"] is True
    assert modes["long"]["available"] is True
    assert modes["submit"]["available"] is True
    assert modes["ask"]["available"] is False
    assert modes["translate"]["available"] is False
    assert model["status"] == "ready"
    assert "不会自动开始录音" in model["detail"]


def test_trial_model_reports_saved_pending_and_unsaved_scopes_separately():
    model = voice_test_view_model(
        {"hotkeys": {"ibus_normal_toggle": "Alt+9"}},
        {"vocotype_active": True, "active_engine": "vocotype"},
        {"required": True},
        dirty=True,
    )

    assert _modes(model)["normal"]["hotkey"] == "Alt+9"
    assert model["status"] == "pending"
    assert "已保存的新设置" in model["detail"]
    assert "未保存修改" in model["scope"]
    assert "需应用" in model["scope"]


def test_trial_model_requires_both_slm_and_assistant_for_assistant_modes():
    slm_only = voice_test_view_model(
        {"slm": {"enabled": True}, "assistant": {"enabled": False}},
        {"vocotype_active": True},
        {"required": False},
    )
    assert not _modes(slm_only)["ask"]["available"]

    ready = voice_test_view_model(
        {
            "slm": {"enabled": True, "provider": "remote"},
            "assistant": {"enabled": True, "translation_target": "Japanese"},
        },
        {"vocotype_active": True},
        {"required": False},
    )
    assert _modes(ready)["ask"]["available"]
    assert _modes(ready)["translate"]["available"]
    assert "Japanese" in _modes(ready)["translate"]["usage"]
    assert "远程 AI" in ready["privacy_note"]
    assert "Alt+2/4/5" in ready["privacy_note"]


def test_trial_model_is_honest_about_inactive_engine_and_persistent_history():
    model = voice_test_view_model(
        {"output": {"persist_history": True}},
        {"vocotype_active": False, "active_engine": "xkb:us::eng"},
        {"required": False},
    )

    assert model["status"] == "inactive"
    assert "xkb:us::eng" in model["detail"]
    assert "语音历史" in model["privacy_note"]
    assert "仍按该开关记录" in model["privacy_note"]


def test_full_settings_window_trial_buffer_is_ephemeral_and_not_dirty(
    tmp_path,
    monkeypatch,
):
    import pytest
    from app import settings_app
    from gi.repository import Gio, Gtk

    ok, _ = Gtk.init_check()
    if not ok:
        pytest.skip("GTK display is unavailable")

    config_path = tmp_path / "ibus.json"
    config_path.write_text(
        json.dumps(
            {
                "hotkeys": {"ibus_submit_toggle": "Alt+8"},
                "output": {"persist_history": False},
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
    monkeypatch.setattr(
        settings_app.SettingsWindow,
        "refresh_voice_test_status_async",
        lambda _self: None,
    )
    monkeypatch.setattr(
        settings_app,
        "version_status",
        lambda: {
            "state": "current",
            "runtime_version": "2.4.0-rc.1",
            "installed_version": "2.4.0-rc.1",
            "source_version": "",
        },
    )
    application = Gtk.Application(
        application_id="org.vocotype.SettingsVoiceTest",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    window = settings_app.SettingsWindow(application, str(config_path))
    try:
        assert window.page_stack.get_child_by_name("test") is not None
        assert window.support_report_button.get_label() == "复制安全支持摘要"
        assert window.more_actions_button.get_menu_model().get_n_items() == 3
        about = window._build_about_dialog()
        try:
            assert about.get_title() == "关于 VoCoType"
            assert about.vocotype_about_model["state"] == "current"
            assert "application_id:" in about.vocotype_about_model["copy_text"]
            assert not about.get_visible()
        finally:
            about.destroy()
        assert window._show_settings_page("test")
        assert "语音试用" in window.header_bar.get_subtitle()
        assert "Alt+8" in window.voice_test_mode_widgets["submit"][0].get_text()
        assert not window.lookup_action("save").get_enabled()

        config_before_preview = config_path.read_bytes()
        window.correction_preview_input.get_buffer().set_text(
            "临时内容和临时内容"
        )
        assert window._buffer_text(window.correction_preview_output) == (
            "临时内容和临时内容"
        )
        assert window._correction_preview_model["status"] == "no_match"
        assert "不写入配置" in window.correction_preview_privacy.get_text()
        assert "开关关闭" in window.correction_preview_summary.get_text()
        assert not window.lookup_action("save").get_enabled()
        assert config_path.read_bytes() == config_before_preview

        window.voice_test_view.get_buffer().set_text("临时内容")
        assert not window.lookup_action("save").get_enabled()
        assert "共 4 字" == window.voice_test_text_status.get_text()

        window.load_voice_test_selection()
        assert "已选中" in window.voice_test_text_status.get_text()
        assert window._voice_test_selection_length(
            window.voice_test_view.get_buffer()
        ) > 0
        assert window.voice_test_correction_button.get_sensitive()

        config_before_correction = config_path.read_bytes()
        selected_error = window._voice_test_selection_text(
            window.voice_test_view.get_buffer()
        )
        preview_sample = f"{selected_error}和{selected_error}"
        window.correction_preview_input.get_buffer().set_text(preview_sample)
        assert window.stage_voice_test_correction()
        assert window.page_stack.get_visible_child_name() == "automation"
        assert window.correction_from.get_text() == selected_error
        assert window.correction_to.get_text() == ""
        assert window._change_tracker.correction_draft
        assert window._correction_rules == []
        assert not window.corrections_enabled.get_active()
        assert window._correction_preview_model["draft_status"] == "invalid"
        assert window._buffer_text(window.correction_preview_output) == preview_sample
        assert config_path.read_bytes() == config_before_correction

        window.correction_to.set_text("正确示例")
        assert window._correction_preview_model["draft_status"] == "new"
        assert window._buffer_text(window.correction_preview_output) == (
            "正确示例和正确示例"
        )
        assert "共替换 2 处" in window.correction_preview_summary.get_text()
        assert window.save_correction_rule()
        assert len(window._correction_rules) == 1
        assert not window.corrections_enabled.get_active()
        assert window._buffer_text(window.correction_preview_output) == (
            "正确示例和正确示例"
        )
        assert config_path.read_bytes() == config_before_correction
        assert window.lookup_action("save").get_enabled()

        assert window._show_settings_page("test")
        assert window.voice_test_correction_button.get_label() == "打开已有纠错"
        assert window.stage_voice_test_correction()
        assert len(window._correction_rules) == 1
        assert window.page_stack.get_visible_child_name() == "automation"
        assert window.correction_from.get_text() == selected_error

        window.correction_to.set_text("尚未应用的新正确词")
        assert window._change_tracker.correction_draft
        assert window._show_settings_page("test")
        monkeypatch.setattr(
            window,
            "_confirm_discard_draft",
            lambda _label: False,
        )
        assert not window.stage_voice_test_correction()
        assert window.correction_to.get_text() == "尚未应用的新正确词"
        assert window.page_stack.get_visible_child_name() == "test"
        assert config_path.read_bytes() == config_before_correction

        before_clear = window._voice_test_text()
        dirty_before_clear = window._dirty_reasons
        window.clear_voice_test_text()
        assert window._voice_test_text() == ""
        assert window.voice_test_undo_button.get_visible()
        window.undo_clear_voice_test_text()
        assert window._voice_test_text() == before_clear
        assert not window.voice_test_undo_button.get_visible()
        assert window._dirty_reasons == dirty_before_clear
        assert window.lookup_action("save").get_enabled()
        assert config_path.read_bytes() == config_before_correction
    finally:
        window.destroy()
