from __future__ import annotations

import configparser
from pathlib import Path
import shutil
import subprocess
import tomllib
from xml.etree import ElementTree as ET

from app.desktop_identity import (
    APPLICATION_ICON,
    APPLICATION_ID,
    APPLICATION_NAME,
    DESKTOP_FILENAME,
    ISSUE_TRACKER,
    METAINFO_FILENAME,
    PROJECT_HOMEPAGE,
)
from vocotype_version import __version__


ROOT = Path(__file__).resolve().parents[1]


def test_desktop_entry_uses_one_canonical_product_identity():
    path = ROOT / "data" / DESKTOP_FILENAME
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read(path, encoding="utf-8")
    entry = parser["Desktop Entry"]

    assert entry["Type"] == "Application"
    assert entry["Name"] == APPLICATION_NAME
    assert entry["Exec"] == "vocotype-settings"
    assert entry["Icon"] == APPLICATION_ICON
    assert entry["StartupWMClass"] == APPLICATION_ID
    assert entry["Terminal"] == "false"
    assert entry["SingleMainWindow"] == "true"
    assert "zh_CN" in path.read_text(encoding="utf-8")


def test_appstream_metadata_matches_desktop_icon_and_release_version():
    root = ET.parse(ROOT / "data" / METAINFO_FILENAME).getroot()
    launchable = root.find("./launchable[@type='desktop-id']")
    icon = root.find("./icon[@type='stock']")
    release = root.find("./releases/release")

    assert root.attrib["type"] == "desktop-application"
    assert root.findtext("id") == APPLICATION_ID
    assert launchable is not None and launchable.text == DESKTOP_FILENAME
    assert icon is not None and icon.text == APPLICATION_ICON
    assert root.findtext("project_license") == "GPL-3.0-only"
    assert release is not None and release.attrib["version"] == __version__
    assert any(
        node.attrib.get("{http://www.w3.org/XML/1998/namespace}lang") == "zh-CN"
        for node in root.findall("summary")
    )


def test_application_icon_is_bounded_static_svg():
    path = (
        ROOT
        / "data/icons/hicolor/scalable/apps"
        / f"{APPLICATION_ICON}.svg"
    )
    root = ET.parse(path).getroot()
    source = path.read_text(encoding="utf-8")

    assert root.tag.rsplit("}", 1)[-1] == "svg"
    assert root.attrib["viewBox"] == "0 0 128 128"
    assert "<title>VoCoType</title>" in source
    assert "<script" not in source.lower()
    assert "http://" not in source.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in source

    ibus_template = ET.parse(ROOT / "data/ibus/vocotype.xml.in").getroot()
    assert ibus_template.findtext("./engines/engine/icon") == APPLICATION_ICON


def test_wheel_declares_linux_desktop_resources():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    data_files = project["tool"]["setuptools"]["data-files"]

    assert data_files["share/applications"] == [f"data/{DESKTOP_FILENAME}"]
    assert data_files["share/metainfo"] == [f"data/{METAINFO_FILENAME}"]
    assert data_files["share/icons/hicolor/scalable/apps"] == [
        f"data/icons/hicolor/scalable/apps/{APPLICATION_ICON}.svg"
    ]
    assert project["project"]["urls"]["Homepage"] == PROJECT_HOMEPAGE
    assert project["project"]["urls"]["Issues"] == ISSUE_TRACKER


def test_appstream_support_links_match_application_identity():
    root = ET.parse(ROOT / "data" / METAINFO_FILENAME).getroot()
    urls = {node.attrib.get("type"): str(node.text or "") for node in root.findall("url")}

    assert urls["homepage"] == PROJECT_HOMEPAGE
    assert urls["bugtracker"] == ISSUE_TRACKER


def test_system_desktop_validators_accept_resources_when_available():
    checks = (
        ("desktop-file-validate", ROOT / "data" / DESKTOP_FILENAME),
        ("appstreamcli", ROOT / "data" / METAINFO_FILENAME),
    )
    for command, path in checks:
        executable = shutil.which(command)
        if executable is None:
            continue
        argv = [executable, str(path)]
        if command == "appstreamcli":
            argv[1:1] = ["validate", "--no-net"]
        result = subprocess.run(
            argv,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        assert result.returncode == 0, result.stdout
