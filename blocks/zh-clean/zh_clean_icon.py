#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
中文标点整理与繁简转换图标版（OneTap 文本动作）。

设计用途：在文本编辑器里用鼠标选中一段文字 -> 点击桌面/面板上的图标 -> 自动整理并替换选区。
不依赖终端、不依赖快捷键；通过读取 X11 PRIMARY 选区取得选中文本，再把结果粘贴回原处。

处理流程：
  读取选区 -> 去空行 -> 去行尾空白 -> 删 " " / \\n / \\r
  -> 英文标点转中文 -> 繁体标点转简体 -> 去首尾空白
  -> 正则检测是否含繁体字
       是：用「繁简词表」批量替换
       否：先用「简繁词表」再用「繁简词表」批量替换（消除「里/裡/裹」等歧义）
  -> 通知 -> 粘贴替换选区
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

from zh_conv_tables import T2S_TABLE, S2T_TABLE, TRADITIONAL_PATTERN

# 处理步骤顺序
EN_TO_CN_PUNCT = [
    (",", "，"), (";", "；"), (":", "："), ("?", "？"), ("!", "！"),
    (".", "。"), (")", "）"), ("(", "（"), ("[", "“"), ("]", "”"),
    ("──", "——"), ("%", "%"), ("&", "&"), ("'", "‘"),
]
TRAD_TO_SIMP_PUNCT = [
    ("『", "‘"), ("』", "’"), ("「", "“"), ("」", "”"),
    ("［", "“"), ("］", "”"), ("－－", "——"), ("--", "——"),
]


def parse_table(raw):
    result = []
    for line in raw.splitlines():
        if "|" in line:
            old, new = line.split("|", 1)
            if old:
                result.append((old, new))
    return result


T2S_PAIRS = parse_table(T2S_TABLE)
S2T_PAIRS = parse_table(S2T_TABLE)
TRAD_RE = re.compile(TRADITIONAL_PATTERN)


def remove_empty_lines(text):
    return "\n".join(line for line in text.split("\n") if line.strip())


def batch_replace(text, pairs):
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new)
    return text


def clean_text(text):
    """纯文本整理变换。"""
    text = remove_empty_lines(text)          # 去除空行
    text = text.rstrip()                     # trimEnd
    text = text.replace(" ", "")             # 去除空格
    text = text.replace("\x0b", "")          # ^l 软回车
    text = text.replace("\x0c", "")          # ^l 另一种转义解释
    text = text.replace("\n", "")            # 去除 \n
    text = text.replace("\r", "")            # 去除 \r
    text = batch_replace(text, EN_TO_CN_PUNCT)
    text = batch_replace(text, TRAD_TO_SIMP_PUNCT)
    text = text.strip()                      # trim -> 划选文本
    if TRAD_RE.search(text):                 # 含繁体字 -> 繁转简
        return batch_replace(text, T2S_PAIRS), True
    # 不含繁体字 -> 先简转繁再繁转简，用词组表消除歧义（如 里/裡/裹）
    text = batch_replace(text, S2T_PAIRS)
    return batch_replace(text, T2S_PAIRS), True


def get_selection(name):
    r = subprocess.run(["xclip", "-selection", name, "-o", "-t", "UTF8_STRING"],
                       capture_output=True)
    return r.stdout.decode("utf-8", errors="replace") if r.returncode == 0 else ""


def set_clipboard(text):
    p = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    p.communicate(text.encode("utf-8"))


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


def notify(msg, enabled=True):
    """无声弹窗提示，不调用带声音的系统通知。"""
    if enabled:
        try:
            from quiet_notify import notify as quiet_notify
            quiet_notify(msg, 1800)
        except ImportError:
            pass


def main():
    p = argparse.ArgumentParser(description="选中文本 -> 点击图标 -> 去空白、规范标点、繁简互转")
    p.add_argument("--clipboard-only", action="store_true", help="只处理剪贴板，不模拟粘贴")
    p.add_argument("--no-notify", action="store_true", help="不弹桌面通知")
    p.add_argument("--dry-run", action="store_true", help="只把结果打印到终端，不替换")
    args = p.parse_args()

    if not shutil.which("xclip") or not shutil.which("xdotool"):
        sys.exit("缺少依赖：sudo apt install xclip xdotool python3-xlib")

    if args.clipboard_only:
        text = get_selection("clipboard")
    else:
        time.sleep(0.15)  # 等图标点击/选区状态稳定
        text = get_selection("primary") or get_selection("clipboard")
    if not text:
        notify("未读到选中文本，请先用鼠标选中文字", not args.no_notify)
        return 1

    result, _ = clean_text(text)
    if args.dry_run:
        print(result)
        return 0
    if result == text:
        return 0

    old_clipboard = get_selection("clipboard") if not args.clipboard_only else None
    set_clipboard(result)
    if args.clipboard_only:
        return 0

    wid = selection_owner_window()
    if wid:
        subprocess.run(["xdotool", "windowactivate", "--sync", wid],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.08)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "--delay", "12", "ctrl+v"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.25)
    set_clipboard(old_clipboard)
    notify("已将繁体字转换简体！", not args.no_notify)
    return 0


if __name__ == "__main__":
    sys.exit(main())
