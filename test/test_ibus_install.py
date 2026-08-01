"""Hermetic installation checks for the IBus candidate.

These tests stage a complete user installation below pytest's temporary
directory. They never inspect, deploy, restart, or switch the production input
method. Optional Rime support is exercised in a private subprocess when the
binding and system data are available; otherwise its documented voice-only
fallback contract is verified without skipping the test.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tomllib

import pytest

from app.deployment import DeploymentPaths, deploy_user_artifacts
from app.desktop_identity import (
    APPLICATION_ICON,
    DESKTOP_FILENAME,
    METAINFO_FILENAME,
)
from app.diagnostics import inspect_installation
from vocotype_version import __version__


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class StagedInstall:
    home: Path
    paths: DeploymentPaths
    component: Path


def _shared_rime_dir() -> Path | None:
    return next(
        (
            path
            for path in (
                Path("/usr/share/rime-data"),
                Path("/usr/local/share/rime-data"),
            )
            if (path / "default.yaml").is_file()
        ),
        None,
    )


@pytest.fixture(scope="module")
def staged_install(tmp_path_factory: pytest.TempPathFactory) -> StagedInstall:
    home = tmp_path_factory.mktemp("vocotype-installed-home")
    paths = DeploymentPaths(
        project_dir=ROOT,
        install_dir=home / ".local/share/vocotype",
        libexec_dir=home / ".local/libexec",
        applications_dir=home / ".local/share/applications",
        python=str(ROOT / ".venv/bin/python"),
    )
    deploy_user_artifacts(paths)
    component = home / ".local/share/ibus/component/vocotype.xml"
    component.parent.mkdir(parents=True)
    component_text = (
        (ROOT / "data/ibus/vocotype.xml.in")
        .read_text(encoding="utf-8")
        .replace(
            "VOCOTYPE_EXEC_PATH",
            str(paths.libexec_dir / "ibus-engine-vocotype"),
        )
        .replace("VOCOTYPE_VERSION", __version__)
    )
    component.write_text(component_text, encoding="utf-8")
    component.chmod(0o644)
    return StagedInstall(home=home, paths=paths, component=component)


def test_directory_structure_is_complete_in_isolated_home(staged_install: StagedInstall):
    result = inspect_installation(
        staged_install.home,
        staged_install.component,
    )

    assert result["ok"] is True, result
    assert all(result["checks"].values())
    assert (staged_install.paths.install_dir / "app").is_dir()
    assert (staged_install.paths.install_dir / "ibus").is_dir()
    assert stat.S_IMODE(
        (staged_install.paths.libexec_dir / "ibus-engine-vocotype").stat().st_mode
    ) == 0o755
    assert stat.S_IMODE(
        (staged_install.paths.libexec_dir / "vocotype-settings").stat().st_mode
    ) == 0o755


def test_installed_desktop_identity_is_discoverable_and_renderable(
    staged_install: StagedInstall,
):
    share = staged_install.paths.applications_dir.parent
    desktop = staged_install.paths.applications_dir / DESKTOP_FILENAME
    metainfo = share / "metainfo" / METAINFO_FILENAME
    icon_root = share / "icons"

    for command in ("desktop-file-validate", "appstreamcli"):
        executable = shutil.which(command)
        if executable is None:
            continue
        argv = [executable, str(desktop)]
        if command == "appstreamcli":
            argv = [executable, "validate", "--no-net", str(metainfo)]
        result = subprocess.run(
            argv,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        assert result.returncode == 0, result.stdout

    probe = subprocess.run(
        [
            staged_install.paths.python,
            "-c",
            (
                "import gi; gi.require_version('Gtk','3.0'); "
                "from gi.repository import Gtk; "
                "ok,_=Gtk.init_check(); assert ok; "
                f"theme=Gtk.IconTheme.get_default(); theme.append_search_path({str(icon_root)!r}); "
                f"image=theme.load_icon({APPLICATION_ICON!r},64,0); "
                "print(f'{image.get_width()}x{image.get_height()}')"
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOME": str(staged_install.home)},
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "64x64"


def test_launcher_python_has_required_runtime_dependencies(staged_install: StagedInstall):
    probe = subprocess.run(
        [
            staged_install.paths.python,
            "-c",
            (
                "import gi; gi.require_version('IBus', '1.0'); "
                "from gi.repository import IBus, GLib; "
                "import numpy, sounddevice, soundfile; "
                "print('runtime-ok')"
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOME": str(staged_install.home)},
        check=False,
    )

    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "runtime-ok"


def test_rime_install_contract_supports_full_and_voice_only_modes():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    optional = project["project"]["optional-dependencies"]
    installer = (ROOT / "scripts/install-ibus.sh").read_text(encoding="utf-8")
    engine = (ROOT / "ibus/engine.py").read_text(encoding="utf-8")

    assert any(requirement.startswith("pyrime>=") for requirement in optional["rime"])
    assert 'IBUS_RIME_BUILD="$IBUS_RIME_USER/build"' in installer
    assert '"$IBUS_RIME_BUILD"/*.prism.bin' in installer
    assert "Rime 功能将被禁用，VoCoType 将以纯语音模式运行" in installer
    assert "user_data_dir=str(user_data_dir)" in engine
    assert "log_dir=str(log_dir)" in engine
    assert "字段位置与 .pyi 存根相反" not in engine


def test_rime_binding_initializes_only_inside_private_home(tmp_path: Path):
    home = tmp_path / "rime-home"
    user_dir = home / ".config/vocotype/rime"
    log_dir = home / ".local/share/vocotype/rime"
    user_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    shared = _shared_rime_dir()
    binding_available = importlib.util.find_spec("pyrime") is not None
    if shared is not None:
        shutil.copy2(shared / "default.yaml", user_dir / "default.yaml")

    probe_code = """
import importlib.util
import json
from pathlib import Path

has_binding = importlib.util.find_spec("pyrime") is not None
if not has_binding:
    print(json.dumps({"status": "optional_unavailable", "session": False}))
else:
    import ibus.main as main
    traits = main._rime_traits
    session_id = main._rime_session_id
    current = ""
    if session_id and main._rime_api is not None:
        current = main._rime_api.get_current_schema(session_id)
    print(json.dumps({
        "status": "initialized" if session_id else "optional_unavailable",
        "session": bool(session_id),
        "shared": traits.shared_data_dir if traits else "",
        "user": traits.user_data_dir if traits else "",
        "log": traits.log_dir if traits else "",
        "current_schema": current,
    }))
"""
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "PYTHONPATH": str(ROOT),
    }
    probe = subprocess.run(
        [str(ROOT / ".venv/bin/python"), "-c", probe_code],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
    )

    assert probe.returncode == 0, probe.stderr
    payload = json.loads(probe.stdout.strip().splitlines()[-1])
    if binding_available and shared is not None:
        assert payload["status"] == "initialized", payload
        assert payload["session"] is True
        assert Path(payload["shared"]) == shared
        assert Path(payload["user"]) == user_dir
        assert Path(payload["log"]) == log_dir
    else:
        assert payload["status"] == "optional_unavailable"
        assert payload["session"] is False


def test_component_validation_detects_mismatch_without_touching_valid_component(
    staged_install: StagedInstall,
    tmp_path: Path,
):
    original = staged_install.component.read_bytes()
    invalid_component = tmp_path / "vocotype-invalid.xml"
    invalid_component.write_text(
        "<component><exec>/wrong/launcher</exec>"
        "<engines><engine><name>vocotype</name></engine></engines></component>\n",
        encoding="utf-8",
    )

    invalid = inspect_installation(staged_install.home, invalid_component)
    valid = inspect_installation(staged_install.home, staged_install.component)

    assert invalid["ok"] is False
    assert invalid["checks"]["ibus_component"] is False
    assert valid["ok"] is True
    assert staged_install.component.read_bytes() == original
