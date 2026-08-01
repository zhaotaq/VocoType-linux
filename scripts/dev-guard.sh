#!/usr/bin/env bash
# Run VoCoType development checks without changing the installed input method.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
PRODUCTION_HOME="${HOME:?HOME 未设置}"
ISOLATED_HOME="$(mktemp -d "${TMPDIR:-/tmp}/vocotype-dev-home.XXXXXX")"
PRIVATE_DISPLAY_PID=""
PRIVATE_DISPLAY_NAME=""

cleanup() {
    if [ -n "$PRIVATE_DISPLAY_PID" ]; then
        kill "$PRIVATE_DISPLAY_PID" 2>/dev/null || true
        wait "$PRIVATE_DISPLAY_PID" 2>/dev/null || true
    fi
    rm -rf -- "$ISOLATED_HOME"
}
trap cleanup EXIT

hash_path() {
    local target="$1"
    if [ -L "$target" ]; then
        stat -c 'link mode=%a owner=%u:%g path=%n' "$target"
        readlink "$target"
    elif [ -f "$target" ]; then
        stat -c 'file mode=%a owner=%u:%g size=%s path=%n' "$target"
        sha256sum "$target"
    elif [ -d "$target" ]; then
        {
            stat -c 'root mode=%a owner=%u:%g path=%n' "$target"
            while IFS= read -r -d '' entry; do
                if [ -L "$entry" ]; then
                    stat -c 'link mode=%a owner=%u:%g path=%n' "$entry"
                    readlink "$entry"
                elif [ -d "$entry" ]; then
                    stat -c 'dir mode=%a owner=%u:%g path=%n' "$entry"
                elif [ -f "$entry" ]; then
                    stat -c 'file mode=%a owner=%u:%g size=%s path=%n' "$entry"
                    sha256sum "$entry"
                else
                    stat -c 'other mode=%a owner=%u:%g path=%n' "$entry" 2>/dev/null \
                        || printf 'vanished %s\n' "$entry"
                fi
            done < <(
                find "$target" -mindepth 1 \
                    \( -type d -name __pycache__ -o -type f -name '*.pyc' \) -prune \
                    -o -print0 \
                    | sort -z
            )
        } | sha256sum
    else
        printf 'missing  %s\n' "$target"
    fi
}

production_snapshot() {
    local active_engine="unavailable"
    local overlay_active="unavailable"
    local overlay_enabled="unavailable"
    local overlay_socket="absent"

    if command -v ibus >/dev/null 2>&1; then
        active_engine="$(ibus engine 2>/dev/null || printf 'unavailable')"
    fi
    if command -v systemctl >/dev/null 2>&1; then
        overlay_active="$(systemctl --user is-active vocotype-overlay-v2.service 2>/dev/null || true)"
        overlay_enabled="$(systemctl --user is-enabled vocotype-overlay-v2.service 2>/dev/null || true)"
        overlay_active="${overlay_active:-inactive}"
        overlay_enabled="${overlay_enabled:-disabled}"
    fi
    if [ -S "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/vocotype-overlay-v2.sock" ]; then
        overlay_socket="present"
    fi

    printf 'active_engine=%s\n' "$active_engine"
    printf 'overlay_active=%s\n' "$overlay_active"
    printf 'overlay_enabled=%s\n' "$overlay_enabled"
    printf 'overlay_socket=%s\n' "$overlay_socket"
    hash_path "$PRODUCTION_HOME/.local/share/vocotype"
    hash_path "$PRODUCTION_HOME/.local/libexec/ibus-engine-vocotype"
    hash_path "$PRODUCTION_HOME/.local/libexec/vocotype-settings"
    hash_path "$PRODUCTION_HOME/.config/vocotype/ibus.json"
    hash_path "$PRODUCTION_HOME/.config/vocotype/audio.conf"
    hash_path "$PRODUCTION_HOME/.config/ibus/rime"
    hash_path "$PRODUCTION_HOME/.config/vocotype/rime"
    hash_path "/usr/share/ibus/component/vocotype.xml"
}

BEFORE="$(production_snapshot)"

PRIVATE_DISPLAY=0
if [ "$#" -gt 0 ] && [ "$1" = "--private-display" ]; then
    PRIVATE_DISPLAY=1
    shift
fi
if [ "$#" -gt 0 ] && [ "$1" = "--" ]; then
    shift
fi
if [ "$#" -eq 0 ]; then
    PRIVATE_DISPLAY=1
    if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
        # Source imports are provided by PYTHONPATH below. --no-project keeps
        # uv from syncing the editable package and writing *.egg-info/build
        # metadata back into the source tree during a supposedly isolated gate.
        set -- uv run --no-project \
            --python "$PROJECT_DIR/.venv/bin/python" \
            --with pytest pytest -q
    else
        set -- uv run --with pytest pytest -q
    fi
fi

if [ "$PRIVATE_DISPLAY" -eq 1 ]; then
    BROADWAYD="$(command -v broadwayd || true)"
    if [ -z "$BROADWAYD" ]; then
        echo "安全运行 GTK 测试需要 broadwayd；拒绝连接真实桌面显示器。" >&2
        exit 2
    fi
    display_seed=$((($$ % 500) + 200))
    for offset in 0 1 2 3 4 5 6 7 8 9; do
        display_number=$((display_seed + offset))
        display_log="$ISOLATED_HOME/broadway-$display_number.log"
        "$BROADWAYD" --address=127.0.0.1 ":$display_number" \
            >"$display_log" 2>&1 &
        candidate_pid=$!
        sleep 0.05
        if kill -0 "$candidate_pid" 2>/dev/null; then
            PRIVATE_DISPLAY_PID="$candidate_pid"
            PRIVATE_DISPLAY_NAME=":$display_number"
            break
        fi
        wait "$candidate_pid" 2>/dev/null || true
    done
    if [ -z "$PRIVATE_DISPLAY_PID" ]; then
        echo "无法启动私有 GTK Broadway 显示器；拒绝连接真实桌面。" >&2
        exit 2
    fi
fi

mkdir -p \
    "$ISOLATED_HOME/.config" \
    "$ISOLATED_HOME/.local/state" \
    "$ISOLATED_HOME/.cache"

DISPLAY_ENV=()
if [ "$PRIVATE_DISPLAY" -eq 1 ]; then
    DISPLAY_ENV=(
        -u DISPLAY
        -u WAYLAND_DISPLAY
        "GDK_BACKEND=broadway"
        "BROADWAY_DISPLAY=$PRIVATE_DISPLAY_NAME"
    )
fi

set +e
(
    cd "$PROJECT_DIR" || exit 1
    env \
        "${DISPLAY_ENV[@]}" \
        HOME="$ISOLATED_HOME" \
        XDG_CONFIG_HOME="$ISOLATED_HOME/.config" \
        XDG_STATE_HOME="$ISOLATED_HOME/.local/state" \
        XDG_CACHE_HOME="$ISOLATED_HOME/.cache" \
        GSETTINGS_BACKEND="memory" \
        GTK_IM_MODULE="none" \
        QT_IM_MODULE="none" \
        XMODIFIERS="@im=none" \
        VOCOTYPE_PRODUCTION_HOME="$PRODUCTION_HOME" \
        PYTHONPATH="$PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        UV_CACHE_DIR="${UV_CACHE_DIR:-$PRODUCTION_HOME/.cache/uv}" \
        "$@"
)
COMMAND_STATUS=$?
set -e

AFTER="$(production_snapshot)"
if [ "$BEFORE" != "$AFTER" ]; then
    echo "开发检查检测到生产输入法状态发生变化，结果无效。" >&2
    diff -u <(printf '%s\n' "$BEFORE") <(printf '%s\n' "$AFTER") >&2 || true
    exit 3
fi

if [ "$COMMAND_STATUS" -ne 0 ]; then
    echo "开发检查失败，但生产输入法状态未变化。" >&2
    exit "$COMMAND_STATUS"
fi

echo "开发检查通过：生产输入源、安装副本、配置和 Overlay 状态均未变化。"
