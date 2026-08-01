#!/usr/bin/env bash
# Manage the optional Overlay v2 user service.
# With no action this script only prints a plan; --install writes a disabled
# unit, and only --enable explicitly enables it.

set -euo pipefail

ACTION=""
YES=0
PYTHON="${VOCOTYPE_PYTHON:-}"

usage() {
    cat <<'EOF'
用法：
  manage-overlay-v2.sh --status
  manage-overlay-v2.sh --install [--python /abs/path/to/python]
  manage-overlay-v2.sh --enable --yes
  manage-overlay-v2.sh --disable --yes
  manage-overlay-v2.sh --rollback --yes
  manage-overlay-v2.sh --uninstall --yes

--install 只写入用户级 service，不会 enable 或 start。
--enable/--disable/--rollback/--uninstall 需要显式 --yes。
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --status|--install|--enable|--disable|--rollback|--uninstall)
            ACTION="$1"
            shift
            ;;
        --python)
            PYTHON="$2"
            shift 2
            ;;
        --yes)
            YES=1
            shift
            ;;
        -h|--help)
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

if [[ -z "$ACTION" ]]; then
    usage
    exit 0
fi

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_PATH="$UNIT_DIR/vocotype-overlay-v2.service"
BACKUP_PATH="$UNIT_PATH.bak"
INSTALL_DIR="$HOME/.local/share/vocotype"
SERVICE_SCRIPT="$INSTALL_DIR/ibus/status_overlay_service.py"

if [[ "$ACTION" == "--status" ]]; then
    echo "unit=$UNIT_PATH"
    if [[ -f "$UNIT_PATH" ]]; then
        echo "installed=yes"
    else
        echo "installed=no"
    fi
    if command -v systemctl >/dev/null 2>&1; then
        echo "enabled=$(systemctl --user is-enabled vocotype-overlay-v2.service 2>/dev/null || true)"
        echo "active=$(systemctl --user is-active vocotype-overlay-v2.service 2>/dev/null || true)"
    else
        echo "systemctl=unavailable"
    fi
    exit 0
fi

if [[ "$ACTION" == "--install" ]]; then
    if [[ ! -f "$SERVICE_SCRIPT" ]]; then
        echo "未找到已安装的 Overlay v2 服务脚本：$SERVICE_SCRIPT" >&2
        echo "请先完成普通 IBus 用户级安装；本命令不会自动复制或启用输入法。" >&2
        exit 1
    fi
    if [[ -z "$PYTHON" ]]; then
        PYTHON="$(command -v python3 || true)"
    fi
    if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
        echo "找不到可用 Python，请使用 --python 指定绝对路径" >&2
        exit 1
    fi
    mkdir -p "$UNIT_DIR"
    if [[ -f "$UNIT_PATH" ]]; then
        cp -p "$UNIT_PATH" "$BACKUP_PATH"
    fi
    cat > "$UNIT_PATH" <<EOF
[Unit]
Description=VoCoType Overlay v2 status surface (opt-in)
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=notify
ExecStart=$PYTHON $SERVICE_SCRIPT --socket=%t/vocotype-overlay-v2.sock
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONPATH=$INSTALL_DIR
Restart=on-failure
RestartSec=1
WatchdogSec=10s
NotifyAccess=main
NoNewPrivileges=yes

[Install]
WantedBy=default.target
EOF
    chmod 0600 "$UNIT_PATH"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "已写入 $UNIT_PATH；未 enable，未 start。"
    exit 0
fi

if [[ "$YES" != 1 ]]; then
    echo "$ACTION 需要显式 --yes；不会猜测你的意图。" >&2
    exit 2
fi

case "$ACTION" in
    --enable)
        systemctl --user enable --now vocotype-overlay-v2.service
        ;;
    --disable)
        systemctl --user disable --now vocotype-overlay-v2.service
        ;;
    --rollback)
        [[ -f "$BACKUP_PATH" ]] || { echo "没有找到回滚备份：$BACKUP_PATH" >&2; exit 1; }
        if [[ -f "$UNIT_PATH" ]]; then cp -p "$UNIT_PATH" "$UNIT_PATH.pre-rollback"; fi
        cp -p "$BACKUP_PATH" "$UNIT_PATH"
        systemctl --user daemon-reload 2>/dev/null || true
        echo "已回滚 service 文件；当前 enable/active 状态未自动改变。"
        ;;
    --uninstall)
        systemctl --user disable --now vocotype-overlay-v2.service 2>/dev/null || true
        if [[ -f "$UNIT_PATH" ]]; then
            cp -p "$UNIT_PATH" "$UNIT_PATH.pre-uninstall"
            rm -f "$UNIT_PATH"
        fi
        systemctl --user daemon-reload 2>/dev/null || true
        echo "已移除 Overlay v2 service 文件；回收副本保留在 .pre-uninstall。"
        ;;
esac
