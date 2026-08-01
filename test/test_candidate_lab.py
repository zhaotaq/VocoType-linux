from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from unittest.mock import patch

import pytest
import yaml

from app import candidate_lab
from app.candidate_lab_session import (
    _bwrap_command,
    _validate_rime_probe,
    _write_private_registry,
    run_session,
)
from app.config import DEFAULT_CONFIG
from app.funasr_server import FunASRServer
from app.overlay_ipc import resolve_overlay_socket


ROOT = Path(__file__).resolve().parents[1]


def _write_private(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _production_home(root: Path, *, with_secret: bool = True) -> Path:
    home = root / "production"
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["slm"]["enabled"] = True
    config["assistant"]["enabled"] = True
    config["slm"]["api_key"] = "inline-value-must-not-cross-boundary"
    _write_private(home / ".config/vocotype/ibus.json", config)
    audio = home / ".config/vocotype/audio.conf"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_text("default\n", encoding="utf-8")
    audio.chmod(0o600)
    if with_secret:
        _write_private(
            home / ".config/vocotype/secrets.json",
            {"VOCOTYPE_SLM_API_KEY": "candidate-test-token"},
        )
    installed = home / ".local/share/vocotype/vocotype_version.py"
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_text("__version__ = '2.3.7'\n", encoding="utf-8")
    return home


def test_plan_is_read_only_and_describes_every_isolation_layer(tmp_path, monkeypatch):
    production = _production_home(tmp_path)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))
    monkeypatch.setattr(
        candidate_lab,
        "_dependency_status",
        lambda **_kwargs: {"ok": True, "commands_ok": True},
    )
    before = sorted(str(path.relative_to(production)) for path in production.rglob("*"))

    result = candidate_lab.build_plan(mode="plan", with_ai=False)

    after = sorted(str(path.relative_to(production)) for path in production.rglob("*"))
    assert result["ok"] is True
    assert result["production_writes_performed"] is False
    assert result["desktop_ibus_registration"] is False
    assert result["desktop_ibus_restart"] is False
    assert result["desktop_input_source_switch"] is False
    assert result["microphone_opened"] is False
    assert any("private D-Bus" in item for item in result["isolation"])
    assert any("read-only root" in item for item in result["isolation"])
    assert before == after


def test_staging_without_ai_redacts_credentials_and_disables_persistence(
    tmp_path,
    monkeypatch,
):
    production = _production_home(tmp_path)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))
    root = tmp_path / "lab"

    paths = candidate_lab._stage_lab(root, mode="launch", with_ai=False)
    staged = json.loads(Path(paths["config"]).read_text(encoding="utf-8"))
    component = Path(paths["component_file"])
    component_text = component.read_text(encoding="utf-8")

    assert staged["asr"]["preload"] is True
    assert staged["asr"]["log_text"] is False
    assert staged["logging"]["log_text"] is False
    assert staged["output"]["persist_history"] is False
    assert staged["ui"]["status_style"] == "overlay"
    assert staged["slm"]["enabled"] is False
    assert staged["assistant"]["enabled"] is False
    assert staged["slm"]["api_key"] == ""
    assert not Path(staged["slm"]["api_key_file"]).exists()
    assert "inline-value-must-not-cross-boundary" not in json.dumps(staged)
    assert "vocotype_candidate_lab" in component_text
    assert "org.vocotype.IBus.CandidateLab" in component_text
    assert "<name>vocotype</name>" not in component_text
    assert stat.S_IMODE(component.stat().st_mode) == 0o600


def test_staging_rime_profile_is_disposable_and_preserves_live_files(
    tmp_path,
    monkeypatch,
):
    production = _production_home(tmp_path)
    live_rime = production / ".config/ibus/rime"
    live_rime.mkdir(parents=True)
    (live_rime / "default.yaml").write_text(
        "schema_list:\n  - schema: rime_ice\n",
        encoding="utf-8",
    )
    (live_rime / "user.yaml").write_text(
        "var:\n  previously_selected_schema: rime_ice\n",
        encoding="utf-8",
    )
    custom = live_rime / "rime_ice.custom.yaml"
    custom.write_text(
        "patch:\n  key_binder/bindings:\n    - {accept: Tab, send: Shift+Right}\n",
        encoding="utf-8",
    )
    model = live_rime / "wanxiang-lts-zh-hans.gram"
    model.write_bytes(b"disposable-test-model")
    live_userdb = live_rime / "rime_ice.userdb"
    live_userdb.mkdir()
    (live_userdb / "LOG").write_text("active-leveldb", encoding="utf-8")
    live_build = live_rime / "build"
    live_build.mkdir()
    (live_build / "stale.schema.yaml").write_text("stale", encoding="utf-8")
    outside = production / "outside-rime.yaml"
    outside.write_text("outside", encoding="utf-8")
    (live_rime / "outside-link.yaml").symlink_to(outside)
    before = {
        str(path.relative_to(live_rime)): path.read_bytes()
        for path in live_rime.rglob("*")
        if path.is_file()
    }
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))

    root = tmp_path / "lab"
    paths = candidate_lab._stage_lab(
        root,
        mode="smoke",
        with_ai=True,
        with_typing_assistant=True,
        with_rime_grammar=True,
    )

    staged = Path(paths["rime_user_data"])
    staged_config = json.loads(Path(paths["config"]).read_text(encoding="utf-8"))
    merged = yaml.safe_load(
        (staged / "rime_ice.custom.yaml").read_text(encoding="utf-8")
    )
    after = {
        str(path.relative_to(live_rime)): path.read_bytes()
        for path in live_rime.rglob("*")
        if path.is_file()
    }

    assert root in staged.parents
    assert staged_config["rime"]["user_data_dir"] == str(staged)
    assert staged_config["rime"]["legacy_user_data_dirs"] == []
    assert Path(paths["rime_shared_data"]).is_dir()
    assert root in Path(paths["rime_log_dir"]).parents
    assert staged_config["typing_assistant"]["enabled"] is True
    assert merged["patch"]["translator/enable_user_dict"] is True
    assert merged["patch"]["translator/enable_sentence"] is True
    assert merged["patch"]["grammar"]["language"] == "wanxiang-lts-zh-hans"
    assert not (staged / "rime_ice.userdb").exists()
    assert not (staged / "build").exists()
    assert not (staged / "outside-link.yaml").exists()
    assert before == after


@pytest.mark.parametrize("model_name", ["/tmp/escape.gram", "../escape.gram"])
def test_staging_rejects_grammar_model_paths(model_name, tmp_path, monkeypatch):
    production = _production_home(tmp_path)
    config_path = production / ".config/vocotype/ibus.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.setdefault("rime", {}).setdefault("grammar", {})["model_file"] = model_name
    _write_private(config_path, config)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))

    with pytest.raises(ValueError, match=".gram"):
        candidate_lab._stage_lab(
            tmp_path / "lab",
            mode="smoke",
            with_ai=False,
            with_rime_grammar=True,
        )


def test_rime_probe_is_an_acceptance_gate():
    valid = {
        "rime_probe": {
            "cuobiezi": ["错别字"],
            "jiushi": ["就是"],
            "cuobie_commit": "错别",
            "after_cuobie_zi": ["字", "子"],
            "after_cuobie_zi_commit": "字",
            "hai_commit": "孩",
            "after_hai_zi": ["子", "字"],
            "after_hai_zi_commit": "子",
        }
    }
    _validate_rime_probe(valid)
    invalid = copy.deepcopy(valid)
    invalid["rime_probe"]["after_cuobie_zi"] = ["子", "字"]
    with pytest.raises(RuntimeError, match="after_cuobie_zi"):
        _validate_rime_probe(invalid)


def test_staging_with_ai_copies_only_private_secret_into_disposable_root(
    tmp_path,
    monkeypatch,
):
    production = _production_home(tmp_path)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))
    root = tmp_path / "lab"

    paths = candidate_lab._stage_lab(root, mode="smoke", with_ai=True)
    staged = json.loads(Path(paths["config"]).read_text(encoding="utf-8"))
    copied = Path(staged["slm"]["api_key_file"])

    assert root in copied.parents
    assert copied.read_text(encoding="utf-8") == (
        production / ".config/vocotype/secrets.json"
    ).read_text(encoding="utf-8")
    assert stat.S_IMODE(copied.stat().st_mode) == 0o600
    assert staged["slm"]["api_key"] == ""
    assert staged["asr"]["preload"] is False
    assert staged["ui"]["status_style"] == "notification"


def test_staging_with_ai_rejects_an_overexposed_secret(tmp_path, monkeypatch):
    production = _production_home(tmp_path)
    secret = production / ".config/vocotype/secrets.json"
    secret.chmod(0o644)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))

    with pytest.raises(PermissionError, match="permissions_too_open"):
        candidate_lab._stage_lab(tmp_path / "lab", mode="smoke", with_ai=True)


def test_bubblewrap_keeps_root_read_only_and_does_not_forward_arbitrary_secrets(
    tmp_path,
):
    lab = tmp_path / "lab"
    lab.mkdir()
    python = ROOT / ".venv/bin/python"
    environment = {
        "HOME": str(lab / "home"),
        "PATH": "/usr/bin:/bin",
        "GTK_IM_MODULE": "ibus",
        "VOCOTYPE_CANDIDATE_LAB": "1",
        "OPENAI_API_KEY": "must-not-be-forwarded",
    }

    command = _bwrap_command(
        lab_root=lab,
        project_root=ROOT,
        python=python,
        environment=environment,
        argv=["-c", "pass"],
    )
    rendered = "\0".join(command)

    assert command[command.index("--ro-bind") + 1 : command.index("--ro-bind") + 3] == [
        "/",
        "/",
    ]
    bind = command.index("--bind")
    assert command[bind + 1 : bind + 3] == [str(lab), str(lab)]
    assert "--clearenv" in command
    assert str(python) in command
    assert "GTK_IM_MODULE\0ibus" in rendered
    assert "OPENAI_API_KEY" not in rendered
    assert "must-not-be-forwarded" not in rendered


def test_session_rejects_any_private_path_outside_disposable_root(
    tmp_path,
    monkeypatch,
):
    production = _production_home(tmp_path)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))
    root = tmp_path / "lab"
    paths = candidate_lab._stage_lab(root, mode="smoke", with_ai=False)
    environment = candidate_lab._session_environment(paths, with_ai=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HOME", str(tmp_path / "outside"))

    with pytest.raises(ValueError, match="HOME"):
        run_session(
            mode="smoke",
            lab_root=root,
            project_root=ROOT,
            python=ROOT / ".venv/bin/python",
        )


@pytest.mark.skipif(shutil.which("ibus") is None, reason="IBus CLI unavailable")
def test_private_registry_cache_contains_only_candidate_component(tmp_path, monkeypatch):
    production = _production_home(tmp_path)
    monkeypatch.setenv("VOCOTYPE_PRODUCTION_HOME", str(production))
    root = tmp_path / "lab"
    paths = candidate_lab._stage_lab(root, mode="smoke", with_ai=False)
    environment = os.environ.copy()
    environment.update(
        {
            "XDG_CACHE_HOME": paths["cache_home"],
            "IBUS_COMPONENT_PATH": paths["components"],
        }
    )

    cache = _write_private_registry(environment)
    decoded = subprocess.run(
        ["ibus", "read-cache", f"--file={cache}"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert root in cache.parents
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert "org.vocotype.IBus.CandidateLab" in decoded
    assert "vocotype_candidate_lab" in decoded
    assert "org.vocotype.IBus.VoCoType" not in decoded


def test_candidate_identity_changes_xml_without_changing_production_defaults(tmp_path):
    base_environment = os.environ.copy()
    base_environment.update(
        {
            "HOME": str(tmp_path),
            "PYTHONPATH": str(ROOT),
        }
    )
    base_environment.pop("VOCOTYPE_IBUS_COMPONENT_NAME", None)
    base_environment.pop("VOCOTYPE_IBUS_ENGINE_NAME", None)
    production = subprocess.run(
        [sys.executable, str(ROOT / "ibus/main.py"), "--xml"],
        env=base_environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    candidate_environment = {
        **base_environment,
        "VOCOTYPE_IBUS_COMPONENT_NAME": "org.vocotype.IBus.CandidateLab",
        "VOCOTYPE_IBUS_ENGINE_NAME": "vocotype_candidate_lab",
    }
    candidate = subprocess.run(
        [sys.executable, str(ROOT / "ibus/main.py"), "--xml"],
        env=candidate_environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert "<name>org.vocotype.IBus.VoCoType</name>" in production
    assert "<name>vocotype</name>" in production
    assert "CandidateLab" not in production
    assert "<name>org.vocotype.IBus.CandidateLab</name>" in candidate
    assert "<name>vocotype_candidate_lab</name>" in candidate


def test_overlay_socket_and_model_download_policy_are_environment_scoped(
    tmp_path,
    monkeypatch,
):
    socket_path = tmp_path / "private/overlay.sock"
    monkeypatch.setenv("VOCOTYPE_OVERLAY_SOCKET", str(socket_path))
    monkeypatch.setenv("VOCOTYPE_ALLOW_MODEL_DOWNLOAD", "false")
    with patch("app.funasr_server.signal.signal"), patch.object(
        FunASRServer,
        "_select_device",
        return_value="cpu",
    ):
        server = FunASRServer()
    server.cleanup = lambda: None

    assert resolve_overlay_socket() == socket_path.absolute()
    assert server.allow_model_download is False


@pytest.mark.parametrize("mode", ["--smoke", "--launch"])
def test_process_starting_modes_require_explicit_confirmation(mode):
    with pytest.raises(SystemExit) as error:
        candidate_lab.main([mode])
    assert error.value.code == 2
