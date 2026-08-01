from __future__ import annotations

import json
from pathlib import Path

from app.diagnostics_view import (
    diagnostic_result_view_model,
    diagnostics_loading_view_model,
    diagnostics_overview_view_model,
)
from app.settings_app import SettingsWindow


def _overview(**changes):
    payload = {
        "runtime": {
            "config_exists": True,
            "desktop": "GNOME",
            "session_type": "wayland",
            "ibus_processes": ["redacted-process"],
            "slm_enabled": False,
            "credential": {"configured": False, "source": "none"},
        },
        "status": {
            "active_engine": "vocotype",
            "status_style": "notification",
            "external_status": True,
            "overlay_service_active": False,
        },
        "microphone": {
            "ok": True,
            "name": "USB Microphone",
            "max_input_channels": 1,
            "default_samplerate": 48000,
        },
        "validation": [],
    }
    payload.update(changes)
    return diagnostics_overview_view_model(payload)


def test_healthy_overview_is_human_readable_without_process_or_paths():
    model = _overview()

    assert model["status"] == "healthy"
    assert any(card["title"] == "麦克风" and "USB Microphone" in card["summary"] for card in model["cards"])
    assert any(card["title"] == "AI 凭据" and card["level"] == "info" for card in model["cards"])
    serialized = json.dumps(model, ensure_ascii=False)
    assert "redacted-process" not in serialized
    assert "/home/" not in serialized


def test_overview_surfaces_config_and_overlay_failures_with_actions():
    model = _overview(
        status={
            "active_engine": "vocotype",
            "status_style": "overlay",
            "external_status": True,
            "overlay_service_active": False,
        },
        validation=[
            {"level": "error", "path": "hotkeys.ibus_normal_toggle", "message": "快捷键重复"}
        ],
    )

    assert model["status"] == "error"
    assert any(card["id"] == "config" and card["level"] == "error" for card in model["cards"])
    assert any(card["id"] == "status" and card["level"] == "error" for card in model["cards"])
    assert any("Overlay" in step for step in model["next_steps"])


def test_overview_does_not_expose_credential_location_or_environment():
    model = diagnostics_overview_view_model(
        {
            "runtime": {
                "config_exists": True,
                "desktop": "GNOME",
                "session_type": "wayland",
                "slm_enabled": True,
                "credential": {
                    "configured": True,
                    "source": "secret_file",
                    "environment_name": "PRIVATE_KEY_NAME",
                    "secret_path": "/home/alice/.config/vocotype/secrets.json",
                    "secret_file_security": "ok",
                },
            },
            "status": {"active_engine": "vocotype", "status_style": "notification", "external_status": True},
            "microphone": {"ok": True, "name": "Mic", "max_input_channels": 1},
            "validation": [],
        }
    )
    serialized = json.dumps(model, ensure_ascii=False)

    assert "PRIVATE_KEY_NAME" not in serialized
    assert "secrets.json" not in serialized
    assert "私有密钥文件" in serialized


def test_missing_optional_secret_is_a_configuration_warning_not_a_file_error():
    payload = {
        "runtime": {
            "config_exists": True,
            "desktop": "GNOME",
            "session_type": "wayland",
            "slm_enabled": True,
            "credential": {
                "configured": False,
                "source": "none",
                "secret_file_security": "missing",
            },
        },
        "status": {
            "active_engine": "vocotype",
            "status_style": "notification",
            "external_status": True,
        },
        "microphone": {"ok": True, "name": "Mic", "max_input_channels": 1},
        "validation": [],
    }

    model = diagnostics_overview_view_model(payload)
    card = next(card for card in model["cards"] if card["id"] == "credential")

    assert card["level"] == "warn"
    assert card["state"] == "未配置"


def test_installation_checks_become_cards_and_safe_actions():
    model = diagnostic_result_view_model(
        "安装完整性",
        {
            "ok": False,
            "checks": {"required_sources": False, "private_state": True},
            "paths": {"install_root": "/home/alice/private"},
            "warnings": ["launcher token=super-secret"],
        },
    )
    serialized = json.dumps(model, ensure_ascii=False)

    assert model["status"] == "error"
    assert any(card["title"] == "核心程序文件" and card["level"] == "error" for card in model["cards"])
    assert any("受控升级器" in step for step in model["next_steps"])
    assert "/home/alice" not in serialized
    assert "super-secret" not in serialized


def test_microphone_result_shows_only_aggregate_signal_values():
    model = diagnostic_result_view_model(
        "麦克风信号测试",
        {
            "ok": True,
            "signal_ok": False,
            "name": "Test Microphone",
            "sample_rate": 48000,
            "level": "low",
            "rms": 0.001,
            "peak": 0.01,
            "recommendation": "信号偏低",
            "privacy": "未保存音频",
        },
    )

    assert model["status"] == "attention"
    assert any(card["id"] == "microphone-signal" and "RMS" in card["detail"] for card in model["cards"])
    assert "未保存音频" in model["privacy_note"]


def test_asr_routes_keep_numeric_evidence_but_drop_text_hash_and_paths():
    model = diagnostic_result_view_model(
        "ASR 路线基准",
        {
            "ok": True,
            "routes": [
                {
                    "model": "iic/test-model",
                    "ok": True,
                    "load_ms": 12,
                    "inference_ms": {"avg": 45, "p95": 50},
                    "cer": 0.125,
                    "reference_chars": 8,
                    "edit_distance": 1,
                    "cache_dir": "/home/alice/private-model",
                    "text_hash": "private-hash",
                    "text": "不应显示的识别全文",
                }
            ],
            "privacy": "仅保留数字",
        },
    )
    serialized = json.dumps(model, ensure_ascii=False)

    assert "12.5%" in serialized
    assert "45 ms" in serialized
    assert "private-model" not in serialized
    assert "private-hash" not in serialized
    assert "不应显示" not in serialized


def test_display_report_and_loading_models_remain_readable():
    report = diagnostic_result_view_model(
        "语音体验验收",
        {},
        ok=True,
        display_text="语音体验验收：指标已达标\nAlt+1：p95 380ms",
    )
    loading = diagnostics_loading_view_model("环境检查")

    assert report["cards"][0]["summary"] == "语音体验验收：指标已达标"
    assert "Alt+1" in report["cards"][0]["detail"]
    assert loading["status"] == "loading"
    assert loading["cards"] == []


def test_malformed_or_secret_shaped_error_is_bounded_and_scrubbed():
    model = diagnostic_result_view_model(
        "未知诊断",
        None,
        ok=False,
        error="request failed token=secret-value at /home/alice/private",
    )
    serialized = json.dumps(model, ensure_ascii=False)

    assert model["status"] == "error"
    assert "secret-value" not in serialized
    assert "/home/alice" not in serialized
    assert "<hidden>" in serialized


def test_malformed_numeric_diagnostics_do_not_break_the_result_page():
    overview = _overview(
        microphone={
            "ok": True,
            "name": "Mic",
            "max_input_channels": "unknown",
            "default_samplerate": "unknown",
        }
    )
    ipc = diagnostic_result_view_model(
        "Overlay IPC 基准",
        {
            "sent_count": "unknown",
            "would_block_count": "unknown",
            "median_ms": "unknown",
            "p95_ms": "unknown",
            "p99_ms": None,
            "max_ms": float("nan"),
        },
    )

    assert any(card["id"] == "microphone" for card in overview["cards"])
    assert any(card["id"] == "overlay-ipc" for card in ipc["cards"])


def test_settings_diagnostics_page_uses_cards_and_stale_result_guard():
    source = (Path(__file__).resolve().parents[1] / "app/settings_app.py").read_text(
        encoding="utf-8"
    )

    assert "self.diagnostics_list = Gtk.ListBox()" in source
    assert "diagnostics_loading_view_model" in source
    assert "diagnostics_overview_view_model(payload)" in source
    assert "sequence != self._diagnostic_sequence" in source
    assert "self.diagnostics_view = Gtk.TextView()" not in source
    assert "_set_buffer_text(self.diagnostics_view" not in source
    assert "def _render_diagnostics_model" in source


def test_stale_diagnostic_result_cannot_replace_a_newer_result():
    rendered = []
    statuses = []
    stub = type("DiagnosticStub", (), {})()
    stub._diagnostic_sequence = 2
    stub._render_diagnostics_model = rendered.append
    stub._set_status = lambda text, error=False: statuses.append((text, error))

    stale = SettingsWindow._apply_diagnostics_model(
        stub,
        1,
        {"status": "healthy"},
        "旧诊断",
    )
    current = SettingsWindow._apply_diagnostics_model(
        stub,
        2,
        {"status": "attention"},
        "新诊断",
    )

    assert stale is False
    assert current is False
    assert rendered == [{"status": "attention"}]
    assert statuses == [("新诊断完成", False)]


def test_diagnostics_cards_render_in_gtk_when_a_display_is_available():
    import pytest
    from gi.repository import Gtk

    ok, _ = Gtk.init_check()
    if not ok:
        pytest.skip("GTK display is unavailable")

    stub = type("GtkDiagnosticStub", (), {})()
    stub.diagnostics_summary = Gtk.Label()
    stub.diagnostics_list = Gtk.ListBox()
    stub.diagnostics_next_steps = Gtk.Label()
    stub.diagnostics_privacy = Gtk.Label()
    stub.diagnostics_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    for widget in (
        stub.diagnostics_summary,
        stub.diagnostics_list,
        stub.diagnostics_next_steps,
        stub.diagnostics_privacy,
    ):
        stub.diagnostics_content.pack_start(widget, False, False, 0)

    SettingsWindow._render_diagnostics_model(stub, _overview())

    assert "VoCoType 健康概览" in stub.diagnostics_summary.get_text()
    assert len(stub.diagnostics_list.get_children()) == 6
    assert "隐私说明" in stub.diagnostics_privacy.get_text()
