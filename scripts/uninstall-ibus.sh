#!/bin/bash
# VoCoType IBus 卸载脚本

set -e

INSTALL_DIR="$HOME/.local/share/vocotype"
COMPONENT_DIR="$HOME/.local/share/ibus/component"
LIBEXEC_DIR="$HOME/.local/libexec"
# The override is intentionally undocumented and used by isolated tests so
# they can never touch the host's system component.
SYSTEM_COMPONENT="${VOCOTYPE_SYSTEM_COMPONENT:-/usr/share/ibus/component/vocotype.xml}"
VOCOTYPE_CONFIG="$HOME/.config/vocotype"
SETTINGS_DESKTOP="$HOME/.local/share/applications/io.github.LeonardNJU.VocoType.desktop"
LEGACY_SETTINGS_DESKTOP="$HOME/.local/share/applications/vocotype-settings.desktop"
SETTINGS_ICON="$HOME/.local/share/icons/hicolor/scalable/apps/io.github.LeonardNJU.VocoType.svg"
SETTINGS_METAINFO="$HOME/.local/share/metainfo/io.github.LeonardNJU.VocoType.metainfo.xml"

echo "=== VoCoType IBus 卸载 ==="
echo ""

# 检查是否已安装
if [ ! -d "$INSTALL_DIR" ] && [ ! -f "$LIBEXEC_DIR/ibus-engine-vocotype" ]; then
    echo "未检测到 VoCoType 安装"
    exit 0
fi

echo "请选择卸载级别："
echo "  [1] 快速卸载（保留 .venv 和模型，方便下次安装）"
echo "  [2] 完全卸载（删除所有内容）"
echo ""
read -r -p "请输入选项 (默认 1): " UNINSTALL_LEVEL

KEEP_VENV=1
case "$UNINSTALL_LEVEL" in
    2)
        KEEP_VENV=0
        echo ""
        echo "将完全删除以下内容："
        [ -d "$INSTALL_DIR" ] && echo "  - $INSTALL_DIR"
        ;;
    ""|1|*)
        KEEP_VENV=1
        echo ""
        echo "将删除以下内容（保留 .venv、模型和用户配置）："
        [ -d "$INSTALL_DIR/app" ] && echo "  - $INSTALL_DIR/app"
        [ -d "$INSTALL_DIR/ibus" ] && echo "  - $INSTALL_DIR/ibus"
        [ -f "$INSTALL_DIR/vocotype_version.py" ] && echo "  - $INSTALL_DIR/vocotype_version.py"
        ;;
esac

[ -f "$COMPONENT_DIR/vocotype.xml" ] && echo "  - $COMPONENT_DIR/vocotype.xml"
[ -f "$LIBEXEC_DIR/ibus-engine-vocotype" ] && echo "  - $LIBEXEC_DIR/ibus-engine-vocotype"
[ -f "$LIBEXEC_DIR/vocotype-settings" ] && echo "  - $LIBEXEC_DIR/vocotype-settings"
[ -f "$SETTINGS_DESKTOP" ] && echo "  - $SETTINGS_DESKTOP"
[ -f "$LEGACY_SETTINGS_DESKTOP" ] && echo "  - $LEGACY_SETTINGS_DESKTOP"
[ -f "$SETTINGS_ICON" ] && echo "  - $SETTINGS_ICON"
[ -f "$SETTINGS_METAINFO" ] && echo "  - $SETTINGS_METAINFO"
[ -f "$SYSTEM_COMPONENT" ] && echo "  - $SYSTEM_COMPONENT (需要 sudo)"
if [ "$KEEP_VENV" = "0" ] && [ -d "$VOCOTYPE_CONFIG" ]; then
    echo "  - $VOCOTYPE_CONFIG（含设置、工作流和密钥）"
fi
echo ""

read -r -p "确认卸载？(y/N): " CONFIRM
if [[ ! "$CONFIRM" =~ ^[Yy]$ ]]; then
    echo "已取消"
    exit 0
fi

echo ""
echo "正在卸载..."

# 删除文件
if [ "$KEEP_VENV" = "1" ]; then
    # 快速卸载：只删除配置文件，保留 .venv 和模型
    rm -rf "$INSTALL_DIR/app"
    rm -rf "$INSTALL_DIR/ibus"
    rm -f "$INSTALL_DIR/vocotype_version.py"
else
    # 完全卸载：删除整个安装目录
    rm -rf "$INSTALL_DIR"
fi

rm -f "$COMPONENT_DIR/vocotype.xml"
rm -f "$LIBEXEC_DIR/ibus-engine-vocotype"
rm -f "$LIBEXEC_DIR/vocotype-settings"
rm -f "$SETTINGS_DESKTOP"
rm -f "$LEGACY_SETTINGS_DESKTOP"
rm -f "$SETTINGS_ICON"
rm -f "$SETTINGS_METAINFO"
if [ "$KEEP_VENV" = "0" ]; then
    rm -rf "$VOCOTYPE_CONFIG"
fi

# 删除系统级组件文件
if [ -f "$SYSTEM_COMPONENT" ]; then
    if sudo rm -f "$SYSTEM_COMPONENT"; then
        echo "✓ 已删除系统组件文件"
    else
        echo "⚠️  无法删除系统组件文件: $SYSTEM_COMPONENT"
        echo "   请手动执行: sudo rm -f $SYSTEM_COMPONENT"
    fi
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -f -t "$HOME/.local/share/icons/hicolor" \
        >/dev/null 2>&1 || true
fi

echo ""
echo "=== 卸载完成 ==="
echo ""
echo "请执行以下步骤完成清理："
echo ""
echo "1. 从输入法列表中移除 VoCoType:"
echo "   设置 → 键盘 → 输入源 → 选择 VoCoType → 点击 '-' 删除"
echo ""
echo "2. 重启 IBus:"
echo "   ibus restart"
echo ""
