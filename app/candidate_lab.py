"""Safe, disposable candidate acceptance lab for the IBus build.

The lab never registers an engine in the desktop session.  It starts a private
D-Bus session and a private IBus daemon, then confines candidate processes with
bubblewrap so only the temporary lab directory is writable.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from typing import Any

from app.config import DEFAULT_CONFIG, load_config
from app.rime_profile import (
    apply_managed_patch,
    resolve_rime_profile,
    validate_grammar_model_name,
)
from vocotype_version import __version__


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LAB_ENGINE_NAME = "vocotype_candidate_lab"
LAB_COMPONENT_NAME = "org.vocotype.IBus.CandidateLab"
_VERSION_PATTERN = re.compile(r"__version__\s*=\s*['\"]([^'\"]+)['\"]")
_REQUIRED_COMMANDS = ("bwrap", "dbus-run-session", "ibus", "ibus-daemon")


def _version_from_file(path: Path) -> str:
    try:
        match = _VERSION_PATTERN.search(path.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return match.group(1) if match else ""


def _production_home() -> Path:
    configured = os.environ.get("VOCOTYPE_PRODUCTION_HOME", "").strip()
    return Path(configured).expanduser().resolve() if configured else Path.home().resolve()


def _private_regular_file(path: Path) -> tuple[bool, str]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, str(exc)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False, "not_private_regular_file"
    if info.st_uid != os.getuid():
        return False, "wrong_owner"
    if stat.S_IMODE(info.st_mode) & 0o077:
        return False, "permissions_too_open"
    return True, "ok"


def _dependency_status(*, launch: bool) -> dict[str, Any]:
    commands = {name: shutil.which(name) or "" for name in _REQUIRED_COMMANDS}
    python_probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import gi; gi.require_version('IBus','1.0'); "
                "gi.require_version('Gtk','3.0'); from gi.repository import IBus,Gtk"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    graphical = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return {
        "commands": commands,
        "commands_ok": all(commands.values()),
        "python_runtime": sys.executable,
        "pygobject_ibus_gtk": python_probe.returncode == 0,
        "graphical_session": graphical,
        "ok": bool(
            all(commands.values())
            and python_probe.returncode == 0
            and (graphical or not launch)
        ),
    }


def build_plan(*, mode: str = "plan", with_ai: bool = False) -> dict[str, Any]:
    production_home = _production_home()
    config_path = production_home / ".config" / "vocotype" / "ibus.json"
    audio_path = production_home / ".config" / "vocotype" / "audio.conf"
    secret_path = production_home / ".config" / "vocotype" / "secrets.json"
    config_ok, config_reason = _private_regular_file(config_path)
    audio_ok, audio_reason = _private_regular_file(audio_path)
    secret_ok, secret_reason = _private_regular_file(secret_path)
    dependencies = _dependency_status(launch=mode == "launch")
    installed_version = _version_from_file(
        production_home / ".local" / "share" / "vocotype" / "vocotype_version.py"
    )
    return {
        "ok": bool(dependencies["ok"] and config_ok and (secret_ok or not with_ai)),
        "mode": mode,
        "source_version": __version__,
        "installed_version": installed_version,
        "explicit_confirmation_required": mode in {"smoke", "launch"},
        "production_writes_performed": False,
        "desktop_ibus_registration": False,
        "desktop_ibus_restart": False,
        "desktop_input_source_switch": False,
        "microphone_opened": False,
        "with_ai": bool(with_ai),
        "production_inputs": {
            "config": {"available": config_ok, "reason": config_reason},
            "audio": {"available": audio_ok, "reason": audio_reason},
            "secret": {
                "available": secret_ok,
                "reason": secret_reason,
                "copied_only_when_with_ai": True,
            },
        },
        "dependencies": dependencies,
        "isolation": [
            "private D-Bus session",
            "private IBus address file and socket",
            "private HOME/XDG configuration/state/cache",
            "candidate-only engine and component names",
            "bubblewrap read-only root; only the disposable lab directory is writable",
            "production fingerprints checked before and after by scripts/dev-guard.sh",
        ],
    }


def _expand_from_home(value: str, home: Path) -> Path:
    text = str(value or "").strip()
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    return Path(text).expanduser()


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def _stage_lab(
    root: Path,
    *,
    mode: str,
    with_ai: bool,
    with_typing_assistant: bool = False,
    with_rime_grammar: bool = False,
    rime_grammar_model: Path | None = None,
) -> dict[str, str]:
    production_home = _production_home()
    home = root / "home"
    runtime = root / "runtime"
    config_home = root / "config"
    cache_home = root / "cache"
    data_home = root / "data"
    state_home = root / "state"
    temp_dir = root / "tmp"
    components = root / "components"
    for directory in (
        home,
        runtime,
        config_home,
        cache_home,
        data_home,
        state_home,
        temp_dir,
        components,
    ):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)

    source_config = production_home / ".config" / "vocotype" / "ibus.json"
    effective = (
        load_config(str(source_config))
        if source_config.is_file()
        else copy.deepcopy(DEFAULT_CONFIG)
    )
    effective = copy.deepcopy(effective)
    effective.setdefault("asr", {})["preload"] = mode == "launch"
    effective["asr"]["log_text"] = False
    effective.setdefault("logging", {})["log_text"] = False
    effective.setdefault("output", {})["persist_history"] = False
    effective.setdefault("ui", {})["external_status"] = True
    effective["ui"]["status_style"] = "overlay" if mode == "launch" else "notification"
    slm = effective.setdefault("slm", {})
    slm["api_key"] = ""
    if not with_ai:
        slm["enabled"] = False
        effective.setdefault("assistant", {})["enabled"] = False
    typing = effective.setdefault("typing_assistant", {})
    typing["enabled"] = bool(with_ai and with_typing_assistant)

    # Copy the selected production Rime profile into the disposable lab.  The
    # candidate can learn, build dictionaries and apply managed patches there
    # without touching either live Rime directory.
    source_rime = resolve_rime_profile(effective, home=production_home)
    staged_rime = config_home / "ibus" / "rime"
    if source_rime.user_data_dir.is_dir():
        def ignore_rime_files(_directory: str, names: list[str]) -> set[str]:
            ignored = {
                name
                for name in names
                if name.endswith(".userdb")
                or name.endswith(".userdb.kct")
                or name.endswith(".gram")
                or name == "build"
                or (Path(_directory) / name).is_symlink()
            }
            return ignored

        shutil.copytree(
            source_rime.user_data_dir,
            staged_rime,
            symlinks=False,
            ignore=ignore_rime_files,
        )
    else:
        staged_rime.mkdir(parents=True, mode=0o700)
    staged_rime.chmod(0o700)
    rime_config = effective.setdefault("rime", {})
    rime_config["user_data_dir"] = str(staged_rime)
    rime_config["legacy_user_data_dirs"] = []
    rime_config["log_dir"] = str(state_home / "rime")
    rime_config.setdefault("grammar", {})["enabled"] = bool(with_rime_grammar)
    configured_model_name = str(
        rime_config["grammar"].get("model_file", "wanxiang-lts-zh-hans.gram")
        or "wanxiang-lts-zh-hans.gram"
    ).strip()
    model_name = (
        validate_grammar_model_name(configured_model_name)
        if with_rime_grammar
        else "wanxiang-lts-zh-hans.gram"
    )
    rime_config["grammar"]["model_file"] = model_name
    model_source = (
        Path(rime_grammar_model).expanduser().resolve()
        if rime_grammar_model is not None
        else source_rime.grammar_model_path.resolve()
    )
    if with_rime_grammar:
        if not model_source.is_file():
            raise FileNotFoundError(f"Rime 语法模型不存在：{model_source}")
        (staged_rime / model_name).symlink_to(model_source)
    staged_profile = resolve_rime_profile(
        effective,
        home=home,
        shared_candidates=(source_rime.shared_data_dir,)
        if source_rime.shared_data_dir is not None
        else (),
    )
    apply_managed_patch(
        staged_rime / f"{staged_profile.schema}.custom.yaml",
        staged_profile,
    )

    staged_config = config_home / "vocotype" / "ibus.json"
    staged_secret = config_home / "vocotype" / "secrets.json"
    if with_ai:
        source_secret = _expand_from_home(
            str(slm.get("api_key_file", "~/.config/vocotype/secrets.json")),
            production_home,
        ).resolve()
        secret_ok, secret_reason = _private_regular_file(source_secret)
        if not secret_ok:
            raise PermissionError(f"AI 凭据文件不可安全复制：{secret_reason}")
        staged_secret.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(source_secret, staged_secret)
        staged_secret.chmod(0o600)
        slm["api_key_file"] = str(staged_secret)
    else:
        slm["api_key_file"] = str(staged_secret)
    _write_private_json(staged_config, effective)

    source_audio = production_home / ".config" / "vocotype" / "audio.conf"
    audio_ok, _ = _private_regular_file(source_audio)
    if audio_ok:
        staged_audio = home / ".config" / "vocotype" / "audio.conf"
        staged_audio.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(source_audio, staged_audio)
        staged_audio.chmod(0o600)

    real_cache = production_home / ".cache"
    lab_dot_cache = home / ".cache"
    lab_dot_cache.mkdir(mode=0o700)
    for name in ("modelscope", "huggingface"):
        source = real_cache / name
        target = lab_dot_cache / name
        if source.is_dir() and not target.exists():
            target.symlink_to(source, target_is_directory=True)

    component_file = components / "vocotype-candidate-lab.xml"
    component_file.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<component>
  <name>org.vocotype.IBus.CandidateLab</name>
  <description>VoCoType disposable candidate lab</description>
  <exec>/usr/bin/false</exec>
  <version>{version}</version>
  <author>VoCoType</author>
  <license>GPL</license>
  <homepage>https://github.com/zhaotaq/VocoType-linux</homepage>
  <textdomain>vocotype</textdomain>
  <engines>
    <engine>
      <name>{engine}</name>
      <language>zh</language>
      <license>GPL</license>
      <author>VoCoType</author>
      <layout>default</layout>
      <longname>VoCoType Candidate Lab</longname>
      <description>Disposable private-bus candidate engine</description>
      <rank>1</rank>
      <symbol>LAB</symbol>
    </engine>
  </engines>
</component>
""".format(version=__version__, engine=LAB_ENGINE_NAME),
        encoding="utf-8",
    )
    component_file.chmod(0o600)

    return {
        "root": str(root),
        "home": str(home),
        "runtime": str(runtime),
        "config_home": str(config_home),
        "cache_home": str(cache_home),
        "data_home": str(data_home),
        "state_home": str(state_home),
        "tmp": str(temp_dir),
        "components": str(components),
        "component_file": str(component_file),
        "config": str(staged_config),
        "overlay_socket": str(runtime / "vocotype-candidate-overlay.sock"),
        "address_file": str(runtime / "ibus-address"),
        "ibus_socket": str(runtime / "ibus.sock"),
        "log": str(state_home / "candidate-ibus.log"),
        "rime_user_data": str(staged_rime),
        "rime_shared_data": str(staged_profile.shared_data_dir or ""),
        "rime_log_dir": str(staged_profile.log_dir),
        "rime_source": str(source_rime.user_data_dir),
        "rime_schema": staged_profile.schema,
        "rime_grammar_available": str(int(staged_profile.grammar_available)),
        "typing_assistant_enabled": str(int(typing["enabled"])),
    }


def _session_environment(paths: dict[str, str], *, with_ai: bool) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": paths["home"],
            "XDG_RUNTIME_DIR": paths["runtime"],
            "XDG_CONFIG_HOME": paths["config_home"],
            "XDG_CACHE_HOME": paths["cache_home"],
            "XDG_DATA_HOME": paths["data_home"],
            "XDG_STATE_HOME": paths["state_home"],
            "TMPDIR": paths["tmp"],
            "IBUS_ADDRESS_FILE": paths["address_file"],
            "IBUS_COMPONENT_PATH": paths["components"],
            "VOCOTYPE_IBUS_CONFIG": paths["config"],
            "VOCOTYPE_LOG_FILE": paths["log"],
            "VOCOTYPE_OVERLAY_SOCKET": paths["overlay_socket"],
            "VOCOTYPE_IBUS_ENGINE_NAME": LAB_ENGINE_NAME,
            "VOCOTYPE_IBUS_COMPONENT_NAME": LAB_COMPONENT_NAME,
            "VOCOTYPE_ALLOW_MODEL_DOWNLOAD": "false",
            "VOCOTYPE_CANDIDATE_LAB": "1",
            "GIO_USE_VFS": "local",
            "GSETTINGS_BACKEND": "memory",
            "GTK_IM_MODULE": "ibus",
            "IBUS_USE_PORTAL": "0",
            "NO_AT_BRIDGE": "1",
            "PYTHONPATH": str(PROJECT_ROOT),
            "VOCOTYPE_LAB_WITH_AI": "1" if with_ai else "0",
        }
    )
    production_address = subprocess.run(
        ["ibus", "address"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    environment["VOCOTYPE_PRODUCTION_IBUS_ADDRESS"] = production_address
    return environment


def _terminate_process_group(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=2.0)


def _deploy_staged_rime(paths: dict[str, str]) -> dict[str, Any]:
    """Compile staged Rime data inside the same read-only-root sandbox."""

    from app.candidate_lab_session import _bwrap_command

    root = Path(paths["root"]).resolve()
    environment = _session_environment(paths, with_ai=False)
    for name in (
        "DBUS_SESSION_BUS_ADDRESS",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "PULSE_SERVER",
        "PIPEWIRE_RUNTIME_DIR",
    ):
        environment.pop(name, None)
    command = _bwrap_command(
        lab_root=root,
        project_root=PROJECT_ROOT,
        python=Path(sys.executable).absolute(),
        environment=environment,
        argv=[
            "-m",
            "app.rime_deployer",
            "--candidate-root",
            paths["root"],
            "--user-data-dir",
            paths["rime_user_data"],
            "--log-dir",
            paths["rime_log_dir"],
            "--shared-data-dir",
            paths["rime_shared_data"],
            "--schema",
            paths["rime_schema"],
        ],
    )
    command.insert(command.index("--clearenv"), "--unshare-net")
    completed = subprocess.run(
        command,
        cwd=str(PROJECT_ROOT),
        env=environment,
        capture_output=True,
        text=True,
        timeout=300.0,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()[-1:] or ["未知错误"]
        raise RuntimeError(f"Rime 私有候选编译失败：{detail[0]}")
    line = next(
        (value for value in reversed(completed.stdout.splitlines()) if value.strip()),
        "",
    )
    try:
        result = json.loads(line)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Rime 私有候选编译未返回有效结果") from exc
    if not result.get("deployment_succeeded"):
        raise RuntimeError("Rime 私有候选编译未成功")
    return result


def _run_session(
    paths: dict[str, str],
    *,
    mode: str,
    with_ai: bool,
    timeout_seconds: int,
) -> dict[str, Any]:
    environment = _session_environment(paths, with_ai=with_ai)
    command = [
        shutil.which("dbus-run-session") or "dbus-run-session",
        "--",
        sys.executable,
        "-m",
        "app.candidate_lab_session",
        "--mode",
        mode,
        "--lab-root",
        paths["root"],
        "--project-root",
        str(PROJECT_ROOT),
        "--python",
        sys.executable,
    ]
    process = subprocess.Popen(
        command,
        cwd=str(PROJECT_ROOT),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except (KeyboardInterrupt, subprocess.TimeoutExpired) as exc:
        _terminate_process_group(process)
        if isinstance(exc, KeyboardInterrupt):
            raise
        return {
            "ok": False,
            "error": f"候选实验室超过 {timeout_seconds} 秒，已完整终止",
            "timed_out": True,
        }
    marker = "VOCOTYPE_LAB_RESULT="
    encoded = next(
        (line[len(marker) :] for line in reversed(stdout.splitlines()) if line.startswith(marker)),
        "",
    )
    if encoded:
        try:
            result = json.loads(encoded)
        except json.JSONDecodeError:
            result = {"ok": False, "error": "实验室返回了无效结果"}
    else:
        result = {"ok": False, "error": "实验室没有返回验收结果"}
    result["exit_code"] = process.returncode
    if process.returncode != 0:
        result["ok"] = False
        result["stderr_tail"] = stderr.splitlines()[-20:]
    return result


def run_lab(
    *,
    mode: str,
    with_ai: bool = False,
    with_typing_assistant: bool = False,
    with_rime_grammar: bool = False,
    rime_grammar_model: Path | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    plan = build_plan(mode=mode, with_ai=with_ai)
    if not plan["ok"]:
        return plan
    # librime/LevelDB is sensitive to very long nested runtime paths on some
    # Linux builds.  Use the system temporary root instead of inheriting a
    # desktop application's deeply nested TMPDIR.
    with tempfile.TemporaryDirectory(
        prefix="vocotype-candidate-lab.",
        dir="/tmp",
    ) as temporary:
        root = Path(temporary).resolve()
        root.chmod(0o700)
        paths = _stage_lab(
            root,
            mode=mode,
            with_ai=with_ai,
            with_typing_assistant=with_typing_assistant,
            with_rime_grammar=with_rime_grammar,
            rime_grammar_model=rime_grammar_model,
        )
        try:
            shared_data = Path(paths["rime_shared_data"])
            if not paths["rime_shared_data"] or not shared_data.is_dir():
                raise RuntimeError("未找到 Rime 共享数据目录")
            deployment = _deploy_staged_rime(paths)
            session = _run_session(
                paths,
                mode=mode,
                with_ai=with_ai,
                timeout_seconds=timeout_seconds,
            )
            session["rime_deployment"] = deployment
        except Exception as exc:  # noqa: BLE001
            session = {"ok": False, "error": str(exc)}
    return {
        **plan,
        "ok": bool(session.get("ok")),
        "session": session,
        "temporary_lab_removed": not root.exists(),
        "production_writes_performed": False,
        "desktop_ibus_registration": False,
        "desktop_ibus_restart": False,
        "desktop_input_source_switch": False,
    }


def _print_human(result: dict[str, Any]) -> None:
    if result.get("mode") == "plan" or "session" not in result:
        print("VoCoType 候选实验室计划")
        print(f"可运行：{'是' if result.get('ok') else '否'}")
        print("生产 IBus：不注册、不重启、不切换")
        print("候选进程：私有 D-Bus + 私有 IBus + 只读根文件系统")
        print("真实启动必须显式传入 --smoke/--launch 和 --yes")
        return
    session = result.get("session", {})
    print("候选实验室验收通过" if result.get("ok") else "候选实验室验收失败")
    print(f"模式：{result.get('mode')}")
    print(f"私有引擎：{session.get('engine_name', LAB_ENGINE_NAME)}")
    print(f"输入上下文：{'已创建' if session.get('input_context_created') else '未创建'}")
    print(f"临时目录：{'已清理' if result.get('temporary_lab_removed') else '仍存在'}")
    print("生产 IBus：未注册、未重启、未切换")
    if session.get("error"):
        print(f"错误：{session['error']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="只读显示实验室能力（默认）")
    mode.add_argument("--smoke", action="store_true", help="自动启动私有 IBus 并创建输入上下文")
    mode.add_argument("--launch", action="store_true", help="打开私有候选测试输入框")
    parser.add_argument("--yes", action="store_true", help="确认启动临时进程")
    parser.add_argument("--with-ai", action="store_true", help="私密复制凭据以验收 Alt+4/5")
    parser.add_argument(
        "--with-typing-assistant",
        action="store_true",
        help="在私有输入框启用实体键盘 AI 纠错（需要 --with-ai）",
    )
    parser.add_argument(
        "--with-rime-grammar",
        action="store_true",
        help="在私有 Rime 副本启用已安装的语法模型",
    )
    parser.add_argument(
        "--rime-grammar-model",
        type=Path,
        help="仅供私有实验室读取的 .gram 模型路径",
    )
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    selected = "launch" if args.launch else "smoke" if args.smoke else "plan"
    if args.with_typing_assistant and not args.with_ai:
        parser.error("--with-typing-assistant requires --with-ai")
    if args.rime_grammar_model and not args.with_rime_grammar:
        parser.error("--rime-grammar-model requires --with-rime-grammar")
    if selected != "plan" and not args.yes:
        parser.error(f"--{selected} requires --yes")
    timeout_seconds = max(10, min(int(args.timeout_seconds), 3600))
    result = (
        build_plan(mode="plan", with_ai=args.with_ai)
        if selected == "plan"
        else run_lab(
            mode=selected,
            with_ai=args.with_ai,
            with_typing_assistant=args.with_typing_assistant,
            with_rime_grammar=args.with_rime_grammar,
            rime_grammar_model=args.rime_grammar_model,
            timeout_seconds=timeout_seconds if selected == "launch" else min(timeout_seconds, 30),
        )
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
