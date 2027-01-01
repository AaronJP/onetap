#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF24 / OCR 导出的 TXT 段落重排工具。

三种模式：
  basic     仅删除 " "、"\\t"、"\\n"、"\\r"
  extended  在 basic 基础上额外删除全角空格、NBSP、零宽字符
  reflow    智能把 PDF 物理折行合并成自然段落，并保留真正的段落边界（默认）

用法：
  python3 reflow_txt.py input.txt -o cleaned.txt
  python3 reflow_txt.py input.txt --mode basic -o cleaned.txt
  cat input.txt | python3 reflow_txt.py --mode reflow
"""

import argparse
import re
import sys
import unicodedata

# 仅删除半角空格、制表符与换行
BASIC_CHARS = str.maketrans("", "", " \t\n\r")
EXTRA_INVISIBLE = re.compile(r"[\u00a0\u3000\u200b\u200c\u200d\u2060\ufeff]+")

# 明显的段落/标题起始标志（用于 PDF 导出的中文文本）
NEW_PARA_START = re.compile(
    r"^(?:[ \t\u3000]{2,}"                       # 段首缩进
    r"|第[一二三四五六七八九十百千万零\d]+[章节篇条款部分]"  # 第一章 / 第三条
    r"|[一二三四五六七八九十]+[、.．]"             # 一、 / 二.
    r"|[（(][一二三四五六七八九十\d]+[）)]"        # （一） / (1)
    r"|\d+[.、)）]\s"                            # 1. / 1)
    r"|[-•*·]\s"                                 # 项目符号
    r"|#{1,6}\s"                                 # Markdown 标题
    r")"
)
SENTENCE_END = set("。！？!?；;…")
CLOSING_QUOTE = set("”’」』）)\"'")
CONTINUATION_END = set("，,、:：")
ASCII_WORD = re.compile(r"[A-Za-z0-9]")
CJK_CHARS = r"\u3400-\u9fff\uf900-\ufaff"
CJK_PUNCT = r"，。！？；：、（）【】《》“”‘’「」『』…—·"
CJK_SPACE_LEFT = re.compile(r"(?<=[" + CJK_CHARS + CJK_PUNCT + r"])[ \t\u00a0\u3000]+")
CJK_SPACE_RIGHT = re.compile(r"[ \t\u00a0\u3000]+(?=[" + CJK_CHARS + CJK_PUNCT + r"])")
PUNCT_SPACE_LEFT = re.compile(r"[ \t\u00a0\u3000]+(?=[,.;:!?)\]}])")
INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]+")


def basic_strip(text):
    return text.translate(BASIC_CHARS)


def extended_strip(text):
    return EXTRA_INVISIBLE.sub("", basic_strip(text))


def display_width(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def normalize_line(line):
    """清理 PDF/OCR 在中文字符之间插入的多余空格，保留英文单词间空格。"""
    line = INVISIBLE.sub("", line)
    line = CJK_SPACE_LEFT.sub("", line)
    line = CJK_SPACE_RIGHT.sub("", line)
    line = PUNCT_SPACE_LEFT.sub("", line)
    line = re.sub(r"[ \t\u00a0\u3000]+", " ", line).strip()
    # 中文条款号后习惯留一个空格：第一条 为了…
    line = re.sub(r"(第[一二三四五六七八九十百千万零\d]+[章节篇条款部分])(?=[" + CJK_CHARS + r"])",
                  r"\1 ", line)
    return line


def join_lines(prev, cur):
    """中文直接相连；拉丁字母/数字之间补一个空格；英文连字符断词还原。"""
    if prev.endswith("-") and cur and cur[0].islower() and prev[-2:-1].isalpha():
        prev = prev[:-1]
    elif (prev and cur and ASCII_WORD.match(prev[-1]) and ASCII_WORD.match(cur[0])):
        return prev + " " + cur
    return prev + cur


def is_paragraph_end(line, full_width):
    if not line:
        return True
    if line[-1] in SENTENCE_END:
        return True
    if len(line) >= 2 and line[-1] in CLOSING_QUOTE and line[-2] in SENTENCE_END:
        return True
    # OCR 可能漏掉句末标点：明显短于正常行宽且不以逗号等续句标点结尾
    if full_width and display_width(line) < full_width * 0.5 and line[-1] not in CONTINUATION_END:
        return True
    return False


def reflow_text(text, paragraph_sep="\n\n"):
    """把 PDF 的物理折行还原成自然段落。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = text.split("\n")
    stripped = [normalize_line(ln) for ln in raw_lines]

    # 以正文行宽中位数估算正常行宽
    widths = sorted(display_width(s) for s in stripped if s)
    full_width = widths[len(widths) // 2] if widths else 0

    paragraphs = []
    buf = ""
    for raw, line in zip(raw_lines, stripped):
        if not line:
            if buf:
                paragraphs.append(buf)
                buf = ""
            continue
        if not buf:
            buf = line
            continue
        if NEW_PARA_START.match(raw) or is_paragraph_end(buf, full_width):
            paragraphs.append(buf)
            buf = line
        else:
            buf = join_lines(buf, line)
    if buf:
        paragraphs.append(buf)
    return paragraph_sep.join(paragraphs)


def clean(text, mode, sep="\n\n"):
    if mode == "basic":
        return basic_strip(text)
    if mode == "extended":
        return extended_strip(text)
    return reflow_text(text, sep)


def main():
    p = argparse.ArgumentParser(description="PDF24 / OCR 导出 TXT 的段落重排与空白清理")
    p.add_argument("input", nargs="?", help="输入 TXT 路径，省略时从标准输入读取")
    p.add_argument("-o", "--output", help="输出 TXT 路径，省略时写到标准输出")
    p.add_argument("--mode", choices=["reflow", "basic", "extended"], default="reflow")
    p.add_argument("--sep", default="\n\n", help="reflow 模式下段落分隔符，默认空行")
    args = p.parse_args()

    if args.input:
        with open(args.input, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    else:
        text = sys.stdin.read()

    result = clean(text, args.mode, args.sep.encode().decode("unicode_escape"))

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result)
    else:
        sys.stdout.write(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
