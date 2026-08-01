from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import stat

import pytest

from app.deployment import (
    DeploymentPaths,
    build_upgrade_plan,
    create_rollback_bundle,
    deploy_user_artifacts,
    latest_rollback_bundle,
    preflight_project,
    restore_rollback_bundle,
    rollback_bundle_plan,
)
from app.desktop_identity import (
    APPLICATION_ICON,
    APPLICATION_ID,
    DESKTOP_FILENAME,
    LEGACY_DESKTOP_FILENAME,
    METAINFO_FILENAME,
)


def _fake_project(root: Path) -> Path:
    project = root / "project"
    for relative in (
        "app/__init__.py",
        "app/about_view.py",
        "app/config.py",
        "app/audio_capture.py",
        "app/asr_benchmark.py",
        "app/asr_capabilities.py",
        "app/asr_sample.py",
        "app/candidate_lab.py",
        "app/candidate_lab_editor.py",
        "app/candidate_lab_session.py",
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
        "app/rule_editor.py",
        "app/settings_state.py",
        "app/settings_preview.py",
        "app/settings_app.py",
        "app/support_report.py",
        "app/voice_test.py",
        "ibus/__init__.py",
        "ibus/main.py",
        "ibus/engine.py",
        "scripts/rollback-ibus.sh",
        "scripts/candidate-lab.sh",
        "scripts/check-release-artifact.py",
        "scripts/release-gate.sh",
        "scripts/upgrade-ibus.sh",
        "vocotype_version.py",
    ):
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "__version__ = '2.3.0'\n" if relative == "vocotype_version.py" else "VERSION = 'new'\n",
            encoding="utf-8",
        )
    desktop = project / "data" / DESKTOP_FILENAME
    desktop.parent.mkdir(parents=True)
    desktop.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=VoCoType\n"
        "Exec=vocotype-settings\n"
        f"Icon={APPLICATION_ICON}\n"
        f"StartupWMClass={APPLICATION_ID}\n",
        encoding="utf-8",
    )
    metainfo = project / "data" / METAINFO_FILENAME
    metainfo.write_text(
        "<component type='desktop-application'>"
        f"<id>{APPLICATION_ID}</id>"
        "<project_license>GPL-3.0-only</project_license>"
        f"<launchable type='desktop-id'>{DESKTOP_FILENAME}</launchable>"
        f"<icon type='stock'>{APPLICATION_ICON}</icon>"
        "<releases><release version='2.3.0'/></releases>"
        "</component>\n",
        encoding="utf-8",
    )
    icon = (
        project
        / "data/icons/hicolor/scalable/apps"
        / f"{APPLICATION_ICON}.svg"
    )
    icon.parent.mkdir(parents=True)
    icon.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"/>\n',
        encoding="utf-8",
    )
    component = project / "data/ibus/vocotype.xml.in"
    component.parent.mkdir(parents=True)
    component.write_text("<component/>\n", encoding="utf-8")
    for script in (
        project / "scripts/check-release-artifact.py",
        project / "scripts/candidate-lab.sh",
        project / "scripts/release-gate.sh",
        project / "scripts/rollback-ibus.sh",
        project / "scripts/upgrade-ibus.sh",
    ):
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        script.chmod(0o755)
    return project


def _paths(tmp_path: Path, project: Path) -> DeploymentPaths:
    home = tmp_path / "home"
    return DeploymentPaths(
        project_dir=project,
        install_dir=home / ".local/share/vocotype",
        libexec_dir=home / ".local/libexec",
        applications_dir=home / ".local/share/applications",
        python="/opt/VoCoType Python/bin/python",
    )


def test_transactional_deployment_replaces_whole_tree_and_quotes_python(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    old_app = paths.install_dir / "app"
    old_app.mkdir(parents=True)
    (old_app / "stale.py").write_text("old = True\n", encoding="utf-8")
    (paths.install_dir / ".venv").mkdir(parents=True)

    result = deploy_user_artifacts(paths)

    assert result["ok"] is True
    assert not (old_app / "stale.py").exists()
    assert (old_app / "diagnostics.py").is_file()
    assert (paths.install_dir / ".venv").is_dir()
    launcher = (paths.libexec_dir / "ibus-engine-vocotype").read_text(encoding="utf-8")
    assert "PYTHON='/opt/VoCoType Python/bin/python'" in launcher
    assert 'exec "$PYTHON"' in launcher
    assert (paths.applications_dir / DESKTOP_FILENAME).is_file()
    assert "NoDisplay=true" in (
        paths.applications_dir / LEGACY_DESKTOP_FILENAME
    ).read_text(encoding="utf-8")
    assert (
        paths.applications_dir.parent
        / "icons/hicolor/scalable/apps"
        / f"{APPLICATION_ICON}.svg"
    ).is_file()
    assert (
        paths.applications_dir.parent / "metainfo" / METAINFO_FILENAME
    ).is_file()


def test_deployment_preserves_virtualenv_symlink_in_launcher(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    venv_python = tmp_path / "venv/bin/python"
    venv_python.parent.mkdir(parents=True)
    real_python = tmp_path / "python-real"
    real_python.write_text("", encoding="utf-8")
    real_python.chmod(0o755)
    venv_python.symlink_to(real_python)
    paths = DeploymentPaths(
        project_dir=paths.project_dir,
        install_dir=paths.install_dir,
        libexec_dir=paths.libexec_dir,
        applications_dir=paths.applications_dir,
        python=str(venv_python),
    )

    deploy_user_artifacts(paths)

    launcher = (paths.libexec_dir / "ibus-engine-vocotype").read_text(encoding="utf-8")
    assert f"PYTHON={venv_python}" in launcher
    assert f"PYTHON={real_python}" not in launcher


def test_desktop_launcher_quotes_user_paths_with_spaces(tmp_path):
    project = _fake_project(tmp_path)
    home = tmp_path / "home with spaces"
    paths = DeploymentPaths(
        project_dir=project,
        install_dir=home / ".local/share/vocotype",
        libexec_dir=home / ".local/libexec",
        applications_dir=home / ".local/share/applications",
        python="/opt/VoCoType Python/bin/python",
    )

    deploy_user_artifacts(paths)

    desktop = (paths.applications_dir / DESKTOP_FILENAME).read_text(encoding="utf-8")
    exec_value = next(
        line.split("=", 1)[1]
        for line in desktop.splitlines()
        if line.startswith("Exec=")
    )
    assert shlex.split(exec_value) == [str(paths.libexec_dir / "vocotype-settings")]


def test_transactional_deployment_restores_every_target_on_failure(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    old_app = paths.install_dir / "app"
    old_ibus = paths.install_dir / "ibus"
    old_app.mkdir(parents=True)
    old_ibus.mkdir(parents=True)
    (old_app / "old.py").write_text("old = True\n", encoding="utf-8")
    (old_ibus / "old.py").write_text("old = True\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="injected"):
        deploy_user_artifacts(paths, fail_after=2)

    assert (old_app / "old.py").is_file()
    assert (old_ibus / "old.py").is_file()
    assert not (old_app / "diagnostics.py").exists()
    assert not (old_ibus / "engine.py").exists()


def test_desktop_identity_resources_roll_back_as_one_transaction(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    old_resources = {
        paths.applications_dir / DESKTOP_FILENAME: b"old desktop\n",
        paths.applications_dir / LEGACY_DESKTOP_FILENAME: b"old legacy\n",
        paths.applications_dir.parent
        / "icons/hicolor/scalable/apps"
        / f"{APPLICATION_ICON}.svg": b"old icon\n",
        paths.applications_dir.parent
        / "metainfo"
        / METAINFO_FILENAME: b"old metadata\n",
    }
    for path, content in old_resources.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    with pytest.raises(RuntimeError, match="injected"):
        deploy_user_artifacts(paths, fail_after=9)

    assert {path: path.read_bytes() for path in old_resources} == old_resources


def test_preflight_reports_syntax_damage_without_deploying(tmp_path):
    project = _fake_project(tmp_path)
    (project / "ibus/engine.py").write_text("def broken(:\n", encoding="utf-8")

    result = preflight_project(project)

    assert result["ok"] is False
    assert result["syntax_errors"]


def test_upgrade_plan_is_read_only_and_lists_preserved_user_data(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    paths.install_dir.mkdir(parents=True)
    (paths.install_dir / "vocotype_version.py").write_text(
        "__version__ = '2.2.2'\n",
        encoding="utf-8",
    )
    stale = paths.install_dir / "app/stale.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("old\n", encoding="utf-8")
    (paths.install_dir / ".venv").mkdir()

    plan = build_upgrade_plan(paths)

    assert plan["ok"] is True
    assert plan["writes_performed"] is False
    assert plan["version_change"] == {
        "from": "2.2.2",
        "to": "2.3.0",
        "changed": True,
        "advances": True,
    }
    replace_paths = {item["path"] for item in plan["replace"]}
    assert str(paths.install_dir / "app") in replace_paths
    preserve = {item["path"] for item in plan["preserve"]}
    assert str(paths.install_dir / ".venv") in preserve
    assert plan["current_installation"]["complete"] is False
    assert stale.read_text(encoding="utf-8") == "old\n"
    assert plan["release_gate"]["ready"] is False
    assert "current_installation_complete" in plan["release_gate"]["blocking"]
    assert plan["release_gate"]["writes_performed"] is False


def test_upgrade_plan_blocks_changed_core_artifacts_with_unchanged_version(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    paths.install_dir.mkdir(parents=True)
    (paths.install_dir / "app").mkdir()
    (paths.install_dir / "ibus").mkdir()
    (paths.install_dir / "app/config.py").write_text("old = True\n", encoding="utf-8")
    (paths.install_dir / "ibus/engine.py").write_text("old = True\n", encoding="utf-8")
    (paths.install_dir / "vocotype_version.py").write_text(
        "__version__ = '2.3.0'\n",
        encoding="utf-8",
    )
    (project / "vocotype_version.py").write_text(
        "__version__ = '2.3.0'\n",
        encoding="utf-8",
    )

    plan = build_upgrade_plan(paths)

    assert plan["fingerprints"]["artifact_changed"] is True
    assert plan["release_gate"]["checks"]["version_hygiene"] is False
    assert "version_hygiene" in plan["release_gate"]["blocking"]


def test_upgrade_plan_blocks_version_downgrade_even_when_name_changes(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    _seed_old_install(paths, tmp_path / "component/vocotype.xml")
    (project / "vocotype_version.py").write_text(
        "__version__ = '2.3.6'\n",
        encoding="utf-8",
    )
    for relative in (
        "app/asr_benchmark.py",
        "app/asr_capabilities.py",
        "app/diagnostics.py",
        "app/deployment.py",
        "app/endpoint_detection.py",
        "app/latency_metrics.py",
        "app/microphone_probe.py",
        "app/readiness.py",
        "app/restart_state.py",
    ):
        target = paths.install_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("old = True\n", encoding="utf-8")

    plan = build_upgrade_plan(paths)

    assert plan["version_change"]["changed"] is True
    assert plan["version_change"]["advances"] is False
    assert plan["release_gate"]["checks"]["version_hygiene"] is False


def _seed_old_install(paths: DeploymentPaths, component: Path) -> None:
    for relative in ("app", "ibus"):
        target = paths.install_dir / relative
        target.mkdir(parents=True, exist_ok=True)
        (target / "old.py").write_text(f"VERSION = '{relative}-old'\n", encoding="utf-8")
    (paths.install_dir / "vocotype_version.py").write_text(
        "__version__ = '2.3.7'\n",
        encoding="utf-8",
    )
    paths.libexec_dir.mkdir(parents=True, exist_ok=True)
    (paths.libexec_dir / "ibus-engine-vocotype").write_text(
        "old-engine\n",
        encoding="utf-8",
    )
    paths.applications_dir.mkdir(parents=True, exist_ok=True)
    (paths.applications_dir / LEGACY_DESKTOP_FILENAME).write_text(
        "old-desktop\n",
        encoding="utf-8",
    )
    component.parent.mkdir(parents=True, exist_ok=True)
    component.write_text("old-component\n", encoding="utf-8")


def test_persistent_rollback_restores_exact_scope_and_preserves_private_data(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    component = tmp_path / "component/vocotype.xml"
    _seed_old_install(paths, component)
    private_config = tmp_path / "home/.config/vocotype/secrets.json"
    private_config.parent.mkdir(parents=True)
    private_config.write_text('{"token": "must-stay-private"}\n', encoding="utf-8")

    created = create_rollback_bundle(paths, component_path=component)
    bundle = Path(str(created["bundle"]))
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))

    assert stat.S_IMODE(bundle.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o700
    assert stat.S_IMODE((bundle / "manifest.json").stat().st_mode) == 0o600
    assert "must-stay-private" not in json.dumps(manifest, ensure_ascii=False)
    assert not any(path.name == "secrets.json" for path in bundle.rglob("*"))
    assert rollback_bundle_plan(
        paths,
        bundle,
        component_path=component,
    )["writes_performed"] is False

    deploy_user_artifacts(paths)
    component.write_text("candidate-component\n", encoding="utf-8")
    result = restore_rollback_bundle(
        paths,
        bundle,
        component_path=component,
        include_component=True,
    )

    assert result["restored_version"] == "2.3.7"
    assert (paths.install_dir / "app/old.py").is_file()
    assert not (paths.install_dir / "app/diagnostics.py").exists()
    assert (paths.libexec_dir / "ibus-engine-vocotype").read_text(encoding="utf-8") == "old-engine\n"
    assert not (paths.libexec_dir / "vocotype-settings").exists()
    assert not (paths.applications_dir / DESKTOP_FILENAME).exists()
    assert (
        paths.applications_dir / LEGACY_DESKTOP_FILENAME
    ).read_text(encoding="utf-8") == "old-desktop\n"
    assert not (
        paths.applications_dir.parent
        / "icons/hicolor/scalable/apps"
        / f"{APPLICATION_ICON}.svg"
    ).exists()
    assert not (
        paths.applications_dir.parent / "metainfo" / METAINFO_FILENAME
    ).exists()
    assert component.read_text(encoding="utf-8") == "old-component\n"
    assert private_config.read_text(encoding="utf-8") == '{"token": "must-stay-private"}\n'


def test_tampered_rollback_bundle_is_rejected_before_target_writes(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    component = tmp_path / "component/vocotype.xml"
    _seed_old_install(paths, component)
    bundle = Path(str(create_rollback_bundle(paths, component_path=component)["bundle"]))
    deploy_user_artifacts(paths)
    candidate = (paths.install_dir / "app/diagnostics.py").read_text(encoding="utf-8")
    (bundle / "artifacts/app/old.py").write_text("tampered\n", encoding="utf-8")

    with pytest.raises(ValueError, match="校验失败"):
        restore_rollback_bundle(paths, bundle, component_path=component)

    assert (paths.install_dir / "app/diagnostics.py").read_text(encoding="utf-8") == candidate
    assert not (paths.install_dir / "app/old.py").exists()


def test_rollback_failure_restores_the_candidate_transactionally(tmp_path):
    project = _fake_project(tmp_path)
    paths = _paths(tmp_path, project)
    component = tmp_path / "component/vocotype.xml"
    _seed_old_install(paths, component)
    bundle = Path(str(create_rollback_bundle(paths, component_path=component)["bundle"]))
    deploy_user_artifacts(paths)

    with pytest.raises(RuntimeError, match="injected rollback"):
        restore_rollback_bundle(
            paths,
            bundle,
            component_path=component,
            fail_after=2,
        )

    assert (paths.install_dir / "app/diagnostics.py").is_file()
    assert (paths.install_dir / "ibus/engine.py").is_file()
    assert not (paths.install_dir / "app/old.py").exists()
    assert latest_rollback_bundle(paths, component_path=component) == bundle
