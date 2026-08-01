from __future__ import annotations

import json
import stat

from app.restart_state import (
    apply_state_view_model,
    clear_restart_required,
    load_restart_state,
    load_restart_state_for_config,
    mark_onboarding_completed,
    mark_restart_required,
    onboarding_completed,
    path_for_config,
)


def test_restart_marker_is_private_deduplicated_and_clearable(tmp_path):
    marker = tmp_path / "state/restart.json"
    mark_restart_required("快捷键已变更", path=str(marker))
    mark_restart_required("快捷键已变更", path=str(marker))

    state = load_restart_state(str(marker))
    assert state["required"] is True
    assert state["reasons"] == ["快捷键已变更"]
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert stat.S_IMODE(marker.parent.stat().st_mode) == 0o700

    clear_restart_required(str(marker))
    assert load_restart_state(str(marker))["required"] is False


def test_config_path_maps_to_private_user_state(tmp_path):
    config = tmp_path / ".config/vocotype/ibus.json"
    assert path_for_config(str(config)) == tmp_path / ".local/state/vocotype/restart-required.json"


def test_onboarding_marker_is_version_specific(tmp_path):
    marker = tmp_path / "state/onboarding.json"
    assert onboarding_completed("2.2.3", str(marker)) is False
    mark_onboarding_completed("2.2.3", str(marker))
    assert onboarding_completed("2.2.3", str(marker)) is True
    assert onboarding_completed("2.2.4", str(marker)) is False
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["completed_version"] == "2.2.3"


def test_config_scoped_state_never_falls_back_to_real_user_marker(tmp_path):
    config = tmp_path / ".config/vocotype/ibus.json"
    marker = path_for_config(config)
    assert marker is not None
    mark_restart_required("配置已保存", config_path=config)

    assert load_restart_state_for_config(config)["required"] is True
    assert load_restart_state_for_config(tmp_path / "isolated.json") == {
        "required": False,
        "reasons": [],
    }


def test_apply_state_model_distinguishes_saved_pending_and_confirmed_states():
    current = apply_state_view_model({"required": False, "reasons": []})
    assert current["status"] == "current"
    assert current["show_banner"] is False
    assert current["footer"] == "✓ 已保存并生效"

    pending = apply_state_view_model(
        {
            "required": True,
            "reasons": ["输入法配置已保存", "麦克风或采样率配置已保存"],
            "config_path": "/private/path/ibus.json",
        }
    )
    assert pending["status"] == "pending"
    assert pending["can_restart"] is True
    assert "输入法配置已保存" in pending["detail"]
    assert "/private/path" not in json.dumps(pending, ensure_ascii=False)

    dirty = apply_state_view_model(
        {"required": True, "reasons": ["输入法配置已保存"]},
        dirty=True,
    )
    assert dirty["can_restart"] is False
    assert dirty["action_label"] == "请先保存当前修改"

    restarting = apply_state_view_model(
        {"required": True, "reasons": []},
        operation="restarting",
    )
    assert restarting["status"] == "restarting"
    assert restarting["can_restart"] is False
    failed = apply_state_view_model(
        {"required": True, "reasons": []},
        operation="failed",
    )
    assert failed["status"] == "failed"
    applied = apply_state_view_model(
        {"required": False, "reasons": []},
        operation="applied",
    )
    assert applied["status"] == "applied"
