#!/usr/bin/env python3
"""把 onetap-panel-icon.svg 渲染成适配各场景的多尺寸 PNG，安装到 hicolor 图标主题。

用法：python3 render_icons.py [源 SVG] [hicolor 根目录]
默认：源 SVG = 项目目录下的 onetap-panel-icon.svg
      目标 = ~/.local/share/icons/hicolor
"""
import os
import shutil
import sys

import gi
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf

SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "onetap-panel-icon.svg")
HICOLOR = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~/.local/share/icons/hicolor")
ICON_NAME = "onetap-panel-icon"

# 覆盖系统托盘、应用菜单、启动器、文件管理器、桌面图标、高清屏等场景
SIZES = [16, 22, 24, 32, 48, 64, 96, 128, 256, 512]


def main():
    if not os.path.isfile(SRC):
        raise SystemExit(f"找不到源图标：{SRC}")

    scalable = os.path.join(HICOLOR, "scalable", "apps")
    os.makedirs(scalable, exist_ok=True)
    shutil.copyfile(SRC, os.path.join(scalable, ICON_NAME + ".svg"))
    print(f"SVG  -> {os.path.join(scalable, ICON_NAME + '.svg')}")

    for size in SIZES:
        folder = os.path.join(HICOLOR, f"{size}x{size}", "apps")
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, ICON_NAME + ".png")
        pb = GdkPixbuf.Pixbuf.new_from_file_at_size(SRC, size, size)
        pb.savev(dest, "png", [], [])
        print(f"{size:>3}px -> {dest}  ({pb.get_width()}x{pb.get_height()})")

    # 同步刷新图标缓存
    if shutil.which("gtk-update-icon-cache"):
        os.system(f'gtk-update-icon-cache -q -f "{HICOLOR}" 2>/dev/null || true')
    print("图标缓存已刷新。")


if __name__ == "__main__":
    main()
