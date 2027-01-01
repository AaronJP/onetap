#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
删除选中文本中所有空格与换行（Linux Mint Cinnamon / X11）。

默认行为：
    选中一段文本 -> 按快捷键 -> 自动复制、清除全部空白字符、粘贴回原处替换。

其他模式：
    --breaks     只删除换行（及换行两侧空白），保留词间空格，适合英文 PDF
    --smart      删除换行并按中英文规则决定是否补一个空格，适合中英混排 PDF
    --clipboard  只清理剪贴板，不模拟按键（适合 PDF 阅读器里 Ctrl+C 后按快捷键，再手动 Ctrl+V）
    --watch      常驻后台，复制即清理（类似 AfterCopy，需手动结束）
    --restore    粘贴后把原来的剪贴板内容还原
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

# 含半角空格、制表符、CR/LF、不换行空格、全角空格、零宽字符、BOM
ALL_WHITESPACE = re.compile(r"[\s\u00a0\u3000\u200b\u200c\u200d\u2060\ufeff]+")
# 换行及其两侧因排版产生的空白
LINE_BREAKS = re.compile(r"[ \t\u00a0\u3000]*[\r\n\u2028\u2029]+[ \t\u00a0\u3000]*")


def check_env(need_xdotool=True):
    if os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        print("提示：当前是 Wayland 会话，xdotool 模拟按键可能无效；"
              "Linux Mint Cinnamon 默认使用 X11 会话，一般无需担心。", file=sys.stderr)
    for cmd in (["xclip", "xdotool"] if need_xdotool else ["xclip"]):
        if not shutil.which(cmd):
            sys.exit(f"缺少依赖 {cmd}，请先执行：sudo apt install xclip xdotool")


def get_clipboard_from_selection(selection_name):
    for args in (
        ["xclip", "-selection", selection_name, "-o", "-t", "UTF8_STRING"],
        ["xclip", "-selection", selection_name, "-o"],
    ):
        r = subprocess.run(args, capture_output=True)
        if r.returncode == 0:
            return r.stdout.decode("utf-8", errors="replace")
    return ""


def get_clipboard():
    return get_clipboard_from_selection("clipboard")


def set_clipboard(text):
    p = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # xclip 会把自身 fork 到后台持有剪贴板，这里只等待前台进程结束
    p.communicate(text.encode("utf-8"))
    return p.returncode == 0


def xdotool_key(key):
    subprocess.run(
        ["xdotool", "key", "--clearmodifiers", "--delay", "12", key],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def clean(text, mode):
    if mode == "all":
        return ALL_WHITESPACE.sub("", text)
    if mode == "breaks":
        return LINE_BREAKS.sub("", text)
    if mode == "smart":
        # 合并换行；若两侧都是英文字母/数字则补一个空格，中文直接相连
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        result = ""
        for i, part in enumerate(text.split("\n")):
            part = part.strip(" \t\u00a0\u3000")
            if i == 0:
                result = part
                continue
            if not part:
                continue
            if (result and result[-1].isascii() and result[-1].isalnum()
                    and part[0].isascii() and part[0].isalnum()):
                result += " " + part
            else:
                result += part
        return result
    raise ValueError(f"未知清理模式: {mode}")


def selection_owner_window():
    """找到 PRIMARY 选区所属应用的顶层窗口，供点击桌面图标后恢复焦点。"""
    try:
        from Xlib import X, display
        d = display.Display()
        owner = d.get_selection_owner(X.XA_PRIMARY)
        if not owner or not hasattr(owner, "id") or owner.id == 0:
            return None
        root = d.screen().root
        win = owner
        for _ in range(32):
            tree = win.query_tree()
            if tree.parent.id == root.id:
                return str(win.id)
            win = tree.parent
    except Exception:
        return None
    return None


def replace_selection(mode, restore):
    """读取鼠标选中的文本（PRIMARY）-> 清理 -> 粘贴替换，支持图标点击触发。"""
    time.sleep(0.15)  # 等图标点击/选区状态稳定
    old_clipboard = get_clipboard() if restore else None
    text = get_clipboard_from_selection("primary") or get_clipboard()
    if not text:
        print("没有读到文本内容：请先选中文本，再点击图标或按快捷键。", file=sys.stderr)
        return 1
    result = clean(text, mode)
    if result == text:
        return 0  # 无空白可删，不改动剪贴板
    set_clipboard(result)
    time.sleep(0.06)
    wid = selection_owner_window()
    if wid:
        subprocess.run(["xdotool", "windowactivate", "--sync", wid],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.08)
    xdotool_key("ctrl+v")
    if restore:
        time.sleep(0.35)  # 等目标程序读走新剪贴板内容后再还原
        set_clipboard(old_clipboard)
    return 0


def clean_clipboard_once(mode):
    text = get_clipboard()
    if not text:
        return 0
    result = clean(text, mode)
    if result != text:
        set_clipboard(result)
    return 0


def watch_clipboard(mode, interval=0.25):
    """轮询剪贴板，发现变化就清理；通过记录上次写入值避免自我触发循环。"""
    last_written = get_clipboard()
    current = last_written
    try:
        while True:
            time.sleep(interval)
            current = get_clipboard()
            if not current or current == last_written:
                continue
            result = clean(current, mode)
            if result != current:
                set_clipboard(result)
                last_written = result
            else:
                last_written = current
    except KeyboardInterrupt:
        return 0


def main():
    parser = argparse.ArgumentParser(description="删除选中文本中的空格和换行（OneTap 文本动作）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="删除所有空白字符（默认）")
    group.add_argument("--breaks", action="store_true", help="只删除换行，保留词间空格")
    group.add_argument("--smart", action="store_true", help="删换行，英文词之间补一个空格")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--clipboard", action="store_true", help="只处理剪贴板，不模拟 Ctrl+C / Ctrl+V")
    action.add_argument("--watch", action="store_true", help="常驻监听剪贴板，复制即清理")
    parser.add_argument("--restore", action="store_true", help="粘贴后还原原剪贴板内容")
    args = parser.parse_args()

    mode = "breaks" if args.breaks else ("smart" if args.smart else "all")
    need_xdotool = not (args.clipboard or args.watch)
    check_env(need_xdotool)

    if args.watch:
        return watch_clipboard(mode)
    if args.clipboard:
        return clean_clipboard_once(mode)
    return replace_selection(mode, args.restore)


if __name__ == "__main__":
    sys.exit(main())
