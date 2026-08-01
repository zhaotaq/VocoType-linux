"""Deploy a Rime profile only inside an explicitly bounded candidate root."""

from __future__ import annotations

import argparse
import ctypes
from ctypes.util import find_library
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from typing import Any


_Bool = ctypes.c_int
_VoidPointer = ctypes.c_void_p
_SessionId = ctypes.c_size_t


class _RimeTraits(ctypes.Structure):
    _fields_ = [
        ("data_size", ctypes.c_int),
        ("shared_data_dir", ctypes.c_char_p),
        ("user_data_dir", ctypes.c_char_p),
        ("distribution_name", ctypes.c_char_p),
        ("distribution_code_name", ctypes.c_char_p),
        ("distribution_version", ctypes.c_char_p),
        ("app_name", ctypes.c_char_p),
        ("modules", ctypes.POINTER(ctypes.c_char_p)),
        ("min_log_level", ctypes.c_int),
        ("log_dir", ctypes.c_char_p),
        ("prebuilt_data_dir", ctypes.c_char_p),
        ("staging_dir", ctypes.c_char_p),
    ]


_Setup = ctypes.CFUNCTYPE(None, ctypes.POINTER(_RimeTraits))
_Initialize = ctypes.CFUNCTYPE(None, ctypes.POINTER(_RimeTraits))
_Finalize = ctypes.CFUNCTYPE(None)
_StartMaintenance = ctypes.CFUNCTYPE(_Bool, _Bool)
_JoinMaintenance = ctypes.CFUNCTYPE(None)
_NotificationHandler = ctypes.CFUNCTYPE(
    None,
    _VoidPointer,
    _SessionId,
    ctypes.c_char_p,
    ctypes.c_char_p,
)
_SetNotificationHandler = ctypes.CFUNCTYPE(
    None,
    _NotificationHandler,
    _VoidPointer,
)


class _RimeApiPrefix(ctypes.Structure):
    _fields_ = [
        ("data_size", ctypes.c_int),
        ("setup", _Setup),
        ("set_notification_handler", _SetNotificationHandler),
        ("initialize", _Initialize),
        ("finalize", _Finalize),
        ("start_maintenance", _StartMaintenance),
        ("is_maintenance_mode", _VoidPointer),
        ("join_maintenance_thread", _JoinMaintenance),
    ]


@dataclass(frozen=True)
class RimeDeployResult:
    started: bool
    deployment_succeeded: bool
    user_data_dir: Path
    build_dir: Path
    schema_artifact: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "started": self.started,
            "deployment_succeeded": self.deployment_succeeded,
            "user_data_dir": str(self.user_data_dir),
            "build_dir": str(self.build_dir),
            "schema_artifact": str(self.schema_artifact),
        }


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def validate_candidate_paths(
    *,
    candidate_root: Path,
    user_data_dir: Path,
    log_dir: Path,
    shared_data_dir: Path,
) -> tuple[Path, Path, Path, Path]:
    root = candidate_root.expanduser().resolve()
    user = user_data_dir.expanduser().resolve()
    logs = log_dir.expanduser().resolve()
    shared = shared_data_dir.expanduser().resolve()
    if not root.is_dir():
        raise ValueError("候选根目录不存在")
    temporary_root = Path("/tmp").resolve()
    root_info = root.stat()
    if (
        temporary_root not in root.parents
        or not root.name.startswith("vocotype-candidate-lab.")
        or root_info.st_uid != os.getuid()
        or stat.S_IMODE(root_info.st_mode) != 0o700
    ):
        raise ValueError("Rime 部署只允许当前用户的 /tmp/vocotype-candidate-lab.* 私有目录")
    if not _inside(user, root) or not _inside(logs, root):
        raise ValueError("Rime 候选写入路径越过临时实验目录")
    if not user.is_dir():
        raise ValueError("Rime 候选用户目录不存在")
    if not shared.is_dir():
        raise ValueError("Rime 共享数据目录不存在")
    logs.mkdir(parents=True, exist_ok=True)
    return root, user, logs, shared


def deploy_candidate_profile(
    *,
    candidate_root: Path,
    user_data_dir: Path,
    log_dir: Path,
    shared_data_dir: Path,
    schema: str,
    library: str | None = None,
) -> RimeDeployResult:
    """Compile one staged profile after proving every write stays in root."""

    _, user, logs, shared = validate_candidate_paths(
        candidate_root=candidate_root,
        user_data_dir=user_data_dir,
        log_dir=log_dir,
        shared_data_dir=shared_data_dir,
    )
    module_values = (ctypes.c_char_p * 2)(b"default", None)
    schema_name = str(schema or "").strip()
    if not schema_name or not all(
        char.isalnum() or char in "_-" for char in schema_name
    ):
        raise ValueError("Rime 候选 schema 名称无效")
    traits = _RimeTraits()
    traits.data_size = ctypes.sizeof(_RimeTraits) - ctypes.sizeof(ctypes.c_int)
    traits.shared_data_dir = str(shared).encode()
    traits.user_data_dir = str(user).encode()
    traits.distribution_name = b"VoCoType Candidate Lab"
    traits.distribution_code_name = b"vocotype_candidate_lab"
    traits.distribution_version = b"0"
    traits.app_name = b"rime.vocotype.candidate_lab"
    traits.modules = module_values
    traits.min_log_level = 2
    traits.log_dir = str(logs).encode()
    traits.prebuilt_data_dir = None
    traits.staging_dir = None

    library_name = library or find_library("rime")
    if not library_name:
        raise RuntimeError("未找到 librime 共享库")
    librime = ctypes.CDLL(library_name)
    get_api = librime.rime_get_api
    get_api.argtypes = []
    get_api.restype = ctypes.POINTER(_RimeApiPrefix)
    api_pointer = get_api()
    if not api_pointer:
        raise RuntimeError("librime 未返回 API")
    api = api_pointer.contents
    if ctypes.sizeof(ctypes.c_int) + int(api.data_size) < ctypes.sizeof(_RimeApiPrefix):
        raise RuntimeError("librime API 过旧，不支持安全候选部署")

    notifications: list[tuple[str, str]] = []

    @_NotificationHandler
    def on_notification(_context, _session_id, message_type, message_value):
        event_type = message_type.decode(errors="replace") if message_type else ""
        event_value = message_value.decode(errors="replace") if message_value else ""
        notifications.append((event_type, event_value))

    api.setup(ctypes.byref(traits))
    api.set_notification_handler(on_notification, None)
    api.initialize(ctypes.byref(traits))
    try:
        started = bool(api.start_maintenance(1))
        if not started:
            raise RuntimeError("Rime 未启动候选编译")
        api.join_maintenance_thread()
    finally:
        api.finalize()
    build_dir = user / "build"
    schema_artifact = build_dir / f"{schema_name}.schema.yaml"
    deployment_succeeded = ("deploy", "success") in notifications
    deployment_failed = ("deploy", "failure") in notifications
    if deployment_failed or not deployment_succeeded:
        raise RuntimeError("Rime 候选部署未报告编译成功")
    if not schema_artifact.is_file():
        raise RuntimeError(f"Rime 候选部署缺少 schema 产物：{schema_name}")
    return RimeDeployResult(
        started=started,
        deployment_succeeded=deployment_succeeded,
        user_data_dir=user,
        build_dir=build_dir,
        schema_artifact=schema_artifact,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--user-data-dir", type=Path, required=True)
    parser.add_argument("--log-dir", type=Path, required=True)
    parser.add_argument("--shared-data-dir", type=Path, required=True)
    parser.add_argument("--schema", required=True)
    args = parser.parse_args(argv)
    result = deploy_candidate_profile(
        candidate_root=args.candidate_root,
        user_data_dir=args.user_data_dir,
        log_dir=args.log_dir,
        shared_data_dir=args.shared_data_dir,
        schema=args.schema,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
