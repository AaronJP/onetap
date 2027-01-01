#!/usr/bin/env bash
# 安装 OneTap 面板核心（纯容器，不含任何功能块）到 Linux Mint Cinnamon
# 用法：bash core/install.sh [--autostart]
#
# 功能块不随面板安装：用户按需从功能块市场（blocks/ 或 GitHub Pages 网页）
# 下载 .onetap.json，拖入面板或点「＋ → 导入功能块」即可使用。

set -euo pipefail

BIN="$HOME/.local/bin"
APP="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"
AUTOSTART="$HOME/.config/autostart"
CFG="$HOME/.config/onetap-panel/panel.json"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
source "$SRC/common.sh"
mkdir -p "$BIN" "$APP" "$ICONS" "$(dirname "$CFG")"

echo "检查依赖 xclip / xdotool / python3-gi / gir1.2-gtk-3.0 / 系统托盘 ..."
qcl_ensure_deps xclip xdotool python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1

qcl_install_py "$SRC/onetap_panel.py" "$BIN/onetap_panel.py"
qcl_install_py "$SRC/quiet_notify.py" "$BIN/quiet_notify.py"
qcl_install_py "$SRC/onetap_textproc.py" "$BIN/onetap_textproc.py"
cp "$SRC/hotkeys.py" "$BIN/hotkeys.py"
cp "$SRC/fa_icons.py" "$BIN/fa_icons.py"
cp "$SRC/color_icons.py" "$BIN/color_icons.py"
# 内置 Font Awesome 6 Free 字体（面板块图标选择器离线可用）
mkdir -p "$HOME/.local/share/fonts/onetap"
cp "$SRC/assets/fontawesome/fa-solid-900.ttf" "$HOME/.local/share/fonts/onetap/"
fc-cache -f "$HOME/.local/share/fonts/onetap" >/dev/null 2>&1 || true
/usr/bin/python3 "$SRC/render_icons.py" "$SRC/onetap-panel-icon.svg" "$HOME/.local/share/icons/hicolor"

cat > "$APP/onetap-panel.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=OneTap 面板
Comment=自定义按钮面板与系统托盘：启动软件、运行脚本、模拟按键序列
Exec="$BIN/onetap_panel.py" --start-hidden
Icon=onetap-panel-icon
Terminal=false
Categories=Utility;
StartupNotify=false
EOF
chmod +x "$APP/onetap-panel.desktop"

qcl_put_desktop_icon "$APP/onetap-panel.desktop" "OneTap"

if [[ ! -f "$CFG" ]]; then
  if ! "$BIN/onetap_panel.py" --reset-config >/dev/null 2>&1; then
    echo "    提示：暂未生成默认配置（可能缺少 GTK 依赖），首次启动面板会自动使用默认配置（空白面板）。"
  fi
fi

if [[ "${1:-}" == "--autostart" ]]; then
  mkdir -p "$AUTOSTART"
  sed "s|Exec=.*|Exec=\"$BIN/onetap_panel.py\" --start-hidden|" "$APP/onetap-panel.desktop" \
    > "$AUTOSTART/onetap-panel.desktop"
  chmod +x "$AUTOSTART/onetap-panel.desktop"
  echo "已设置开机自启（后台隐藏常驻，点鼠标中键或按呼出键即可唤出面板）。"
fi

qcl_update_icon_cache

echo ""
echo "面板核心安装完成（不含任何功能块）。"
echo "  · 鼠标中键：点一下即弹出面板；点击面板以外任意位置自动隐藏"
echo "  · 呼出快捷键：默认 Ctrl+Alt+Space，可在面板 ⚙设置 里录制修改（即时生效）"
echo "  · 系统托盘：常驻后有托盘图标，可显示/隐藏、设置、固定面板、退出"
echo "  · 配置文件：$CFG（默认空白，面板内点标题栏 ＋ 新建功能块，或导入 / 拖入下载的功能块）"
echo "  · 获取功能块：打开功能块市场网页下载 .onetap.json，直接拖入面板即可使用"
