from __future__ import annotations

import json
from pathlib import Path

from app.settings_preview import (
    change_preview_view_model,
    friendly_path,
    friendly_value,
)


def test_known_settings_have_human_labels_and_values():
    assert friendly_path("hotkeys.ibus_submit_toggle") == "Alt+3 识别后发送"
    assert friendly_value(True, "slm.enabled") == "开启"
    assert friendly_value("notification", "ui.status_style") == "桌面通知"
    assert friendly_value(900, "vad.auto_stop_silence_ms") == "900 毫秒"
    assert friendly_value(48000, "audio.sample_rate") == "48000 Hz"


def test_rule_lists_are_summarized_without_raw_json():
    workflows = [
        {"name": "Terminal", "match": {"contains": ["kitty"]}},
        {"name": "Browser", "match": {"contains": ["Firefox"]}},
    ]
    corrections = [
        {"from": "voco type", "to": "VoCoType"},
        {"source": "type less", "target": "Typeless"},
    ]

    assert friendly_value(workflows, "workflows.rules") == "2 条：Terminal、Browser"
    assert friendly_value(corrections, "corrections.rules") == (
        "2 条：voco type→VoCoType、type less→Typeless"
    )


def test_sensitive_values_are_hidden_defensively_even_if_preview_is_unredacted():
    assert friendly_value("should-never-show", "plugin.access_token") == "已隐藏"
    assert friendly_value(
        {"password": "should-never-show", "mode": "safe"},
        "plugin",
    ) == "2 项：password=已隐藏；mode=保守整理"


def test_preview_groups_changes_and_keeps_precise_paths():
    model = change_preview_view_model(
        {
            "changes": [
                {
                    "path": "hotkeys.ibus_normal_toggle",
                    "before": "Alt+1",
                    "after": "Alt+9",
                },
                {
                    "path": "workflows.rules",
                    "before": [],
                    "after": [{"name": "Terminal"}],
                },
                {
                    "path": "future_plugin.mode",
                    "before": None,
                    "after": "safe",
                },
            ],
            "audio_changes": [
                {
                    "path": "audio.device_name",
                    "before": "",
                    "after": "USB Microphone",
                }
            ],
            "issues": [],
        }
    )

    assert model["change_count"] == 4
    assert model["status"] == "ready"
    assert [group["label"] for group in model["groups"]] == [
        "快捷键",
        "麦克风",
        "应用工作流",
        "其他设置",
    ]
    unknown = model["groups"][3]["items"][0]
    assert unknown["path"] == "future_plugin.mode"
    assert unknown["label"] == "mode"


def test_preview_surfaces_errors_warnings_and_import_filename():
    model = change_preview_view_model(
        {
            "source": "/private/path/vocotype-config.json",
            "changes": [{"path": "slm.endpoint", "before": "", "after": "bad"}],
            "issues": [
                {"level": "error", "path": "slm.endpoint", "message": "必须是 URL"},
                {"level": "warning", "path": "slm.api_key_file", "message": "文件不存在"},
            ],
        }
    )

    assert model["status"] == "error"
    assert model["can_apply"] is False
    assert model["error_count"] == 1
    assert model["warning_count"] == 1
    assert model["source_name"] == "vocotype-config.json"
    assert "/private/path" not in model["source_name"]


def test_empty_or_malformed_preview_is_safe_and_readable():
    model = change_preview_view_model({"changes": [None, "bad"], "issues": "bad"})

    assert model["status"] == "empty"
    assert model["change_count"] == 0
    assert model["groups"] == []
    assert model["issues"] == []


def test_private_history_and_prompt_paths_are_hidden_in_preview():
    model = change_preview_view_model(
        {
            "changes": [
                {
                    "path": "output.history_file",
                    "before": "/home/alice/private/history.json",
                    "after": "/mnt/private/history.json",
                },
                {
                    "path": "slm.prompt_file",
                    "before": "",
                    "after": "/home/alice/prompts/private.txt",
                },
            ]
        }
    )
    serialized = json.dumps(model, ensure_ascii=False)

    assert "/home/alice" not in serialized
    assert "/mnt/private" not in serialized
    assert "private.txt" not in serialized
    assert "路径已隐藏" in serialized


def test_settings_app_uses_human_preview_instead_of_json_dialog():
    source = (Path(__file__).resolve().parents[1] / "app/settings_app.py").read_text(
        encoding="utf-8"
    )

    assert "def _show_change_preview_dialog" in source
    assert "def _build_change_preview_dialog" in source
    assert "change_preview_view_model(payload)" in source
    assert "_show_json_dialog" not in source
    assert "原来" in source
    assert "现在" in source
