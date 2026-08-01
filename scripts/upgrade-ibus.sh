#!/usr/bin/env bash
# VoCoType IBus 用户级升级器。
# 默认只输出升级计划；任何写入都必须显式传入 --yes。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
HOME_DIR="${HOME:?HOME 未设置}"
INSTALL_DIR="$HOME_DIR/.local/share/vocotype"
LIBEXEC_DIR="$HOME_DIR/.local/libexec"
APPLICATIONS_DIR="$HOME_DIR/.local/share/applications"
PYTHON=""
COMPONENT=""
CONFIRM=0
RESTART=0
ROLLBACK_BUNDLE=""

usage() {
    echo "用法：$0 [--project-dir PATH] [--python PATH] [--component PATH] [--yes --restart]"
    echo "  默认：只读输出升级计划，不写文件、不重启 IBus"
    echo "  --yes：执行用户级程序文件和 IBus 组件升级"
    echo "  --restart：允许在当前引擎是 vocotype 时升级后重启 IBus"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --project-dir)
            PROJECT_DIR="$(cd "$2" && pwd)"
            shift 2
            ;;
        --python)
            PYTHON="$2"
            shift 2
            ;;
        --component)
            COMPONENT="$2"
            shift 2
            ;;
        --yes)
            CONFIRM=1
            shift
            ;;
        --restart)
            RESTART=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            echo "未知参数：$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ -z "$PYTHON" ]; then
    if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
        PYTHON="$PROJECT_DIR/.venv/bin/python"
    elif [ -x "$INSTALL_DIR/.venv/bin/python" ]; then
        PYTHON="$INSTALL_DIR/.venv/bin/python"
    else
        PYTHON="$(command -v python3 || true)"
    fi
fi

if [ -z "$PYTHON" ] || [ ! -x "$PYTHON" ]; then
    echo "找不到可用 Python；请通过 --python 指定 Python 3.11–3.12" >&2
    exit 2
fi

if [ -z "$COMPONENT" ]; then
    if [ -f /usr/share/ibus/component/vocotype.xml ] || [ -d /usr/share/ibus/component ]; then
        COMPONENT="/usr/share/ibus/component/vocotype.xml"
    else
        COMPONENT="$HOME_DIR/.local/share/ibus/component/vocotype.xml"
    fi
fi

UPGRADE_PLAN="$(
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -m app.diagnostics upgrade-plan \
        --project-dir "$PROJECT_DIR" \
        --home "$HOME_DIR" \
        --python "$PYTHON" \
        --system-component "$COMPONENT" \
        --json
)"
printf '%s\n' "$UPGRADE_PLAN"

if [ "$CONFIRM" != "1" ]; then
    echo "以上是只读升级计划；未执行任何写入。需要执行时请显式使用 --yes。"
    exit 0
fi

if ! printf '%s\n' "$UPGRADE_PLAN" | "$PYTHON" -c '
import json
import sys

plan = json.load(sys.stdin)
gate = plan.get("release_gate", {})
if not gate.get("ready", False):
    blocking = ", ".join(str(item) for item in gate.get("blocking", []))
    print("升级门禁未通过：" + (blocking or "未知阻断项"), file=sys.stderr)
    raise SystemExit(1)
'; then
    echo "已拒绝写入。全新安装请使用 install-ibus.sh；候选升级需先修复门禁阻断项。" >&2
    exit 2
fi

if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] in {(3, 11), (3, 12)} else 1)'; then
    echo "Python 版本不兼容，需要 3.11 或 3.12" >&2
    exit 2
fi

echo "执行隔离发行物验收（写入前）..."
"$PROJECT_DIR/scripts/dev-guard.sh" -- \
    "$PYTHON" "$PROJECT_DIR/scripts/check-release-artifact.py" \
    --project-dir "$PROJECT_DIR" \
    --json

ACTIVE_ENGINE=""
if command -v ibus >/dev/null 2>&1; then
    ACTIVE_ENGINE="$(ibus engine 2>/dev/null || true)"
fi

# A test or staging deployment may deliberately point HOME/component at an
# isolated tree while the user's real VoCoType engine is active.  Only block
# replacement when the active runtime or registered component actually points
# at this deployment target.  This keeps safety for the real installation
# without making isolated tests switch the user's input source.
TARGET_RUNTIME_ACTIVE=0
if command -v ps >/dev/null 2>&1; then
    while read -r PROCESS_PID PROCESS_ARGS; do
        if [ "$PROCESS_PID" != "$$" ] \
            && [[ "$PROCESS_ARGS" == *"$INSTALL_DIR/ibus/main.py --ibus"* ]] \
            && [[ "$PROCESS_ARGS" != *"pgrep"* ]] \
            && [[ "$PROCESS_ARGS" != *"grep"* ]]; then
            TARGET_RUNTIME_ACTIVE=1
            break
        fi
    done < <(ps -u "$(id -u)" -o pid=,args= 2>/dev/null || true)
fi
TARGET_COMPONENT_ACTIVE=0
if { [ "$COMPONENT" = "/usr/share/ibus/component/vocotype.xml" ] \
        || [ "$COMPONENT" = "$HOME_DIR/.local/share/ibus/component/vocotype.xml" ]; } \
    && [ -f "$COMPONENT" ] \
    && grep -F -- "<exec>$LIBEXEC_DIR/ibus-engine-vocotype --ibus</exec>" \
        "$COMPONENT" >/dev/null 2>&1; then
    TARGET_COMPONENT_ACTIVE=1
fi
if [ "$ACTIVE_ENGINE" = "vocotype" ] \
    && { [ "$TARGET_RUNTIME_ACTIVE" = "1" ] || [ "$TARGET_COMPONENT_ACTIVE" = "1" ]; } \
    && [ "$RESTART" != "1" ]; then
    echo "当前正在使用 vocotype；为避免运行中换文件，必须同时显式传入 --restart" >&2
    exit 2
fi

# Persist a verified snapshot before touching either the IBus component or
# user program files. This remains available after a successful upgrade.
ROLLBACK_BUNDLE="$(
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -m app.deployment \
        --project-dir "$PROJECT_DIR" \
        --install-dir "$INSTALL_DIR" \
        --libexec-dir "$LIBEXEC_DIR" \
        --applications-dir "$APPLICATIONS_DIR" \
        --python "$PYTHON" \
        --component "$COMPONENT" \
        --create-rollback
)"
echo "已保留升级前回滚包：$ROLLBACK_BUNDLE"

COMPONENT_PARENT="$(dirname "$COMPONENT")"
if [[ "$COMPONENT" == /usr/* ]]; then
    # The component is system-owned, so the temporary file must live in a
    # writable private directory; only the final install needs sudo.
    sudo -n test -d "$COMPONENT_PARENT" || sudo -n mkdir -p "$COMPONENT_PARENT"
else
    mkdir -p "$COMPONENT_PARENT"
fi
TEMP_COMPONENT="$(mktemp "${TMPDIR:-/tmp}/vocotype.xml.upgrade.XXXXXX")"
BACKUP_COMPONENT="$(mktemp "${TMPDIR:-/tmp}/vocotype-component-backup.XXXXXX")"
COMPONENT_EXISTED=0
COMPONENT_INSTALLED=0
cleanup() {
    rm -f "$TEMP_COMPONENT"
    rm -f "$BACKUP_COMPONENT"
}
trap cleanup EXIT

component_install() {
    local source="$1"
    if [[ "$COMPONENT" == /usr/* ]]; then
        sudo -n install -m 0644 "$source" "$COMPONENT"
    else
        install -m 0644 "$source" "$COMPONENT"
    fi
}

component_remove() {
    if [[ "$COMPONENT" == /usr/* ]]; then
        sudo -n rm -f "$COMPONENT"
    else
        rm -f "$COMPONENT"
    fi
}

restore_component() {
    echo "正在恢复 IBus 组件..." >&2
    if [ "$COMPONENT_EXISTED" = "1" ]; then
        component_install "$BACKUP_COMPONENT"
    else
        component_remove
    fi
    COMPONENT_INSTALLED=0
}

if [ -f "$COMPONENT" ]; then
    COMPONENT_EXISTED=1
    cp -p "$COMPONENT" "$BACKUP_COMPONENT"
fi
VERSION="$(
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -c 'from vocotype_version import __version__; print(__version__)'
)"
EXEC_PATH="$LIBEXEC_DIR/ibus-engine-vocotype"
sed -e "s|VOCOTYPE_EXEC_PATH|$EXEC_PATH|g" \
    -e "s|VOCOTYPE_VERSION|$VERSION|g" \
    "$PROJECT_DIR/data/ibus/vocotype.xml.in" > "$TEMP_COMPONENT"
chmod 0644 "$TEMP_COMPONENT"
if ! component_install "$TEMP_COMPONENT"; then
    if ! restore_component; then
        echo "组件自动恢复失败；保留的回滚包位于：$ROLLBACK_BUNDLE" >&2
    fi
    exit 1
fi
COMPONENT_INSTALLED=1

echo "开始事务式部署用户级程序文件..."
if ! PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    "$PYTHON" -m app.deployment \
    --project-dir "$PROJECT_DIR" \
    --install-dir "$INSTALL_DIR" \
    --libexec-dir "$LIBEXEC_DIR" \
    --applications-dir "$APPLICATIONS_DIR" \
    --python "$PYTHON"; then
    if ! restore_component; then
        echo "组件自动恢复失败；请使用回滚包：$ROLLBACK_BUNDLE" >&2
    fi
    exit 1
fi

if ! PYTHONPATH="$INSTALL_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    "$PYTHON" -m app.diagnostics verify-install \
    --home "$HOME_DIR" \
    --system-component "$COMPONENT"; then
    echo "安装后验收失败，正在恢复升级前快照..." >&2
    if PYTHONPATH="$PROJECT_DIR:$PYTHONPATH" \
        "$PYTHON" -m app.deployment \
        --project-dir "$PROJECT_DIR" \
        --install-dir "$INSTALL_DIR" \
        --libexec-dir "$LIBEXEC_DIR" \
        --applications-dir "$APPLICATIONS_DIR" \
        --python "$PYTHON" \
        --component "$COMPONENT" \
        --restore-rollback "$ROLLBACK_BUNDLE" --yes; then
        if ! restore_component; then
            echo "程序文件已恢复，但组件恢复失败；请使用回滚包：$ROLLBACK_BUNDLE" >&2
        fi
    else
        echo "程序文件恢复失败；请使用 scripts/rollback-ibus.sh --bundle '$ROLLBACK_BUNDLE' 处理。" >&2
    fi
    exit 1
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPLICATIONS_DIR" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -f -t "$HOME_DIR/.local/share/icons/hicolor" \
        >/dev/null 2>&1 || true
fi

PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    "$PYTHON" -c 'from app.restart_state import mark_restart_required; mark_restart_required("VoCoType 程序已升级", config_path="~/.config/vocotype/ibus.json")'

if [ "$RESTART" = "1" ]; then
    ibus restart
    echo "升级完成，已请求重启 IBus。"
else
    echo "升级完成；请稍后手动重启 IBus 使新程序生效。"
fi
echo "如需恢复升级前版本，可运行：scripts/rollback-ibus.sh --bundle '$ROLLBACK_BUNDLE'"
