from __future__ import annotations

import os
import subprocess
from pathlib import Path
import tomllib

from vocotype_version import __version__


ROOT = Path(__file__).resolve().parents[1]


def _seed_upgrade_baseline(home: Path) -> None:
    install = home / ".local/share/vocotype"
    for relative in (
        "app/asr_benchmark.py",
        "app/asr_capabilities.py",
        "app/config.py",
        "app/diagnostics.py",
        "app/deployment.py",
        "app/endpoint_detection.py",
        "app/latency_metrics.py",
        "app/microphone_probe.py",
        "app/readiness.py",
        "app/restart_state.py",
        "ibus/main.py",
        "ibus/engine.py",
    ):
        target = install / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VERSION = 'old'\n", encoding="utf-8")
    (install / "vocotype_version.py").write_text(
        "__version__ = '2.3.7'\n",
        encoding="utf-8",
    )


def test_ibus_installer_migrates_existing_credentials_before_rewrite():
    text = (ROOT / "scripts/install-ibus.sh").read_text(encoding="utf-8")
    migrate_pos = text.index("migrate_inline_api_key")
    write_pos = text.index("write_slm_config_json \\")
    assert migrate_pos < write_pos


def test_ibus_installer_does_not_pass_new_key_as_python_argv():
    text = (ROOT / "scripts/install-ibus.sh").read_text(encoding="utf-8")
    assert '<< \'PY\' 3<<<"$api_key"' in text
    assert '"$enable_thinking" "$api_key" <<' not in text
    assert '"api_key": api_key' not in text
    assert "write_secret(secret_path" in text


def test_ibus_installer_uses_atomic_owner_only_config_store():
    text = (ROOT / "scripts/install-ibus.sh").read_text(encoding="utf-8")
    assert "UserConfigStore(target).save(cfg)" in text
    assert 'with open(target, "w"' not in text


def test_ibus_installer_uses_unique_component_staging_and_quoted_launcher():
    text = (ROOT / "scripts/install-ibus.sh").read_text(encoding="utf-8")
    assert 'mktemp "${TMPDIR:-/tmp}/vocotype.xml.XXXXXX"' in text
    assert 'sudo install -m 0644 "$TEMP_COMPONENT"' in text
    assert '"/tmp/vocotype.xml"' not in text
    deployment = (ROOT / "app/deployment.py").read_text(encoding="utf-8")
    assert 'exec "$PYTHON" "$VOCOTYPE_HOME/ibus/main.py" "$@"' in deployment


def test_ibus_installer_preflights_and_transactionally_deploys_before_verification():
    text = (ROOT / "scripts/install-ibus.sh").read_text(encoding="utf-8")
    preflight_pos = text.index("--preflight")
    deploy_pos = text.index('--install-dir "$INSTALL_DIR"')
    verify_pos = text.index("app.diagnostics verify-install")
    complete_pos = text.index("=== 安装完成 ===")
    assert preflight_pos < deploy_pos < verify_pos < complete_pos
    assert "restore_component" in text


def test_desktop_identity_resources_are_cached_and_removed_consistently():
    identity = "io.github.LeonardNJU.VocoType"
    deployment = (ROOT / "app/deployment.py").read_text(encoding="utf-8")
    assert "application_icon" in deployment
    assert "appstream_metadata" in deployment
    assert "legacy_desktop_entry" in deployment

    for relative in (
        "scripts/install-ibus.sh",
        "scripts/upgrade-ibus.sh",
        "scripts/rollback-ibus.sh",
        "scripts/uninstall-ibus.sh",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "update-desktop-database" in source
        assert "gtk-update-icon-cache" in source

    uninstaller = (ROOT / "scripts/uninstall-ibus.sh").read_text(encoding="utf-8")
    assert f"{identity}.desktop" in uninstaller
    assert f"{identity}.svg" in uninstaller
    assert f"{identity}.metainfo.xml" in uninstaller
    assert "vocotype-settings.desktop" in uninstaller


def test_upgrade_runs_release_artifact_check_before_any_snapshot_or_replacement():
    text = (ROOT / "scripts/upgrade-ibus.sh").read_text(encoding="utf-8")
    artifact_pos = text.index("check-release-artifact.py")
    snapshot_pos = text.index("--create-rollback")
    component_pos = text.index('component_install "$TEMP_COMPONENT"')
    assert artifact_pos < snapshot_pos < component_pos


def test_upgrade_script_defaults_to_read_only_plan(tmp_path: Path):
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    component = tmp_path / "component/vocotype.xml"
    result = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/upgrade-ibus.sh"),
            "--project-dir",
            str(ROOT),
            "--python",
            str(ROOT / ".venv/bin/python"),
            "--component",
            str(component),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    assert "未执行任何写入" in result.stdout
    assert not component.exists()


def test_upgrade_script_writes_component_before_user_deployment_and_completes(tmp_path: Path):
    """The write path must work with an unprivileged user component target."""
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    component = tmp_path / "component/vocotype.xml"
    component.parent.mkdir(parents=True)
    component.write_text("old-component\n", encoding="utf-8")
    _seed_upgrade_baseline(tmp_path)

    result = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/upgrade-ibus.sh"),
            "--project-dir",
            str(ROOT),
            "--python",
            str(ROOT / ".venv/bin/python"),
            "--component",
            str(component),
            "--yes",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stdout
    assert "升级完成" in result.stdout
    assert f"<version>{__version__}</version>" in component.read_text(encoding="utf-8")
    assert (tmp_path / ".local/share/vocotype/app/diagnostics.py").is_file()
    assert (tmp_path / ".local/libexec/ibus-engine-vocotype").is_file()
    assert (tmp_path / ".local/state/vocotype/restart-required.json").is_file()
    bundles = [
        path
        for path in (tmp_path / ".local/state/vocotype/rollback").iterdir()
        if not path.name.startswith(".")
    ]
    assert len(bundles) == 1
    assert (bundles[0] / "manifest.json").is_file()


def test_rollback_script_previews_then_restores_post_success_upgrade(tmp_path: Path):
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    component = tmp_path / "component/vocotype.xml"
    component.parent.mkdir(parents=True)
    component.write_text("old-component\n", encoding="utf-8")
    _seed_upgrade_baseline(tmp_path)
    common = [
        "--project-dir",
        str(ROOT),
        "--python",
        str(ROOT / ".venv/bin/python"),
        "--component",
        str(component),
    ]
    upgraded = subprocess.run(
        ["bash", str(ROOT / "scripts/upgrade-ibus.sh"), *common, "--yes"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        check=False,
    )
    assert upgraded.returncode == 0, upgraded.stdout
    bundle = next(
        path
        for path in (tmp_path / ".local/state/vocotype/rollback").iterdir()
        if not path.name.startswith(".")
    )
    candidate_component = component.read_text(encoding="utf-8")

    preview = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/rollback-ibus.sh"),
            *common,
            "--bundle",
            str(bundle),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        check=False,
    )
    assert preview.returncode == 0, preview.stdout
    assert "未执行任何写入" in preview.stdout
    assert component.read_text(encoding="utf-8") == candidate_component
    assert (tmp_path / ".local/share/vocotype/app/diagnostics.py").is_file()

    restored = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/rollback-ibus.sh"),
            *common,
            "--bundle",
            str(bundle),
            "--yes",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        check=False,
    )
    assert restored.returncode == 0, restored.stdout
    assert "回滚完成" in restored.stdout
    assert component.read_text(encoding="utf-8") == "old-component\n"
    assert (
        tmp_path / ".local/share/vocotype/app/config.py"
    ).read_text(encoding="utf-8") == "VERSION = 'old'\n"
    assert not (tmp_path / ".local/share/vocotype/app/asr_sample.py").exists()
    assert not (tmp_path / ".local/libexec/ibus-engine-vocotype").exists()


def test_dev_guard_uses_isolated_home_and_preserves_production_state():
    guard = ROOT / "scripts/dev-guard.sh"
    result = subprocess.run(
        [
            "bash",
            str(guard),
            "--",
            "bash",
            "-c",
            (
                'test "$HOME" != "$VOCOTYPE_PRODUCTION_HOME" '
                '&& test "$GSETTINGS_BACKEND" = "memory" '
                '&& test "$GTK_IM_MODULE" = "none" '
                '&& test "$QT_IM_MODULE" = "none" '
                '&& test "$XMODIFIERS" = "@im=none" '
                '&& touch "$HOME/dev-guard-probe"'
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )

    assert result.returncode == 0, result.stdout
    assert "生产输入源、安装副本、配置和 Overlay 状态均未变化" in result.stdout


def test_dev_guard_can_run_gtk_checks_on_a_private_display():
    guard = ROOT / "scripts/dev-guard.sh"
    result = subprocess.run(
        [
            "bash",
            str(guard),
            "--private-display",
            "--",
            "bash",
            "-c",
            (
                'test -z "${DISPLAY:-}" '
                '&& test -z "${WAYLAND_DISPLAY:-}" '
                '&& test "$GDK_BACKEND" = "broadway" '
                '&& test -n "$BROADWAY_DISPLAY"'
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )

    assert result.returncode == 0, result.stdout
    assert "生产输入源、安装副本、配置和 Overlay 状态均未变化" in result.stdout


def test_release_gate_is_read_only_and_runs_dev_guard_before_upgrade_plan():
    text = (ROOT / "scripts/release-gate.sh").read_text(encoding="utf-8")
    test_pos = text.index('"$SCRIPT_DIR/dev-guard.sh"')
    artifact_pos = text.index("check-release-artifact.py")
    lab_pos = text.index('candidate-lab.sh" --smoke --yes')
    plan_pos = text.index("app.diagnostics upgrade-plan")
    assert test_pos < artifact_pos < lab_pos < plan_pos
    assert "upgrade-ibus.sh --yes" not in text
    assert "ibus restart" not in text


def test_wheel_declares_builtin_prompts_and_standard_license_metadata():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["license"] == "GPL-3.0-only"
    assert project["project"]["license-files"] == ["LICENSE"]
    assert project["tool"]["setuptools"]["package-data"]["app"] == ["prompts/*.txt"]
    desktop_data = project["tool"]["setuptools"]["data-files"]
    assert "share/applications" in desktop_data
    assert "share/metainfo" in desktop_data
    assert "share/icons/hicolor/scalable/apps" in desktop_data
    checker = ROOT / "scripts/check-release-artifact.py"
    assert checker.is_file() and os.access(checker, os.X_OK)


def test_faq_prefers_bounded_diagnostics_over_destructive_repairs():
    text = (ROOT / "docs/FAQ.md").read_text(encoding="utf-8")
    assert text.count("### Python 版本必须是") == 0
    assert "rm -rf" not in text
    assert "sudo cp" not in text
    assert "ibus-daemon -drx" not in text
    assert "vocotype-diagnostics verify-install" in text
    assert "scripts/candidate-lab.sh --smoke --yes" in text
    assert "不要为了修复 IBus 去安装、启动或切换 Fcitx5" in text


def test_rollback_script_is_preview_only_by_default_and_requires_explicit_restart():
    text = (ROOT / "scripts/rollback-ibus.sh").read_text(encoding="utf-8")
    assert "--latest-rollback" in text
    assert "--rollback-plan" in text
    assert 'if [ "$CONFIRM" != "1" ]' in text
    assert "--restore-rollback" in text
    assert 'if [ "$RESTART" = "1" ]' in text
    assert "PRE_ROLLBACK_BUNDLE" in text


def _run_ibus_uninstaller(home: Path, level: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["VOCOTYPE_SYSTEM_COMPONENT"] = str(home / "system/vocotype.xml")
    return subprocess.run(
        ["bash", str(ROOT / "scripts/uninstall-ibus.sh")],
        input=f"{level}\ny\n",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        check=False,
    )


def _fake_ibus_install(home: Path) -> None:
    (home / ".local/share/vocotype/app").mkdir(parents=True)
    (home / ".local/share/vocotype/ibus").mkdir(parents=True)
    (home / ".local/share/vocotype/.venv").mkdir(parents=True)
    (home / ".local/share/vocotype/model").mkdir(parents=True)
    (home / ".local/share/vocotype/vocotype_version.py").write_text("", encoding="utf-8")
    (home / ".local/share/ibus/component").mkdir(parents=True)
    (home / ".local/share/ibus/component/vocotype.xml").write_text("", encoding="utf-8")
    (home / ".local/libexec").mkdir(parents=True)
    (home / ".local/libexec/ibus-engine-vocotype").write_text("", encoding="utf-8")
    (home / ".local/libexec/vocotype-settings").write_text("", encoding="utf-8")
    (home / ".config/vocotype").mkdir(parents=True)
    (home / ".config/vocotype/ibus.json").write_text("{}\n", encoding="utf-8")
    (home / ".config/vocotype/secrets.json").write_text("{}\n", encoding="utf-8")


def test_quick_uninstall_preserves_user_config_venv_and_models(tmp_path: Path):
    _fake_ibus_install(tmp_path)
    result = _run_ibus_uninstaller(tmp_path, "1")

    assert result.returncode == 0, result.stdout
    assert not (tmp_path / ".local/share/vocotype/app").exists()
    assert not (tmp_path / ".local/share/vocotype/ibus").exists()
    assert (tmp_path / ".local/share/vocotype/.venv").is_dir()
    assert (tmp_path / ".local/share/vocotype/model").is_dir()
    assert (tmp_path / ".config/vocotype/ibus.json").is_file()
    assert (tmp_path / ".config/vocotype/secrets.json").is_file()


def test_full_uninstall_removes_user_config(tmp_path: Path):
    _fake_ibus_install(tmp_path)
    result = _run_ibus_uninstaller(tmp_path, "2")

    assert result.returncode == 0, result.stdout
    assert not (tmp_path / ".local/share/vocotype").exists()
    assert not (tmp_path / ".config/vocotype").exists()
