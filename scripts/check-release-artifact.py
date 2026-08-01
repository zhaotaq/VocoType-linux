#!/usr/bin/env python3
"""Build, inspect, reproducibly rebuild, and smoke-test the release wheel.

All source copies, wheel files, virtual environments, configs, and command
outputs live below one temporary directory. The checker does not install into
the project environment or the user's production VoCoType installation.
"""

from __future__ import annotations

import argparse
import ast
import configparser
from email.parser import Parser
import hashlib
import json
import os
from pathlib import Path
import shutil
import site
import subprocess
import sys
import tempfile
import venv
import zipfile
from xml.etree import ElementTree as ET


EXPECTED_ENTRY_POINTS = {
    "vocotype-diagnostics": "app.diagnostics:main",
    "vocotype-download-models": "app.download_models:main",
    "vocotype-ibus": "ibus.main:main",
    "vocotype-settings": "app.settings_app:main",
}
REQUIRED_MODULES = {
    "vocotype_version.py",
    "app/__init__.py",
    "app/about_view.py",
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
    "app/rule_editor.py",
    "app/settings_state.py",
    "app/settings_preview.py",
    "app/settings_app.py",
    "app/support_report.py",
    "app/voice_test.py",
    "app/slm_polisher.py",
    "ibus/__init__.py",
    "ibus/engine.py",
    "ibus/main.py",
    "ibus/status_indicator.py",
    "ibus/status_overlay.py",
    "ibus/status_overlay_service.py",
}
DESKTOP_APPLICATION_ID = "io.github.LeonardNJU.VocoType"
DESKTOP_RESOURCES = {
    "data/io.github.LeonardNJU.VocoType.desktop": (
        "share/applications/io.github.LeonardNJU.VocoType.desktop"
    ),
    "data/io.github.LeonardNJU.VocoType.metainfo.xml": (
        "share/metainfo/io.github.LeonardNJU.VocoType.metainfo.xml"
    ),
    "data/icons/hicolor/scalable/apps/io.github.LeonardNJU.VocoType.svg": (
        "share/icons/hicolor/scalable/apps/io.github.LeonardNJU.VocoType.svg"
    ),
}
SOURCE_DATE_EPOCH = "315532800"  # 1980-01-01, valid for ZIP timestamps.


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_ignore(_directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    fixed = {
        ".git",
        ".venv",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "__pycache__",
        "build",
        "dist",
        "logs",
        "model",
        "models",
    }
    for name in names:
        if name in fixed or name.endswith((".egg-info", ".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "no output").strip()
        raise RuntimeError(f"command failed ({result.returncode}): {argv[0]}: {detail[-2000:]}")
    return result


def _build_once(
    project: Path,
    temporary_root: Path,
    index: int,
    env: dict[str, str],
) -> tuple[Path, str]:
    source = temporary_root / f"source-{index}"
    artifacts = temporary_root / f"artifacts-{index}"
    shutil.copytree(project, source, symlinks=True, ignore=_copy_ignore)
    artifacts.mkdir()
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is required for the offline release artifact check")
    result = _run(
        [
            uv,
            "build",
            "--offline",
            "--no-build-isolation",
            "--python",
            sys.executable,
            "--wheel",
            "--out-dir",
            str(artifacts),
        ],
        cwd=source,
        env={**env, "SOURCE_DATE_EPOCH": SOURCE_DATE_EPOCH},
    )
    wheels = sorted(artifacts.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"expected exactly one wheel, found {len(wheels)}")
    build_output = f"{result.stdout}\n{result.stderr}"
    if "DeprecationWarning" in build_output:
        raise RuntimeError("wheel build emitted a deprecation warning")
    return wheels[0], build_output


def _normalized_metadata_version(source_version: str) -> str:
    return source_version.replace("-alpha.", "a").replace("-beta.", "b").replace("-rc.", "rc")


def _inspect_wheel(project: Path, wheel: Path, source_version: str) -> dict[str, object]:
    prompt_sources = sorted((project / "app/prompts").glob("*.txt"))
    required_prompts = {f"app/prompts/{path.name}": _sha256(path) for path in prompt_sources}
    if not required_prompts:
        raise RuntimeError("source tree contains no built-in prompts")

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        missing = sorted((REQUIRED_MODULES | set(required_prompts)) - names)
        if missing:
            raise RuntimeError("wheel is missing runtime files: " + ", ".join(missing))
        for name, expected_hash in required_prompts.items():
            if hashlib.sha256(archive.read(name)).hexdigest() != expected_hash:
                raise RuntimeError(f"wheel prompt content differs from source: {name}")
        desktop_members: dict[str, str] = {}
        for source_relative, installed_suffix in DESKTOP_RESOURCES.items():
            matches = sorted(name for name in names if name.endswith(installed_suffix))
            if len(matches) != 1:
                raise RuntimeError(
                    f"wheel desktop resource mismatch for {installed_suffix}: {matches}"
                )
            member = matches[0]
            expected_hash = _sha256(project / source_relative)
            if hashlib.sha256(archive.read(member)).hexdigest() != expected_hash:
                raise RuntimeError(
                    f"wheel desktop resource differs from source: {source_relative}"
                )
            desktop_members[source_relative] = member
        desktop_text = archive.read(
            desktop_members["data/io.github.LeonardNJU.VocoType.desktop"]
        ).decode("utf-8")
        if (
            f"Icon={DESKTOP_APPLICATION_ID}" not in desktop_text
            or f"StartupWMClass={DESKTOP_APPLICATION_ID}" not in desktop_text
        ):
            raise RuntimeError("wheel desktop entry has inconsistent application identity")
        metadata_root = ET.fromstring(
            archive.read(
                desktop_members[
                    "data/io.github.LeonardNJU.VocoType.metainfo.xml"
                ]
            )
        )
        if str(metadata_root.findtext("id", "")).strip() != DESKTOP_APPLICATION_ID:
            raise RuntimeError("wheel AppStream component ID is inconsistent")
        icon_root = ET.fromstring(
            archive.read(
                desktop_members[
                    "data/icons/hicolor/scalable/apps/io.github.LeonardNJU.VocoType.svg"
                ]
            )
        )
        if icon_root.tag.rsplit("}", 1)[-1] != "svg" or not icon_root.attrib.get(
            "viewBox"
        ):
            raise RuntimeError("wheel application icon is not a valid scalable SVG")
        unsafe_names = [
            name
            for name in names
            if name.endswith(("secrets.json", "ibus.json", "audio.conf", ".env"))
            or "/model/" in name
            or "/logs/" in name
        ]
        if unsafe_names:
            raise RuntimeError("wheel contains private/runtime artifacts: " + ", ".join(unsafe_names))

        metadata_name = next((name for name in names if name.endswith(".dist-info/METADATA")), "")
        entry_name = next((name for name in names if name.endswith(".dist-info/entry_points.txt")), "")
        record_name = next((name for name in names if name.endswith(".dist-info/RECORD")), "")
        if not metadata_name or not entry_name or not record_name:
            raise RuntimeError("wheel dist-info metadata is incomplete")
        metadata = Parser().parsestr(archive.read(metadata_name).decode("utf-8"))
        if metadata.get("Version") != _normalized_metadata_version(source_version):
            raise RuntimeError(
                f"metadata version mismatch: {metadata.get('Version')} != {source_version}"
            )
        if metadata.get("License-Expression") != "GPL-3.0-only":
            raise RuntimeError("wheel is missing the GPL-3.0-only SPDX license expression")
        if not metadata.get_all("License-File"):
            raise RuntimeError("wheel metadata does not reference its license file")

        entries = configparser.ConfigParser()
        entries.read_string(archive.read(entry_name).decode("utf-8"))
        actual_entries = dict(entries["console_scripts"]) if entries.has_section("console_scripts") else {}
        if actual_entries != EXPECTED_ENTRY_POINTS:
            raise RuntimeError(f"console entry points mismatch: {actual_entries}")

        # Reading every member forces ZIP CRC validation before installation.
        for name in sorted(names):
            archive.read(name)
    return {
        "file_count": len(names),
        "prompt_count": len(required_prompts),
        "desktop_resource_count": len(DESKTOP_RESOURCES),
        "entry_points": sorted(EXPECTED_ENTRY_POINTS),
        "metadata_version": metadata.get("Version", ""),
        "license_expression": metadata.get("License-Expression", ""),
    }


def _local_site_packages(python: Path, cwd: Path, env: dict[str, str]) -> list[Path]:
    result = _run(
        [str(python), "-c", "import json,site; print(json.dumps(site.getsitepackages()))"],
        cwd=cwd,
        env=env,
    )
    return [Path(item) for item in json.loads(result.stdout)]


def _smoke_install(
    project: Path,
    wheel: Path,
    temporary_root: Path,
    env: dict[str, str],
    source_version: str,
) -> dict[str, object]:
    environment = temporary_root / "installed-wheel"
    venv.EnvBuilder(with_pip=True, clear=True).create(environment)
    python = environment / "bin/python"
    bin_dir = environment / "bin"
    smoke_home = temporary_root / "smoke-home"
    empty_cwd = temporary_root / "empty-cwd"
    smoke_home.mkdir()
    empty_cwd.mkdir()

    # Reuse only already-installed third-party dependencies. A .pth containing
    # their directories does not process the editable project's nested .pth;
    # the wheel's own site-packages therefore remains authoritative.
    dependency_paths = [
        Path(raw_path).resolve()
        for raw_path in site.getsitepackages()
        if Path(raw_path).is_dir()
    ]
    nested_sites = _local_site_packages(python, empty_cwd, env)
    if not nested_sites:
        raise RuntimeError("fresh virtual environment has no site-packages directory")
    dependency_file = nested_sites[0] / "vocotype-release-dependencies.pth"
    dependency_file.write_text(
        "".join(f"{path}\n" for path in dependency_paths),
        encoding="utf-8",
    )

    smoke_env = {
        key: value
        for key, value in env.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    smoke_env.update(
        {
            "HOME": str(smoke_home),
            "XDG_CONFIG_HOME": str(smoke_home / ".config"),
            "XDG_STATE_HOME": str(smoke_home / ".local/state"),
            "XDG_CACHE_HOME": str(smoke_home / ".cache"),
            "PATH": f"{bin_dir}:{smoke_env.get('PATH', '')}",
        }
    )
    _run(
        [
            str(python),
            "-m",
            "pip",
            "--disable-pip-version-check",
            "install",
            "--no-deps",
            "--no-index",
            str(wheel),
        ],
        cwd=empty_cwd,
        env=smoke_env,
    )

    import_probe = _run(
        [
            str(python),
            "-c",
            (
                "import json,sys; from pathlib import Path; "
                "import app,ibus,vocotype_version; "
                "from app.desktop_identity import APPLICATION_ID; "
                "from app.slm_polisher import SLMPolisher; "
                "prompt=SLMPolisher._read_builtin_prompt('safe.txt','MISSING'); "
                "print(json.dumps({'app':app.__file__,'ibus':ibus.__file__,"
                "'version':vocotype_version.__version__,'prompt_loaded':prompt!='MISSING',"
                "'prefix':sys.prefix,'application_id':APPLICATION_ID}))"
            ),
        ],
        cwd=empty_cwd,
        env=smoke_env,
    )
    imported = json.loads(import_probe.stdout)
    prefix = environment.resolve()
    for key in ("app", "ibus"):
        try:
            Path(imported[key]).resolve().relative_to(prefix)
        except ValueError as exc:
            raise RuntimeError(f"{key} leaked from source instead of wheel: {imported[key]}") from exc
    if (
        imported["version"] != source_version
        or not imported["prompt_loaded"]
        or imported["application_id"] != DESKTOP_APPLICATION_ID
    ):
        raise RuntimeError(f"wheel import smoke check failed: {imported}")

    installed_resources = {
        relative: environment / suffix
        for relative, suffix in DESKTOP_RESOURCES.items()
    }
    for source_relative, installed_path in installed_resources.items():
        if not installed_path.is_file() or _sha256(installed_path) != _sha256(
            project / source_relative
        ):
            raise RuntimeError(
                f"installed wheel desktop resource is missing or changed: {installed_path}"
            )

    diagnostics = _run(
        [str(bin_dir / "vocotype-diagnostics"), "benchmark", "--count", "20", "--json"],
        cwd=empty_cwd,
        env=smoke_env,
    )
    benchmark = json.loads(diagnostics.stdout)
    if benchmark.get("count") != 20 or benchmark.get("would_block_count") != 0:
        raise RuntimeError(f"installed diagnostics entry point failed: {benchmark}")

    settings = _run(
        [
            str(bin_dir / "vocotype-settings"),
            "--validate",
            "--config",
            str(smoke_home / ".config/vocotype/ibus.json"),
        ],
        cwd=empty_cwd,
        env=smoke_env,
    )
    settings_result = json.loads(settings.stdout)
    if not settings_result.get("ok"):
        raise RuntimeError(f"installed settings entry point failed: {settings_result}")

    xml = _run(
        [str(bin_dir / "vocotype-ibus"), "--xml"],
        cwd=empty_cwd,
        env=smoke_env,
    ).stdout
    if f"<version>{source_version}</version>" not in xml or "<name>vocotype</name>" not in xml:
        raise RuntimeError("installed IBus XML entry point returned unexpected metadata")

    return {
        "imported_from_wheel": True,
        "prompt_loaded": True,
        "diagnostics_count": benchmark["count"],
        "settings_valid": True,
        "desktop_identity_installed": True,
        "ibus_xml_version": source_version,
    }


def check_release_artifact(project_dir: str | Path) -> dict[str, object]:
    project = Path(project_dir).expanduser().resolve()
    version_tree = ast.parse(
        (project / "vocotype_version.py").read_text(encoding="utf-8"),
        filename=str(project / "vocotype_version.py"),
    )
    source_version = ""
    for node in version_tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__version__"
            for target in node.targets
        ):
            value = ast.literal_eval(node.value)
            source_version = str(value)
            break
    if not source_version:
        raise RuntimeError("source version is missing")

    with tempfile.TemporaryDirectory(prefix="vocotype-release-artifact-") as raw_temp:
        temporary_root = Path(raw_temp)
        base_env = dict(os.environ)
        first, _ = _build_once(project, temporary_root, 1, base_env)
        second, _ = _build_once(project, temporary_root, 2, base_env)
        first_hash = _sha256(first)
        second_hash = _sha256(second)
        if first.name != second.name or first_hash != second_hash:
            raise RuntimeError(
                f"wheel build is not reproducible: {first.name}/{first_hash} != "
                f"{second.name}/{second_hash}"
            )
        inspection = _inspect_wheel(project, first, source_version)
        smoke = _smoke_install(
            project,
            first,
            temporary_root,
            base_env,
            source_version,
        )
        return {
            "ok": True,
            "source_version": source_version,
            "wheel": first.name,
            "sha256": first_hash,
            "reproducible": True,
            "inspection": inspection,
            "smoke": smoke,
            "temporary_only": True,
            "production_writes_performed": False,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project-dir",
        default=str(Path(__file__).resolve().parents[1]),
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = check_release_artifact(args.project_dir)
    except Exception as exc:  # noqa: BLE001 - gate must report any build failure.
        result = {
            "ok": False,
            "error": str(exc),
            "temporary_only": True,
            "production_writes_performed": False,
        }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
