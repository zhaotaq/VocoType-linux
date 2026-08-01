from __future__ import annotations

import json

from app import readiness


def _config(path, *, slm_enabled: bool = False):
    path.write_text(
        json.dumps(
            {
                "slm": {"enabled": slm_enabled},
                "assistant": {"enabled": slm_enabled},
            }
        ),
        encoding="utf-8",
    )


def _patch_healthy(monkeypatch):
    monkeypatch.setattr(
        readiness,
        "collect_status",
        lambda: {
            "active_engine": "vocotype",
            "vocotype_active": True,
        },
    )
    monkeypatch.setattr(readiness, "check_microphone", lambda: {"ok": True, "name": "mic"})
    monkeypatch.setattr(readiness, "inspect_installation", lambda **_: {"ok": True, "checks": {}})
    monkeypatch.setattr(
        readiness,
        "version_status",
        lambda *_: {"state": "current", "runtime_version": "2.3.0", "installed_version": "2.3.0"},
    )
    monkeypatch.setattr(readiness, "load_restart_state", lambda: {"required": False, "reasons": []})
    monkeypatch.setattr(readiness, "onboarding_completed", lambda *_: True)
    monkeypatch.setattr(
        readiness,
        "credential_status",
        lambda *_: {"configured": True, "source": "environment", "environment_name": "TEST_KEY"},
    )


def test_readiness_is_ready_without_exposing_credentials(tmp_path, monkeypatch):
    config = tmp_path / "ibus.json"
    _config(config)
    _patch_healthy(monkeypatch)

    result = readiness.collect_readiness(str(config), home=tmp_path)

    assert result["ready"] is True
    assert result["blocking"] == []
    assert result["checks"]["ibus"]["details"]["vocotype_active"] is True
    assert "TEST_KEY" in json.dumps(result)
    assert "secret" not in json.dumps(result).lower()

    model = readiness.readiness_view_model(result)
    report = readiness.format_readiness_report(result)
    assert model["title"] == "VoCoType 已准备好"
    assert [item["label"] for item in model["checks"]] == [
        "配置",
        "麦克风",
        "输入法状态",
        "安装文件",
        "软件版本",
        "重启状态",
        "AI 凭据",
    ]
    assert "✓ 麦克风：麦克风可用" in report
    assert "TEST_KEY" not in report


def test_readiness_blocks_enabled_slm_without_credential(tmp_path, monkeypatch):
    config = tmp_path / "ibus.json"
    _config(config, slm_enabled=True)
    _patch_healthy(monkeypatch)
    monkeypatch.setattr(
        readiness,
        "credential_status",
        lambda *_: {"configured": False, "source": "none", "environment_name": "TEST_KEY"},
    )

    result = readiness.collect_readiness(str(config), home=tmp_path)

    assert result["ready"] is False
    assert "credentials" in result["blocking"]
    assert result["checks"]["credentials"]["level"] == "error"
    model = readiness.readiness_view_model(result)
    report = readiness.format_readiness_report(result)
    assert model["level"] == "error"
    assert "还有 1 项需要处理" in report
    assert "× AI 凭据：已启用 SLM 但没有可用凭据" in report
    assert "API Key" in report


def test_readiness_human_model_guides_incomplete_onboarding_without_blocking(
    tmp_path,
    monkeypatch,
):
    config = tmp_path / "ibus.json"
    _config(config)
    _patch_healthy(monkeypatch)
    monkeypatch.setattr(readiness, "onboarding_completed", lambda *_: False)

    result = readiness.collect_readiness(str(config), home=tmp_path)
    model = readiness.readiness_view_model(result)

    assert result["ready"] is True
    assert model["title"] == "基础环境已就绪"
    assert model["onboarding_completed"] is False
    assert model["next_steps"] == ["确认上述项目后点击“完成首次设置”"]


def test_version_status_detects_source_update(tmp_path, monkeypatch):
    installed = tmp_path / ".local/share/vocotype/vocotype_version.py"
    installed.parent.mkdir(parents=True)
    installed.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    source = tmp_path / "source"
    source.mkdir()
    (source / "vocotype_version.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    monkeypatch.setenv("VOCOTYPE_SOURCE_ROOT", str(source))

    result = readiness.version_status(tmp_path)

    assert result["state"] == "update_available"
    assert result["source_version"] == "2.0.0"
