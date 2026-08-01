from __future__ import annotations

from app import diagnostics
from app.desktop_identity import (
    APPLICATION_ICON,
    APPLICATION_ID,
    DESKTOP_FILENAME,
    METAINFO_FILENAME,
)


def test_ipc_benchmark_is_bounded_and_nonblocking():
    result = diagnostics.benchmark_ipc(5000)
    assert result["count"] == 5000
    assert result["sent_count"] + result["would_block_count"] == 5000
    assert 0 <= result["would_block_rate"] <= 1
    assert result["median_ms"] >= 0
    assert result["p99_ms"] >= result["median_ms"]
    assert result["max_ms"] >= result["p99_ms"]


def test_performance_assessment_waits_for_real_samples(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "load_latency_summary",
        lambda: {
            "count": 2,
            "success_rate": 1.0,
            "modes": {"normal": 2},
            "by_mode": {
                "normal": {
                    "count": 2,
                    "success_rate": 1.0,
                    "latency_ms": {},
                }
            },
        },
    )
    result = diagnostics.collect_performance(required_modes=["normal"])
    assert result["assessment"]["status"] == "collecting"
    assert result["assessment"]["collecting_modes"] == ["normal"]
    assert result["assessment"]["mode_assessments"]["normal"]["remaining"] == 3
    assert "3" in result["assessment"]["actions"][0]
    assert "识别文字" in result["privacy"]


def test_performance_assessment_identifies_numeric_bottleneck(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "load_latency_summary",
        lambda: {
            "count": 5,
            "by_mode": {
                "normal": {
                    "count": 5,
                    "success_rate": 1.0,
                    "latency_ms": {
                        "capture": {"p95": 4},
                        "prepare": {"p95": 8},
                        "asr_wait": {"p95": 25},
                        "asr": {"p95": 420},
                        "slm": {"p95": 0},
                        "delivery": {"p95": 2},
                        "total": {"p95": 460},
                    },
                }
            },
        },
    )
    result = diagnostics.collect_performance(required_modes=["normal"])
    assessment = result["assessment"]
    assert assessment["status"] == "ready"
    assert assessment["coverage_complete"] is True
    assert assessment["bottleneck_mode"] == "normal"
    assert assessment["bottleneck"] == "asr"
    assert assessment["bottleneck_p95_ms"] == 420.0
    assert assessment["actions"] == []


def test_performance_assessment_does_not_hide_missing_mode_with_total_count(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "load_latency_summary",
        lambda: {
            "count": 25,
            "by_mode": {
                "normal": {
                    "count": 25,
                    "success_rate": 1.0,
                    "latency_ms": {"asr": {"p95": 200}, "total": {"p95": 250}},
                }
            },
        },
    )

    result = diagnostics.collect_performance(required_modes=["normal", "submit"])
    assessment = result["assessment"]
    assert assessment["status"] == "collecting"
    assert assessment["coverage_complete"] is False
    assert assessment["collecting_modes"] == ["submit"]
    assert assessment["mode_assessments"]["submit"]["status"] == "untested"
    assert assessment["mode_assessments"]["submit"]["remaining"] == 5


def test_performance_assessment_only_requires_enabled_assistant_modes(monkeypatch, tmp_path):
    config_path = tmp_path / "ibus.json"
    config_path.write_text('{"assistant":{"enabled":false}}\n', encoding="utf-8")
    monkeypatch.setattr(diagnostics, "_config_path", lambda: config_path)
    monkeypatch.setattr(
        diagnostics,
        "load_latency_summary",
        lambda: {"count": 0, "by_mode": {}},
    )
    without_assistant = diagnostics.collect_performance()["assessment"]
    assert without_assistant["required_modes"] == ["normal", "long", "submit"]

    config_path.write_text('{"assistant":{"enabled":true}}\n', encoding="utf-8")
    with_assistant = diagnostics.collect_performance()["assessment"]
    assert with_assistant["required_modes"] == [
        "normal",
        "long",
        "submit",
        "ask",
        "translate",
    ]


def test_performance_assessment_quarantines_legacy_evidence(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "load_latency_summary",
        lambda: {
            "runtime_version": "2.4.0-rc.1",
            "stored_runtime_version": "",
            "sample_scope": "legacy_unversioned",
            "ignored_sample_count": 15,
            "count": 0,
            "by_mode": {},
        },
    )

    assessment = diagnostics.collect_performance(required_modes=["normal"])["assessment"]
    assert assessment["status"] == "collecting"
    assert assessment["sample_scope"] == "legacy_unversioned"
    assert assessment["ignored_sample_count"] == 15
    assert "旧版本统计已隔离" in assessment["message"]
    assert assessment["actions"][0].startswith("已排除 15 条")


def test_performance_assessment_flags_success_and_latency_budget(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "load_latency_summary",
        lambda: {
            "count": 5,
            "by_mode": {
                "submit": {
                    "count": 5,
                    "success_rate": 0.8,
                    "latency_ms": {
                        "asr": {"p95": 900},
                        "delivery": {"p95": 20},
                        "total": {"p95": 1_200},
                    },
                }
            },
        },
    )

    assessment = diagnostics.collect_performance(required_modes=["submit"])["assessment"]
    mode = assessment["mode_assessments"]["submit"]
    assert assessment["status"] == "needs_attention"
    assert assessment["needs_attention_modes"] == ["submit"]
    assert mode["success_rate"] == 0.8
    assert {item["stage"] for item in mode["budget_breaches"]} == {"asr", "total"}
    assert any("成功率" in action for action in assessment["actions"])
    assert any("asr、total" in action for action in assessment["actions"])


def test_performance_report_is_human_readable_and_privacy_preserving():
    result = {
        "privacy": "仅保存数字，不保存识别文字",
        "assessment": {
            "status": "collecting",
            "message": "需要补齐模式样本",
            "required_modes": ["normal", "submit"],
            "mode_assessments": {
                "normal": {
                    "label": "Alt+1 普通输入",
                    "status": "ready",
                    "count": 5,
                    "sample_target": 5,
                    "success_rate": 1.0,
                    "total_p95_ms": 380,
                    "bottleneck": "asr",
                    "bottleneck_p95_ms": 310,
                },
                "submit": {
                    "label": "Alt+3 自动发送",
                    "status": "untested",
                    "count": 0,
                    "sample_target": 5,
                },
            },
            "actions": ["再完成 5 次 Alt+3 真实会话"],
        },
    }

    report = diagnostics.format_performance_report(result)
    assert "语音体验验收：正在收集真实样本" in report
    assert "Alt+1 普通输入：5/5 次 · 成功 100%" in report
    assert "语音识别 310ms" in report
    assert "Alt+3 自动发送：0/5 次 · 尚无真实会话样本" in report
    assert "再完成 5 次 Alt+3 真实会话" in report
    assert "不保存识别文字" in report


def test_performance_cli_uses_friendly_report_unless_json(monkeypatch, capsys):
    monkeypatch.setattr(
        diagnostics,
        "collect_performance",
        lambda: {
            "privacy": "数字统计",
            "assessment": {
                "status": "ready",
                "message": "已达标",
                "required_modes": [],
                "mode_assessments": {},
                "actions": [],
            },
        },
    )
    assert diagnostics.main(["performance"]) == 0
    output = capsys.readouterr().out
    assert "语音体验验收：基础指标已达标" in output
    assert "assessment:" not in output


def test_asr_status_does_not_load_model_or_expose_hotwords(monkeypatch, tmp_path):
    config = tmp_path / "ibus.json"
    config.write_text('{"asr":{"hotword":"PrivateTerm"}}\n', encoding="utf-8")
    monkeypatch.setattr(diagnostics, "_config_path", lambda: config)
    monkeypatch.setattr(
        diagnostics,
        "collect_asr_capabilities",
        lambda effective: {
            "configured_hotword_count": 1,
            "hotword_supported": False,
        },
    )

    result = diagnostics.collect_asr_status()
    assert result["ok"] is True
    assert result["capabilities"]["configured_hotword_count"] == 1
    assert "PrivateTerm" not in str(result)


def test_live_asr_benchmark_wrapper_is_explicit_and_forwards_reference(monkeypatch):
    captured = {}

    def _fake_capture(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "privacy": "temporary sample deleted"}

    monkeypatch.setattr(diagnostics, "capture_and_benchmark_asr", _fake_capture)
    result = diagnostics.run_live_asr_benchmark(
        duration_ms=4200,
        reference="测试原文",
        model_ids=["iic/test"],
        include_cached=False,
        repeat=2,
    )

    assert result["ok"] is True
    assert captured == {
        "duration_ms": 4200,
        "reference": "测试原文",
        "model_ids": ["iic/test"],
        "include_cached": False,
        "repeat": 2,
        "show_text": False,
    }


def test_live_asr_benchmark_cli_never_runs_without_explicit_command(monkeypatch, capsys):
    captured = {}

    def _fake_live(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "privacy": "deleted"}

    monkeypatch.setattr(diagnostics, "run_live_asr_benchmark", _fake_live)
    exit_code = diagnostics.main(
        [
            "asr-live-benchmark",
            "--sample-duration-ms",
            "4500",
            "--reference",
            "测试原文",
            "--model-id",
            "iic/test-model",
        ]
    )

    assert exit_code == 0
    assert captured["duration_ms"] == 4500
    assert captured["reference"] == "测试原文"
    assert captured["model_ids"] == ["iic/test-model"]
    assert captured["include_cached"] is False
    assert "privacy" in capsys.readouterr().out


def test_doctor_only_requires_overlay_service_when_overlay_is_requested(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "collect_status",
        lambda: {
            "config_error": "",
            "active_engine": "vocotype",
            "status_style": "notification",
            "overlay_service_active": False,
        },
    )
    monkeypatch.setattr(diagnostics, "check_microphone", lambda: {"ok": True})
    result = diagnostics.doctor()
    assert result["checks"] == {
        "config": True,
        "ibus_session": True,
        "microphone": True,
        "status_style": True,
    }


def test_doctor_accepts_another_active_ibus_engine(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "collect_status",
        lambda: {
            "config_error": "",
            "active_engine": "xkb:us::eng",
            "status_style": "notification",
            "overlay_service_active": False,
        },
    )
    monkeypatch.setattr(diagnostics, "check_microphone", lambda: {"ok": True})
    result = diagnostics.doctor()
    assert result["checks"]["ibus_session"] is True


def test_doctor_reports_missing_overlay_service_for_opt_in_style(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "collect_status",
        lambda: {
            "config_error": "",
            "active_engine": "vocotype",
            "status_style": "overlay",
            "overlay_service_active": False,
        },
    )
    monkeypatch.setattr(diagnostics, "check_microphone", lambda: {"ok": True})
    result = diagnostics.doctor()
    assert result["checks"]["overlay_service"] is False


def test_installation_verification_catches_launcher_python_without_gi(tmp_path):
    launcher = tmp_path / "ibus-engine-vocotype"
    launcher.write_text(
        "#!/bin/bash\nPYTHON=/bin/false\nexec \"$PYTHON\"\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    ok, warning = diagnostics._check_launcher_runtime(launcher)

    assert ok is False
    assert "PyGObject" in warning or "运行时" in warning


def _write_fake_install(home, *, component_exec: str | None = None):
    install_root = home / ".local/share/vocotype"
    for relative in (
        "app/about_view.py",
        "app/config.py",
        "app/audio_capture.py",
        "app/asr_benchmark.py",
        "app/asr_capabilities.py",
        "app/asr_sample.py",
        "app/correction_capture.py",
        "app/correction_preview.py",
        "app/diagnostics.py",
        "app/diagnostics_view.py",
        "app/desktop_identity.py",
        "app/dictation_history.py",
        "app/history_view.py",
        "app/deployment.py",
        "app/endpoint_detection.py",
        "app/latency_metrics.py",
        "app/microphone_probe.py",
        "app/readiness.py",
        "app/restart_state.py",
        "app/settings_app.py",
        "app/support_report.py",
        "app/voice_test.py",
        "ibus/main.py",
        "ibus/engine.py",
        "vocotype_version.py",
    ):
        path = install_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("VALUE = 1\n", encoding="utf-8")

    libexec = home / ".local/libexec"
    libexec.mkdir(parents=True)
    engine_launcher = libexec / "ibus-engine-vocotype"
    engine_launcher.write_text('#!/bin/bash\nexec "$PYTHON" engine.py "$@"\n', encoding="utf-8")
    engine_launcher.chmod(0o755)
    settings_launcher = libexec / "vocotype-settings"
    settings_launcher.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    settings_launcher.chmod(0o755)

    desktop = home / ".local/share/applications" / DESKTOP_FILENAME
    desktop.parent.mkdir(parents=True)
    desktop.write_text(
        "[Desktop Entry]\n"
        f"Exec={settings_launcher}\n"
        f"Icon={APPLICATION_ICON}\n"
        f"StartupWMClass={APPLICATION_ID}\n",
        encoding="utf-8",
    )
    icon = (
        home
        / ".local/share/icons/hicolor/scalable/apps"
        / f"{APPLICATION_ICON}.svg"
    )
    icon.parent.mkdir(parents=True)
    icon.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"/>\n',
        encoding="utf-8",
    )
    metainfo = home / ".local/share/metainfo" / METAINFO_FILENAME
    metainfo.parent.mkdir(parents=True)
    metainfo.write_text(
        "<component type='desktop-application'>"
        f"<id>{APPLICATION_ID}</id>"
        "<project_license>GPL-3.0-only</project_license>"
        f"<launchable type='desktop-id'>{DESKTOP_FILENAME}</launchable>"
        f"<icon type='stock'>{APPLICATION_ICON}</icon>"
        "</component>\n",
        encoding="utf-8",
    )

    component = home / "system/vocotype.xml"
    component.parent.mkdir(parents=True)
    component.write_text(
        "<component>"
        f"<exec>{component_exec or engine_launcher} --ibus</exec>"
        "<engines><engine><name>vocotype</name></engine></engines>"
        "</component>",
        encoding="utf-8",
    )
    return component


def test_installation_verification_accepts_complete_private_install(tmp_path):
    component = _write_fake_install(tmp_path)
    config_dir = tmp_path / ".config/vocotype"
    config_dir.mkdir(parents=True)
    config = config_dir / "ibus.json"
    config.write_text("{}\n", encoding="utf-8")
    config.chmod(0o600)

    result = diagnostics.inspect_installation(tmp_path, component)

    assert result["ok"] is True
    assert all(result["checks"].values())
    assert result["warnings"] == []


def test_installation_verification_reports_component_and_permission_damage(tmp_path):
    component = _write_fake_install(tmp_path, component_exec="/wrong/launcher")
    config_dir = tmp_path / ".config/vocotype"
    config_dir.mkdir(parents=True)
    secret = config_dir / "secrets.json"
    secret.write_text("{}\n", encoding="utf-8")
    secret.chmod(0o644)

    result = diagnostics.inspect_installation(tmp_path, component)

    assert result["ok"] is False
    assert result["checks"]["ibus_component"] is False
    assert result["checks"]["private_state"] is False
