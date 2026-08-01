#!/usr/bin/env bash
# VoCoType IBus 持久回滚器。
# 默认只验证并展示计划；恢复必须显式传入 --yes。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
HOME_DIR="${HOME:?HOME 未设置}"
INSTALL_DIR="$HOME_DIR/.local/share/vocotype"
LIBEXEC_DIR="$HOME_DIR/.local/libexec"
APPLICATIONS_DIR="$HOME_DIR/.local/share/applications"
PYTHON=""
COMPONENT=""
BUNDLE=""
CONFIRM=0
RESTART=0

usage() {
    echo "用法：$0 [--bundle PATH] [--project-dir PATH] [--python PATH] [--component PATH] [--yes --restart]"
    echo "  默认：验证并预览最新回滚包，不写文件、不重启 IBus"
    echo "  --bundle：选择指定回滚包；省略时使用最新有效包"
    echo "  --yes：恢复程序文件和 IBus 组件"
    echo "  --restart：允许在当前引擎是 vocotype 时恢复后重启 IBus"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --bundle)
            BUNDLE="$2"
            shift 2
            ;;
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

deployment_args=(
    --project-dir "$PROJECT_DIR"
    --install-dir "$INSTALL_DIR"
    --libexec-dir "$LIBEXEC_DIR"
    --applications-dir "$APPLICATIONS_DIR"
    --python "$PYTHON"
    --component "$COMPONENT"
)

if [ -z "$BUNDLE" ]; then
    BUNDLE="$(
        PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
            "$PYTHON" -m app.deployment "${deployment_args[@]}" --latest-rollback
    )"
fi

PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    "$PYTHON" -m app.deployment "${deployment_args[@]}" \
    --rollback-plan "$BUNDLE"

if [ "$CONFIRM" != "1" ]; then
    echo "以上是只读回滚计划；未执行任何写入。需要恢复时请显式使用 --yes。"
    exit 0
fi

if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] in {(3, 11), (3, 12)} else 1)'; then
    echo "Python 版本不兼容，需要 3.11 或 3.12" >&2
    exit 2
fi

ACTIVE_ENGINE=""
if command -v ibus >/dev/null 2>&1; then
    ACTIVE_ENGINE="$(ibus engine 2>/dev/null || true)"
fi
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

COMPONENT_PARENT="$(dirname "$COMPONENT")"
if [[ "$COMPONENT" == /usr/* ]]; then
    sudo -n test -d "$COMPONENT_PARENT" || sudo -n mkdir -p "$COMPONENT_PARENT"
else
    mkdir -p "$COMPONENT_PARENT"
fi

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

component_state() {
    local selected_bundle="$1"
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -m app.deployment "${deployment_args[@]}" \
        --rollback-component-state "$selected_bundle"
}

restore_component_from_bundle() {
    local selected_bundle="$1"
    local state_and_path state payload
    state_and_path="$(component_state "$selected_bundle")"
    state="${state_and_path%%$'\t'*}"
    if [ "$state" = "present" ]; then
        if [[ "$state_and_path" != *$'\t'* ]]; then
            echo "回滚包组件信息不完整" >&2
            return 1
        fi
        payload="${state_and_path#*$'\t'}"
        component_install "$payload"
        cmp -s -- "$payload" "$COMPONENT"
    elif [ "$state" = "absent" ]; then
        component_remove
        [ ! -e "$COMPONENT" ] && [ ! -L "$COMPONENT" ]
    else
        echo "未知组件回滚状态：$state" >&2
        return 1
    fi
}

restore_users_from_bundle() {
    local selected_bundle="$1"
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -m app.deployment "${deployment_args[@]}" \
        --restore-rollback "$selected_bundle" --yes
}

# Keep the currently installed candidate as a second, reversible snapshot.
PRE_ROLLBACK_BUNDLE="$(
    PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "$PYTHON" -m app.deployment "${deployment_args[@]}" --create-rollback
)"
echo "已保留回滚前快照：$PRE_ROLLBACK_BUNDLE"

if ! restore_users_from_bundle "$BUNDLE"; then
    echo "程序文件恢复失败；事务已保持回滚前状态。" >&2
    exit 1
fi
if ! restore_component_from_bundle "$BUNDLE"; then
    echo "组件恢复失败，正在回到恢复前状态..." >&2
    RECOVERY_FAILED=0
    restore_users_from_bundle "$PRE_ROLLBACK_BUNDLE" || RECOVERY_FAILED=1
    restore_component_from_bundle "$PRE_ROLLBACK_BUNDLE" || RECOVERY_FAILED=1
    if [ "$RECOVERY_FAILED" = "1" ]; then
        echo "自动返回恢复前状态未完全成功；恢复前快照位于：$PRE_ROLLBACK_BUNDLE" >&2
    fi
    exit 1
fi

PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
    "$PYTHON" -c 'from app.restart_state import mark_restart_required; mark_restart_required("VoCoType 程序已回滚", config_path="~/.config/vocotype/ibus.json")'

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPLICATIONS_DIR" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -f -t "$HOME_DIR/.local/share/icons/hicolor" \
        >/dev/null 2>&1 || true
fi

if [ "$RESTART" = "1" ]; then
    ibus restart
    echo "回滚完成，已请求重启 IBus。"
else
    echo "回滚完成；请稍后手动重启 IBus 使旧程序生效。"
fi
echo "恢复前版本仍保留在：$PRE_ROLLBACK_BUNDLE"
