#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Wolai 块合并 / 块分拆：框选 -> 点按钮 -> 原地替换。

Wolai 网页版的剪贴板约定：
  - 块与块之间复制为 \\n\\n（空行）
  - 同一块内的软换行复制为单个 \\n

块合并：把多个块合成一个块，块内仍分多行（\\n\\n -> \\n），
        先删原选中块、光标回到原位，再 Ctrl+V 插入替换。
块分拆：把一个块内多行拆成多个块（\\n -> \\n\\n），
        先删块内文字留下原位空块，再 Ctrl+V。
"""

import argparse
import os
import re
import subprocess
import sys
import time


def read_clip():
    r = subprocess.run(["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
                       capture_output=True, timeout=1)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def write_clip(text):
    p = subprocess.Popen(["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"],
                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p.communicate(text.encode("utf-8"), timeout=1)


def press(key):
    subprocess.run(["xdotool", "key", "--clearmodifiers", "--delay", "10", key],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)


def focus():
    """焦点切回点击面板前的窗口。不用 --sync：Wolai 的隐藏 Chromium clipboard
    辅助窗口会让 --sync 卡十几秒。"""
    wid = os.environ.get("ONETAP_LAST_WID", "").strip()
    if not wid.isdigit():
        try:
            wid = subprocess.check_output(["xdotool", "getactivewindow"], text=True,
                                          stderr=subprocess.DEVNULL, timeout=0.5).strip()
        except Exception:
            wid = ""
    if wid.isdigit():
        subprocess.run(["xdotool", "windowactivate", wid],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
        time.sleep(0.05)


def to_single_block(text):
    """多个块 -> 一个块：块间空行压成块内单个软换行。"""
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n{2,}", "\n", t).strip("\n")


def to_many_blocks(text):
    """一个块内多行 -> 多个块：块内换行变成块间空行。"""
    t = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    return re.sub(r"\n+", "\n\n", t)


def do_merge():
    """块合并：删除原选中块，在原位置插入一个块（块内保留多行）。"""
    focus()
    press("ctrl+c")
    time.sleep(0.15)
    text = read_clip()
    if not text:
        return 1

    merged = to_single_block(text)
    if merged == text:
        return 0

    write_clip(merged)
    time.sleep(0.05)
    # Wolai 粘贴纯文本不会覆盖选中块，只会插在选区末尾下方；
    # 先删掉选中的块（光标落到紧随其后的块），再 Up 回到前一个块末尾，
    # 此时 Ctrl+V 即在被删块的原位置插入合并后的一个块（不按 End，避免页面滚到底部）。
    press("BackSpace")
    time.sleep(0.10)
    press("Up")
    time.sleep(0.06)
    press("ctrl+v")
    time.sleep(0.15)
    return 0


def do_split():
    """块分拆：一个块内多行拆成多个块。"""
    focus()
    press("ctrl+c")
    time.sleep(0.15)
    text = read_clip()
    if not text:
        return 1

    split = to_many_blocks(text)
    if split == text:
        return 0

    write_clip(split)
    time.sleep(0.05)
    press("BackSpace")  # 清掉单块内文字，空块留在原位
    time.sleep(0.05)
    press("ctrl+v")
    time.sleep(0.15)
    return 0


def main():
    p = argparse.ArgumentParser(description="Wolai 块合并 / 块分拆")
    p.add_argument("--action", choices=("merge", "split"), required=True)
    args = p.parse_args()
    return do_merge() if args.action == "merge" else do_split()


if __name__ == "__main__":
    sys.exit(main())
