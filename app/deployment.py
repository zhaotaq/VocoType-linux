"""Transactional deployment of VoCoType's user-owned IBus artifacts.

The active IBus process is never restarted here. All new artifacts are staged
and syntax-checked before any installed path is replaced. If a replacement
fails, every previously replaced path is restored in reverse order.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import tempfile
from typing import Iterable
import uuid
import re
from xml.etree import ElementTree as ET

from .desktop_identity import (
    APPLICATION_ICON,
    APPLICATION_ID,
    DESKTOP_FILENAME,
    LEGACY_DESKTOP_FILENAME,
    METAINFO_FILENAME,
)


@dataclass(frozen=True)
class DeploymentPaths:
    project_dir: Path
    install_dir: Path
    libexec_dir: Path
    applications_dir: Path
    python: str


@dataclass
class _Replacement:
    target: Path
    staged: Path
    backup: Path | None = None
    applied: bool = False


_VERSION_PATTERN = re.compile(r"__version__\s*=\s*[\"']([^\"']+)[\"']")
_RELEASE_VERSION_PATTERN = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)(?:-(rc|beta|alpha)\.?([0-9]+))?$"
)
_ROLLBACK_FORMAT_VERSION = 2
_ROLLBACK_MANIFEST = "manifest.json"
_ROLLBACK_MAX_MANIFEST_BYTES = 256 * 1024


def _path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _is_owned_by_current_user(info: os.stat_result) -> bool:
    return not hasattr(os, "getuid") or int(info.st_uid) == int(os.getuid())


def _normalized_absolute(path: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _deployment_targets(
    paths: DeploymentPaths,
    component_path: str | Path | None = None,
) -> list[tuple[str, Path, str]]:
    targets = [
        ("app", paths.install_dir / "app", "directory"),
        ("ibus", paths.install_dir / "ibus", "directory"),
        ("version", paths.install_dir / "vocotype_version.py", "file"),
        ("engine_launcher", paths.libexec_dir / "ibus-engine-vocotype", "executable"),
        ("settings_launcher", paths.libexec_dir / "vocotype-settings", "executable"),
        (
            "desktop_entry",
            paths.applications_dir / DESKTOP_FILENAME,
            "desktop-entry",
        ),
        (
            "legacy_desktop_entry",
            paths.applications_dir / LEGACY_DESKTOP_FILENAME,
            "hidden-desktop-entry",
        ),
        (
            "application_icon",
            paths.applications_dir.parent
            / "icons"
            / "hicolor"
            / "scalable"
            / "apps"
            / f"{APPLICATION_ICON}.svg",
            "scalable-icon",
        ),
        (
            "appstream_metadata",
            paths.applications_dir.parent / "metainfo" / METAINFO_FILENAME,
            "appstream-metadata",
        ),
    ]
    if component_path is not None:
        targets.append(
            ("component", _normalized_absolute(component_path), "ibus-component")
        )
    normalized = [(key, _normalized_absolute(path), kind) for key, path, kind in targets]
    target_paths = [str(path) for _, path, _ in normalized]
    if len(target_paths) != len(set(target_paths)):
        raise ValueError("回滚目标路径发生重叠，已拒绝创建或恢复快照")
    return normalized


def rollback_root(paths: DeploymentPaths) -> Path:
    """Return the private persistent rollback root for this user install."""
    home = paths.install_dir.parent.parent.parent
    return _normalized_absolute(home / ".local" / "state" / "vocotype" / "rollback")


def _artifact_fingerprint(path: Path) -> str:
    """Hash an artifact without following symlinks or reading unrelated paths."""
    digest = hashlib.sha256()

    def visit(candidate: Path, relative: str) -> None:
        info = os.lstat(candidate)
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            digest.update(f"L\0{relative}\0{mode:o}\0".encode("utf-8"))
            digest.update(os.readlink(candidate).encode("utf-8", errors="surrogateescape"))
            digest.update(b"\0")
            return
        if stat.S_ISREG(info.st_mode):
            digest.update(f"F\0{relative}\0{mode:o}\0".encode("utf-8"))
            with candidate.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            digest.update(b"\0")
            return
        if stat.S_ISDIR(info.st_mode):
            digest.update(f"D\0{relative}\0{mode:o}\0".encode("utf-8"))
            for child in sorted(candidate.iterdir(), key=lambda item: item.name):
                child_relative = f"{relative}/{child.name}" if relative else child.name
                visit(child, child_relative)
            return
        raise ValueError(f"不支持快照特殊文件：{candidate}")

    visit(path, "")
    return digest.hexdigest()


def _copy_artifact(source: Path, destination: Path) -> None:
    info = os.lstat(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if stat.S_ISLNK(info.st_mode):
        destination.symlink_to(os.readlink(source))
    elif stat.S_ISDIR(info.st_mode):
        shutil.copytree(source, destination, symlinks=True)
    elif stat.S_ISREG(info.st_mode):
        shutil.copy2(source, destination, follow_symlinks=False)
    else:
        raise ValueError(f"不支持快照特殊文件：{source}")


def _write_private_manifest(path: Path, payload: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def create_rollback_bundle(
    paths: DeploymentPaths,
    *,
    component_path: str | Path | None = None,
    root: str | Path | None = None,
) -> dict[str, object]:
    """Persist a private, verified snapshot before any upgrade writes occur."""
    target_root = _normalized_absolute(root) if root is not None else rollback_root(paths)
    if target_root.is_symlink():
        raise ValueError(f"回滚目录不能是符号链接：{target_root}")
    target_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target_root, 0o700)
    target_root = target_root.resolve()

    installed_version = _version_from_file(paths.install_dir / "vocotype_version.py")
    candidate_version = _version_from_file(paths.project_dir / "vocotype_version.py")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    version_label = re.sub(r"[^A-Za-z0-9._-]+", "-", installed_version or "unknown")
    bundle_name = f"{stamp}-{version_label}-{uuid.uuid4().hex[:8]}"
    staging: Path | None = Path(
        tempfile.mkdtemp(prefix=".creating-", dir=target_root)
    )
    os.chmod(staging, 0o700)
    final = target_root / bundle_name
    entries: list[dict[str, object]] = []
    try:
        artifacts = staging / "artifacts"
        artifacts.mkdir(mode=0o700)
        for key, target, kind in _deployment_targets(paths, component_path):
            existed = _path_exists(target)
            saved_relative: str | None = None
            fingerprint: str | None = None
            if existed:
                if key == "component" and (
                    target.is_symlink() or not target.is_file()
                ):
                    raise ValueError("IBus 组件必须是普通文件，拒绝跟随符号链接")
                before = _artifact_fingerprint(target)
                saved_relative = f"artifacts/{key}"
                saved = staging / saved_relative
                _copy_artifact(target, saved)
                fingerprint = _artifact_fingerprint(saved)
                after = _artifact_fingerprint(target)
                if before != after or fingerprint != before:
                    raise RuntimeError(f"创建快照时目标发生变化：{target}")
            entries.append(
                {
                    "key": key,
                    "target": str(target),
                    "kind": kind,
                    "existed": existed,
                    "saved": saved_relative,
                    "fingerprint": fingerprint,
                }
            )
        manifest: dict[str, object] = {
            "format_version": _ROLLBACK_FORMAT_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "installed_version": installed_version or None,
            "candidate_version": candidate_version or None,
            "entries": entries,
            "privacy": (
                "只包含会被升级器替换的程序与组件；不包含配置、密钥、模型、"
                "日志、Rime 数据、录音或输入文字"
            ),
        }
        _write_private_manifest(staging / _ROLLBACK_MANIFEST, manifest)
        os.replace(staging, final)
        staging = None
    finally:
        if staging is not None and _path_exists(staging):
            _remove_path(staging)
    return {
        "ok": True,
        "bundle": str(final),
        "installed_version": installed_version or None,
        "candidate_version": candidate_version or None,
        "entries": len(entries),
    }


def _load_rollback_manifest(
    paths: DeploymentPaths,
    bundle: str | Path,
    *,
    component_path: str | Path | None = None,
    root: str | Path | None = None,
) -> tuple[Path, dict[str, object]]:
    target_root = _normalized_absolute(root) if root is not None else rollback_root(paths)
    if target_root.is_symlink():
        raise ValueError("回滚根目录不能是符号链接")
    if not target_root.is_dir():
        raise ValueError("回滚根目录不存在或不是目录")
    root_info = target_root.stat()
    if not _is_owned_by_current_user(root_info) or stat.S_IMODE(root_info.st_mode) & 0o077:
        raise ValueError("回滚根目录必须由当前用户拥有且权限为 0700")
    target_root = target_root.resolve()
    candidate = _normalized_absolute(bundle)
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError(f"回滚包不存在或类型不安全：{candidate}")
    candidate = candidate.resolve()
    if candidate.parent != target_root:
        raise ValueError("回滚包必须是当前安装私有回滚目录的直属子目录")
    candidate_info = candidate.stat()
    if not _is_owned_by_current_user(candidate_info) or stat.S_IMODE(
        candidate_info.st_mode
    ) & 0o077:
        raise ValueError("回滚包必须由当前用户拥有且权限为 0700")
    manifest_path = candidate / _ROLLBACK_MANIFEST
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("回滚清单不存在或类型不安全")
    info = manifest_path.stat()
    if not _is_owned_by_current_user(info) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("回滚清单权限过宽")
    if info.st_size > _ROLLBACK_MAX_MANIFEST_BYTES:
        raise ValueError("回滚清单异常过大")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取回滚清单：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("format_version") != _ROLLBACK_FORMAT_VERSION:
        raise ValueError("回滚清单格式不受支持")
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise ValueError("回滚清单缺少目标列表")
    expected = {
        key: (target, kind)
        for key, target, kind in _deployment_targets(paths, component_path)
    }
    if len(raw_entries) != len(expected):
        raise ValueError("回滚清单目标数量与当前安装范围不一致")
    seen: set[str] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ValueError("回滚清单目标格式错误")
        key = str(raw.get("key", ""))
        if key in seen or key not in expected:
            raise ValueError(f"回滚清单包含未知或重复目标：{key}")
        seen.add(key)
        expected_target, expected_kind = expected[key]
        if raw.get("target") != str(expected_target) or raw.get("kind") != expected_kind:
            raise ValueError(f"回滚目标与当前安装路径不一致：{key}")
        existed = raw.get("existed")
        if not isinstance(existed, bool):
            raise ValueError(f"回滚目标缺少 existed 标记：{key}")
        expected_saved = f"artifacts/{key}" if existed else None
        if raw.get("saved") != expected_saved:
            raise ValueError(f"回滚目标保存路径不安全：{key}")
        if existed:
            saved = candidate / expected_saved
            if not _path_exists(saved):
                raise ValueError(f"回滚目标快照缺失：{key}")
            if key == "component" and (saved.is_symlink() or not saved.is_file()):
                raise ValueError("回滚包内 IBus 组件不是普通文件")
            fingerprint = raw.get("fingerprint")
            if not isinstance(fingerprint, str) or _artifact_fingerprint(saved) != fingerprint:
                raise ValueError(f"回滚目标快照校验失败：{key}")
        elif raw.get("fingerprint") is not None:
            raise ValueError(f"原本不存在的目标不应包含指纹：{key}")
    if seen != set(expected):
        raise ValueError("回滚清单缺少预期目标")
    return candidate, payload


def rollback_bundle_plan(
    paths: DeploymentPaths,
    bundle: str | Path,
    *,
    component_path: str | Path | None = None,
    root: str | Path | None = None,
) -> dict[str, object]:
    """Validate and preview a rollback without writing any target."""
    candidate, manifest = _load_rollback_manifest(
        paths,
        bundle,
        component_path=component_path,
        root=root,
    )
    actions = []
    for entry in manifest["entries"]:
        assert isinstance(entry, dict)
        actions.append(
            {
                "key": entry["key"],
                "target": entry["target"],
                "action": "restore" if entry["existed"] else "remove",
            }
        )
    return {
        "ok": True,
        "bundle": str(candidate),
        "restore_version": manifest.get("installed_version"),
        "snapshot_created_at": manifest.get("created_at"),
        "actions": actions,
        "restart_required": True,
        "writes_performed": False,
        "privacy": manifest.get("privacy"),
    }


def latest_rollback_bundle(
    paths: DeploymentPaths,
    *,
    component_path: str | Path | None = None,
    root: str | Path | None = None,
) -> Path | None:
    target_root = _normalized_absolute(root) if root is not None else rollback_root(paths)
    if target_root.is_symlink() or not target_root.is_dir():
        return None
    for candidate in sorted(target_root.iterdir(), key=lambda item: item.name, reverse=True):
        if candidate.name.startswith("."):
            continue
        try:
            validated, _ = _load_rollback_manifest(
                paths,
                candidate,
                component_path=component_path,
                root=target_root,
            )
        except ValueError:
            continue
        return validated
    return None


@dataclass
class _RestoreReplacement:
    target: Path
    staged: Path | None
    backup: Path | None = None
    applied: bool = False


def restore_rollback_bundle(
    paths: DeploymentPaths,
    bundle: str | Path,
    *,
    component_path: str | Path | None = None,
    include_component: bool = False,
    root: str | Path | None = None,
    fail_after: int | None = None,
) -> dict[str, object]:
    """Transactionally restore validated artifacts; component is opt-in."""
    candidate, manifest = _load_rollback_manifest(
        paths,
        bundle,
        component_path=component_path,
        root=root,
    )
    entries = [
        entry
        for entry in manifest["entries"]
        if include_component or entry.get("key") != "component"
    ]
    replacements: list[_RestoreReplacement] = []
    try:
        for entry in entries:
            target = _normalized_absolute(str(entry["target"]))
            staged: Path | None = None
            if entry["existed"]:
                saved = candidate / str(entry["saved"])
                target.parent.mkdir(parents=True, exist_ok=True)
                staged = target.with_name(
                    f".{target.name}.vocotype-restore-stage-{uuid.uuid4().hex}"
                )
                _copy_artifact(saved, staged)
            replacements.append(_RestoreReplacement(target=target, staged=staged))

        for index, replacement in enumerate(replacements, 1):
            target = replacement.target
            if _path_exists(target):
                replacement.backup = target.with_name(
                    f".{target.name}.vocotype-pre-restore-{uuid.uuid4().hex}"
                )
                os.replace(target, replacement.backup)
            if replacement.staged is not None:
                os.replace(replacement.staged, target)
            replacement.applied = True
            if fail_after is not None and index >= fail_after:
                raise RuntimeError("injected rollback failure")
        for entry, replacement in zip(entries, replacements, strict=True):
            if entry["existed"]:
                if not _path_exists(replacement.target) or _artifact_fingerprint(
                    replacement.target
                ) != entry["fingerprint"]:
                    raise RuntimeError(f"回滚后目标校验失败：{entry['key']}")
            elif _path_exists(replacement.target):
                raise RuntimeError(f"回滚后应移除的目标仍存在：{entry['key']}")
    except Exception:
        for replacement in reversed(replacements):
            if not replacement.applied:
                continue
            _remove_path(replacement.target)
            if replacement.backup is not None and _path_exists(replacement.backup):
                os.replace(replacement.backup, replacement.target)
            replacement.applied = False
        raise
    finally:
        for replacement in replacements:
            if replacement.staged is not None:
                _remove_path(replacement.staged)

    for replacement in replacements:
        if replacement.backup is not None:
            _remove_path(replacement.backup)
    return {
        "ok": True,
        "bundle": str(candidate),
        "restored_version": manifest.get("installed_version"),
        "restored": [str(item.target) for item in replacements],
        "component_restored": include_component and component_path is not None,
        "restart_required": True,
    }


def rollback_component_state(
    paths: DeploymentPaths,
    bundle: str | Path,
    *,
    component_path: str | Path,
    root: str | Path | None = None,
) -> tuple[str, Path | None]:
    """Return a validated component payload for the guarded shell helper."""
    candidate, manifest = _load_rollback_manifest(
        paths,
        bundle,
        component_path=component_path,
        root=root,
    )
    for entry in manifest["entries"]:
        if entry.get("key") == "component":
            if not entry["existed"]:
                return "absent", None
            return "present", candidate / str(entry["saved"])
    raise ValueError("回滚清单缺少 IBus 组件目标")


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _stage_directory(source: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = Path(
        tempfile.mkdtemp(prefix=f".{target.name}.vocotype-stage-", dir=target.parent)
    )
    shutil.copytree(source, staged, dirs_exist_ok=True, symlinks=True)
    return staged


def _stage_file(content: bytes, target: Path, mode: int) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_path = tempfile.mkstemp(
        prefix=f".{target.name}.vocotype-stage-",
        dir=target.parent,
    )
    staged = Path(raw_path)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        staged.chmod(mode)
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    return staged


def _launcher_text(python: str, *, settings: bool) -> str:
    quoted_python = shlex.quote(python)
    lines = [
        "#!/bin/bash",
        'VOCOTYPE_HOME="$HOME/.local/share/vocotype"',
        f"PYTHON={quoted_python}",
        'export PYTHONPATH="$VOCOTYPE_HOME${PYTHONPATH:+:$PYTHONPATH}"',
    ]
    if settings:
        lines.append('exec "$PYTHON" -m app.settings_app "$@"')
    else:
        lines.extend(
            [
                "export PYTHONIOENCODING=UTF-8",
                'export VOCOTYPE_LOG_FILE="$HOME/.local/share/vocotype/ibus.log"',
                'exec "$PYTHON" "$VOCOTYPE_HOME/ibus/main.py" "$@"',
            ]
        )
    return "\n".join(lines) + "\n"


def _desktop_exec_value(executable: Path) -> str:
    """Quote one desktop Exec executable without invoking a shell."""
    value = str(executable)
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"' if any(character.isspace() for character in value) else escaped


def preflight_project(project_dir: str | Path) -> dict[str, object]:
    """Validate deployment inputs without writing outside the source tree."""
    root = Path(project_dir).expanduser().resolve()
    required = [
        root / "app",
        root / "ibus",
        root / "app" / "about_view.py",
        root / "app" / "asr_benchmark.py",
        root / "app" / "asr_capabilities.py",
        root / "app" / "asr_sample.py",
        root / "app" / "candidate_lab.py",
        root / "app" / "candidate_lab_editor.py",
        root / "app" / "candidate_lab_session.py",
        root / "app" / "correction_capture.py",
        root / "app" / "correction_preview.py",
        root / "app" / "diagnostics.py",
        root / "app" / "diagnostics_view.py",
        root / "app" / "desktop_identity.py",
        root / "app" / "dictation_history.py",
        root / "app" / "history_view.py",
        root / "app" / "endpoint_detection.py",
        root / "app" / "latency_metrics.py",
        root / "app" / "microphone_probe.py",
        root / "app" / "rule_editor.py",
        root / "app" / "settings_state.py",
        root / "app" / "settings_preview.py",
        root / "app" / "settings_app.py",
        root / "app" / "support_report.py",
        root / "app" / "voice_test.py",
        root / "ibus" / "main.py",
        root / "ibus" / "engine.py",
        root / "vocotype_version.py",
        root / "data" / DESKTOP_FILENAME,
        root / "data" / METAINFO_FILENAME,
        root
        / "data"
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / f"{APPLICATION_ICON}.svg",
        root / "data" / "ibus" / "vocotype.xml.in",
        root / "scripts" / "rollback-ibus.sh",
        root / "scripts" / "check-release-artifact.py",
        root / "scripts" / "candidate-lab.sh",
        root / "scripts" / "release-gate.sh",
        root / "scripts" / "upgrade-ibus.sh",
    ]
    missing = [str(path) for path in required if not path.exists()]
    syntax_errors: list[str] = []
    resource_errors: list[str] = []
    for package in (root / "app", root / "ibus"):
        if not package.is_dir():
            continue
        for source in package.rglob("*.py"):
            try:
                ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            except Exception as exc:  # noqa: BLE001
                syntax_errors.append(f"{source}: {exc}")
    version_source = root / "vocotype_version.py"
    if version_source.is_file():
        try:
            ast.parse(
                version_source.read_text(encoding="utf-8"),
                filename=str(version_source),
            )
        except Exception as exc:  # noqa: BLE001
            syntax_errors.append(f"{version_source}: {exc}")
    icon_source = (
        root
        / "data"
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / f"{APPLICATION_ICON}.svg"
    )
    metainfo_source = root / "data" / METAINFO_FILENAME
    for label, source in (("icon", icon_source), ("metainfo", metainfo_source)):
        if not source.is_file():
            continue
        try:
            document = ET.parse(source).getroot()
            local_tag = document.tag.rsplit("}", 1)[-1]
            if label == "icon" and (
                local_tag != "svg" or not document.attrib.get("viewBox")
            ):
                raise ValueError("SVG 缺少根元素或 viewBox")
            if label == "metainfo":
                component_id = str(document.findtext("id", "")).strip()
                launchable = document.find("./launchable[@type='desktop-id']")
                release = document.find("./releases/release")
                source_version = _version_from_file(root / "vocotype_version.py")
                if (
                    component_id != APPLICATION_ID
                    or launchable is None
                    or str(launchable.text or "").strip() != DESKTOP_FILENAME
                    or release is None
                    or str(release.attrib.get("version", "")) != source_version
                ):
                    raise ValueError("AppStream ID 或 desktop-id 缺失")
        except Exception as exc:  # noqa: BLE001
            resource_errors.append(f"{source}: {exc}")
    desktop_source = root / "data" / DESKTOP_FILENAME
    if desktop_source.is_file():
        try:
            desktop_text = desktop_source.read_text(encoding="utf-8")
            required_desktop_fields = (
                "Type=Application",
                "Exec=vocotype-settings",
                f"Icon={APPLICATION_ICON}",
                f"StartupWMClass={APPLICATION_ID}",
            )
            if not all(field in desktop_text for field in required_desktop_fields):
                raise ValueError("桌面入口身份字段不完整")
        except Exception as exc:  # noqa: BLE001
            resource_errors.append(f"{desktop_source}: {exc}")
    return {
        "ok": not missing and not syntax_errors and not resource_errors,
        "project_dir": str(root),
        "missing": missing,
        "syntax_errors": syntax_errors,
        "resource_errors": resource_errors,
    }


def _version_from_file(path: Path) -> str:
    try:
        match = _VERSION_PATTERN.search(path.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return match.group(1) if match else ""


def _version_order(value: str) -> tuple[int, int, int, int, int] | None:
    match = _RELEASE_VERSION_PATTERN.fullmatch(str(value or "").strip())
    if match is None:
        return None
    major, minor, patch = (int(match.group(index)) for index in (1, 2, 3))
    label = match.group(4)
    number = int(match.group(5) or 0)
    prerelease_rank = {"alpha": 0, "beta": 1, "rc": 2, None: 3}[label]
    return major, minor, patch, prerelease_rank, number


def _tree_fingerprint(path: Path) -> str:
    """Return a deterministic fingerprint for source/install comparison."""
    if not path.exists():
        return "missing"
    if not path.is_dir():
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return "unreadable"
    digest = hashlib.sha256()
    for current, directories, filenames in os.walk(path):
        directories[:] = sorted(
            name for name in directories if name != "__pycache__"
        )
        for name in sorted(filenames):
            candidate = Path(current) / name
            relative = candidate.relative_to(path).as_posix()
            try:
                content = candidate.read_bytes()
            except OSError:
                content = b"<unreadable>"
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def build_upgrade_plan(
    paths: DeploymentPaths,
    *,
    system_component: str | Path | None = None,
) -> dict[str, object]:
    """Build a no-write, auditable plan for a future user-level upgrade."""
    preflight = preflight_project(paths.project_dir)
    targets = [
        (target, kind)
        for _, target, kind in _deployment_targets(paths, system_component)
    ]

    replacement_targets = [
        {
            "path": str(target),
            "kind": kind,
            "exists": target.exists() or target.is_symlink(),
            "action": "replace" if target.exists() or target.is_symlink() else "create",
        }
        for target, kind in targets
    ]
    home = paths.install_dir.parent.parent.parent
    preserved_paths = [
        paths.project_dir / ".venv",
        paths.install_dir / ".venv",
        paths.project_dir / "model",
        paths.install_dir / "model",
        paths.install_dir / "logs",
        paths.install_dir / "rime",
        paths.install_dir / "ibus.log",
        paths.install_dir / "vocotype.log",
        home / ".config" / "vocotype",
        home / ".local" / "state" / "vocotype",
    ]
    preserved = [
        {
            "path": str(path),
            "exists": path.exists() or path.is_symlink(),
            "reason": "用户数据/模型/配置，不由事务部署删除",
        }
        for path in preserved_paths
    ]
    current_required = [
        paths.install_dir / "app" / "asr_benchmark.py",
        paths.install_dir / "app" / "asr_capabilities.py",
        paths.install_dir / "app" / "diagnostics.py",
        paths.install_dir / "app" / "deployment.py",
        paths.install_dir / "app" / "endpoint_detection.py",
        paths.install_dir / "app" / "latency_metrics.py",
        paths.install_dir / "app" / "microphone_probe.py",
        paths.install_dir / "app" / "readiness.py",
        paths.install_dir / "app" / "restart_state.py",
        paths.install_dir / "ibus" / "main.py",
        paths.install_dir / "ibus" / "engine.py",
    ]
    current_missing = [str(path) for path in current_required if not path.is_file()]
    source_version = _version_from_file(paths.project_dir / "vocotype_version.py")
    installed_version = _version_from_file(paths.install_dir / "vocotype_version.py")
    source_fingerprints = {
        "app": _tree_fingerprint(paths.project_dir / "app"),
        "ibus": _tree_fingerprint(paths.project_dir / "ibus"),
    }
    installed_fingerprints = {
        "app": _tree_fingerprint(paths.install_dir / "app"),
        "ibus": _tree_fingerprint(paths.install_dir / "ibus"),
    }
    artifact_changed = source_fingerprints != installed_fingerprints
    source_order = _version_order(source_version)
    installed_order = _version_order(installed_version)
    version_hygiene_ok = not artifact_changed or (
        source_order is not None
        and installed_order is not None
        and source_order > installed_order
    )
    release_checks = {
        "source_preflight": bool(preflight["ok"]),
        "current_installation_complete": not current_missing,
        "version_hygiene": version_hygiene_ok,
        "persistent_rollback": (
            (paths.project_dir / "app" / "deployment.py").is_file()
            and all(
                path.is_file() and os.access(path, os.X_OK)
                for path in (
                    paths.project_dir / "scripts" / "upgrade-ibus.sh",
                    paths.project_dir / "scripts" / "rollback-ibus.sh",
                )
            )
        ),
        "release_artifact_checker": (
            (paths.project_dir / "scripts" / "check-release-artifact.py").is_file()
            and os.access(
                paths.project_dir / "scripts" / "check-release-artifact.py",
                os.X_OK,
            )
        ),
        "candidate_lab_tooling": (
            all(
                path.is_file()
                for path in (
                    paths.project_dir / "app" / "candidate_lab.py",
                    paths.project_dir / "app" / "candidate_lab_editor.py",
                    paths.project_dir / "app" / "candidate_lab_session.py",
                )
            )
            and (paths.project_dir / "scripts" / "candidate-lab.sh").is_file()
            and os.access(paths.project_dir / "scripts" / "candidate-lab.sh", os.X_OK)
        ),
    }
    release_blocking = [name for name, passed in release_checks.items() if not passed]
    return {
        "ok": bool(preflight["ok"]),
        "project_dir": str(paths.project_dir),
        "install_dir": str(paths.install_dir),
        "source_version": source_version,
        "installed_version": installed_version,
        "version_change": {
            "from": installed_version or None,
            "to": source_version or None,
            "changed": installed_version != source_version,
            "advances": (
                source_order > installed_order
                if source_order is not None and installed_order is not None
                else False
            ),
        },
        "preflight": preflight,
        "current_installation": {
            "complete": not current_missing,
            "missing_required_files": current_missing,
        },
        "fingerprints": {
            "source": source_fingerprints,
            "installed": installed_fingerprints,
            "artifact_changed": artifact_changed,
        },
        "release_gate": {
            "ready": not release_blocking,
            "checks": release_checks,
            "blocking": release_blocking,
            "message": (
                "候选版本具备继续人工验收的基础"
                if not release_blocking
                else "发布门禁未通过；修复阻断项后才能考虑部署"
            ),
            "writes_performed": False,
        },
        "replace": replacement_targets,
        "preserve": preserved,
        "rollback": {
            "ready": release_checks["persistent_rollback"],
            "snapshot_root": str(rollback_root(paths)),
            "created_before_writes": True,
            "user_artifacts": "安装失败或安装后验收失败时事务恢复全部程序目标",
            "component": "快照保留原组件；显式回滚脚本按原状态恢复或移除",
            "post_success": "升级成功后保留私有、带指纹校验的回滚包",
            "default_action": "preview_only",
            "restart_requires_explicit_confirmation": True,
        },
        "restart_required": True,
        "writes_performed": False,
    }


def _prepare_replacements(paths: DeploymentPaths) -> list[_Replacement]:
    project = paths.project_dir
    engine_launcher = paths.libexec_dir / "ibus-engine-vocotype"
    settings_launcher = paths.libexec_dir / "vocotype-settings"
    desktop_target = paths.applications_dir / DESKTOP_FILENAME
    legacy_desktop_target = paths.applications_dir / LEGACY_DESKTOP_FILENAME
    icon_target = (
        paths.applications_dir.parent
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / f"{APPLICATION_ICON}.svg"
    )
    metainfo_target = paths.applications_dir.parent / "metainfo" / METAINFO_FILENAME
    desktop_template = (project / "data" / DESKTOP_FILENAME).read_text(
        encoding="utf-8"
    )
    desktop_text = desktop_template.replace(
        "Exec=vocotype-settings",
        f"Exec={_desktop_exec_value(settings_launcher)}",
    )
    legacy_desktop_text = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=VoCoType\n"
        f"Exec={_desktop_exec_value(settings_launcher)}\n"
        f"Icon={APPLICATION_ICON}\n"
        "Terminal=false\n"
        "Categories=Utility;Accessibility;\n"
        "NoDisplay=true\n"
        "X-VoCoType-LegacyLauncher=true\n"
    )
    metainfo_text = (project / "data" / METAINFO_FILENAME).read_text(
        encoding="utf-8"
    )
    replacements: list[_Replacement] = []
    try:
        replacements.append(_Replacement(
            paths.install_dir / "app",
            _stage_directory(project / "app", paths.install_dir / "app"),
        ))
        replacements.append(_Replacement(
            paths.install_dir / "ibus",
            _stage_directory(project / "ibus", paths.install_dir / "ibus"),
        ))
        replacements.append(_Replacement(
            paths.install_dir / "vocotype_version.py",
            _stage_file(
                (project / "vocotype_version.py").read_bytes(),
                paths.install_dir / "vocotype_version.py",
                0o644,
            ),
        ))
        replacements.append(_Replacement(
            engine_launcher,
            _stage_file(
                _launcher_text(paths.python, settings=False).encode("utf-8"),
                engine_launcher,
                0o755,
            ),
        ))
        replacements.append(_Replacement(
            settings_launcher,
            _stage_file(
                _launcher_text(paths.python, settings=True).encode("utf-8"),
                settings_launcher,
                0o755,
            ),
        ))
        replacements.append(_Replacement(
            desktop_target,
            _stage_file(desktop_text.encode("utf-8"), desktop_target, 0o644),
        ))
        replacements.append(_Replacement(
            legacy_desktop_target,
            _stage_file(
                legacy_desktop_text.encode("utf-8"),
                legacy_desktop_target,
                0o644,
            ),
        ))
        replacements.append(_Replacement(
            icon_target,
            _stage_file(
                (
                    project
                    / "data"
                    / "icons"
                    / "hicolor"
                    / "scalable"
                    / "apps"
                    / f"{APPLICATION_ICON}.svg"
                ).read_bytes(),
                icon_target,
                0o644,
            ),
        ))
        replacements.append(_Replacement(
            metainfo_target,
            _stage_file(
                metainfo_text.encode("utf-8"),
                metainfo_target,
                0o644,
            ),
        ))
    except Exception:
        for replacement in replacements:
            _remove_path(replacement.staged)
        raise
    return replacements


def _rollback(replacements: Iterable[_Replacement]) -> None:
    for replacement in reversed(list(replacements)):
        if not replacement.applied:
            continue
        _remove_path(replacement.target)
        if replacement.backup is not None and replacement.backup.exists():
            os.replace(replacement.backup, replacement.target)
        replacement.applied = False


def deploy_user_artifacts(
    paths: DeploymentPaths,
    *,
    fail_after: int | None = None,
) -> dict[str, object]:
    """Atomically replace user artifacts and rollback the whole set on error."""
    preflight = preflight_project(paths.project_dir)
    if not preflight["ok"]:
        raise ValueError(f"部署前检查失败：{preflight}")
    paths.install_dir.mkdir(parents=True, exist_ok=True)
    replacements: list[_Replacement] = []
    try:
        replacements = _prepare_replacements(paths)
        for index, replacement in enumerate(replacements, 1):
            target = replacement.target
            if target.exists() or target.is_symlink():
                replacement.backup = target.with_name(
                    f".{target.name}.vocotype-backup-{uuid.uuid4().hex}"
                )
                os.replace(target, replacement.backup)
            try:
                os.replace(replacement.staged, target)
            except Exception:
                if replacement.backup is not None and replacement.backup.exists():
                    os.replace(replacement.backup, target)
                raise
            replacement.applied = True
            if fail_after is not None and index >= fail_after:
                raise RuntimeError("injected deployment failure")
    except Exception:
        _rollback(replacements)
        raise
    finally:
        for replacement in replacements:
            _remove_path(replacement.staged)

    for replacement in replacements:
        if replacement.backup is not None:
            _remove_path(replacement.backup)
    return {
        "ok": True,
        "installed": [str(item.target) for item in replacements],
        "restart_required": True,
    }


def _paths_from_args(args: argparse.Namespace) -> DeploymentPaths:
    # Keep the virtual-environment launcher path itself.  Resolving symlinks
    # here turns `.venv/bin/python` into `/usr/bin/python3.x`, which loses the
    # venv's site-packages (notably PyGObject) when the installed shell
    # launcher is later executed.
    python_path = os.path.abspath(os.path.expanduser(str(args.python)))
    return DeploymentPaths(
        project_dir=Path(args.project_dir).expanduser().resolve(),
        install_dir=Path(args.install_dir).expanduser().resolve(),
        libexec_dir=Path(args.libexec_dir).expanduser().resolve(),
        applications_dir=Path(args.applications_dir).expanduser().resolve(),
        python=python_path,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--create-rollback", action="store_true")
    parser.add_argument("--latest-rollback", action="store_true")
    parser.add_argument("--rollback-plan", metavar="BUNDLE")
    parser.add_argument("--restore-rollback", metavar="BUNDLE")
    parser.add_argument("--rollback-component-state", metavar="BUNDLE")
    parser.add_argument("--component")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--install-dir")
    parser.add_argument("--libexec-dir")
    parser.add_argument("--applications-dir")
    parser.add_argument("--python")
    args = parser.parse_args(argv)
    operation_count = sum(
        bool(value)
        for value in (
            args.preflight,
            args.plan,
            args.create_rollback,
            args.latest_rollback,
            args.rollback_plan,
            args.restore_rollback,
            args.rollback_component_state,
        )
    )
    if operation_count > 1:
        parser.error("select exactly one deployment or rollback operation")
    if args.preflight:
        result = preflight_project(args.project_dir)
        if not result["ok"]:
            print(result)
            return 1
        print("部署源文件检查通过")
        return 0
    if args.plan:
        required = ("install_dir", "libexec_dir", "applications_dir", "python")
        if not all(getattr(args, name) for name in required):
            parser.error("upgrade plan requires install, libexec, applications and python paths")
        plan = build_upgrade_plan(
            _paths_from_args(args),
            system_component=args.component,
        )
        print(plan)
        return 0 if plan["ok"] else 1
    rollback_operation = any(
        (
            args.create_rollback,
            args.latest_rollback,
            args.rollback_plan,
            args.restore_rollback,
            args.rollback_component_state,
        )
    )
    missing = [
        name
        for name in ("install_dir", "libexec_dir", "applications_dir", "python")
        if not getattr(args, name)
    ]
    if missing:
        parser.error("deployment requires: " + ", ".join(missing))
    paths = _paths_from_args(args)
    if rollback_operation:
        if not args.component:
            parser.error("rollback operations require --component")
        if args.create_rollback:
            result = create_rollback_bundle(paths, component_path=args.component)
            print(result["bundle"])
            return 0
        if args.latest_rollback:
            latest = latest_rollback_bundle(paths, component_path=args.component)
            if latest is None:
                print("没有可用的回滚包", file=os.sys.stderr)
                return 1
            print(latest)
            return 0
        if args.rollback_plan:
            print(
                json.dumps(
                    rollback_bundle_plan(
                        paths,
                        args.rollback_plan,
                        component_path=args.component,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.rollback_component_state:
            state, payload = rollback_component_state(
                paths,
                args.rollback_component_state,
                component_path=args.component,
            )
            print(state if payload is None else f"{state}\t{payload}")
            return 0
        if args.restore_rollback:
            if not args.yes:
                parser.error("restoring a rollback bundle requires --yes")
            result = restore_rollback_bundle(
                paths,
                args.restore_rollback,
                component_path=args.component,
                include_component=False,
            )
            print(f"事务式恢复完成：{len(result['restored'])} 个用户级目标")
            return 0
    result = deploy_user_artifacts(paths)
    print(f"事务式部署完成：{len(result['installed'])} 个用户级目标")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
