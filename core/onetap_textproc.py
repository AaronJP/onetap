#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OneTap 文本处理引擎（纯 Python，无 GTK 依赖）。

一个文本处理块由若干「步骤」按顺序组成，每步是一个 dict：
  t=replace  查找 / 正则替换     find, repl, rx, ci, all
  t=extract  正则提取           find, group, mode(all|first), sep, dedupe
  t=lines    行操作             op, arg
  t=preset   清理空白等预设      op
所有步骤都带 on(bool) 开关；从预设添加的步骤额外带 key（用于界面显示预设名）。
"""

import re

# 规则类型（自定义规则下拉里可选的四类）
TYPES = [
    ("replace", "查找 / 正则替换"),
    ("extract", "正则提取"),
    ("lines", "行操作"),
    ("preset", "清理空白"),
]

# 行操作：op -> (名称, 是否需要参数)
LINE_OPS = {
    "dropEmpty": ("删除空行", False),
    "trim": ("每行去首尾空白", False),
    "dedupe": ("行去重", False),
    "sortAsc": ("升序排序", False),
    "sortDesc": ("降序排序", False),
    "reverse": ("行倒序", False),
    "filterIn": ("只保留含关键词的行", True),
    "filterOut": ("删除含关键词的行", True),
    "prefix": ("每行前加内容", True),
    "suffix": ("每行后加内容", True),
    "first": ("只保留前 N 行", True),
    "last": ("只保留后 N 行", True),
}

ARG_PH = {
    "filterIn": "关键词（包含它的行保留；留空不过滤）",
    "filterOut": "关键词（包含它的行删掉；留空不过滤）",
    "prefix": "加在每行开头，如：- ",
    "suffix": "加在每行末尾，如：；",
    "first": "N",
    "last": "N",
}

PRESET_OPS = {
    "squeeze": "压缩连续空格",
    "joinlines": "智能合并换行",
    "trimAll": "去掉整段首尾空白",
    "stripinvis": "去除不可见字符",
    "full2half": "全角转半角",
    "half2full": "半角转全角",
}

SEPS = [
    ("\n", "换行分隔"),
    (" ", "空格分隔"),
    ("，", "逗号分隔"),
    ("", "直接相连"),
]

# 预设表：key -> {name, desc, argPh?, step}
PRESETS = {
    "squeeze": {"name": "压缩连续空格", "desc": "多个空格合并成一个",
                "step": {"t": "preset", "op": "squeeze"}},
    "joinlines": {"name": "智能合并换行", "desc": "断行接成一段，中文不加空格",
                  "step": {"t": "preset", "op": "joinlines"}},
    "trimLines": {"name": "每行去首尾空白", "desc": "删掉行首行尾的空格",
                  "step": {"t": "lines", "op": "trim"}},
    "trimAll": {"name": "去掉整段首尾空白", "desc": "",
                "step": {"t": "preset", "op": "trimAll"}},
    "stripinvis": {"name": "去除不可见字符", "desc": "零宽字符、控制符",
                   "step": {"t": "preset", "op": "stripinvis"}},
    "full2half": {"name": "全角转半角", "desc": "全角字母数字标点转半角",
                  "step": {"t": "preset", "op": "full2half"}},
    "half2full": {"name": "半角转全角", "desc": "半角字母数字标点转全角",
                  "step": {"t": "preset", "op": "half2full"}},
    "stripHtml": {"name": "去 HTML 标签", "desc": "把 <p> 这类标签删掉",
                  "step": {"t": "replace", "rx": True, "ci": True, "all": True,
                           "find": "<[^>]+>", "repl": ""}},
    "dropEmpty": {"name": "删除空行", "desc": "",
                  "step": {"t": "lines", "op": "dropEmpty"}},
    "dedupe": {"name": "行去重", "desc": "删掉重复的行",
               "step": {"t": "lines", "op": "dedupe"}},
    "sortAsc": {"name": "升序排序", "desc": "按行排序",
                "step": {"t": "lines", "op": "sortAsc"}},
    "sortDesc": {"name": "降序排序", "desc": "",
                 "step": {"t": "lines", "op": "sortDesc"}},
    "reverse": {"name": "行倒序", "desc": "上下颠倒",
                "step": {"t": "lines", "op": "reverse"}},
    "prefix": {"name": "每行前加内容", "desc": "如：- ", "argPh": "加在每行开头，如：- ",
               "step": {"t": "lines", "op": "prefix", "arg": "- "}},
    "suffix": {"name": "每行后加内容", "desc": "如：；", "argPh": "加在每行末尾，如：；",
               "step": {"t": "lines", "op": "suffix", "arg": ""}},
    "firstN": {"name": "只保留前 N 行", "desc": "填数字", "argPh": "N",
               "step": {"t": "lines", "op": "first", "arg": "5"}},
    "lastN": {"name": "只保留后 N 行", "desc": "填数字", "argPh": "N",
              "step": {"t": "lines", "op": "last", "arg": "5"}},
    "filterIn": {"name": "只留含关键词的行", "desc": "填关键词",
                 "argPh": ARG_PH["filterIn"],
                 "step": {"t": "lines", "op": "filterIn", "arg": ""}},
    "filterOut": {"name": "删含关键词的行", "desc": "填关键词",
                  "argPh": ARG_PH["filterOut"],
                  "step": {"t": "lines", "op": "filterOut", "arg": ""}},
    "extractLinks": {"name": "提取网址", "desc": "把所有 http(s) 链接挑出来",
                     "step": {"t": "extract", "find": r"https?:\/\/[^\s，。；、）)】\]>\"']+",
                              "group": 0, "mode": "all", "sep": "\n", "dedupe": True}},
    "extractMails": {"name": "提取邮箱", "desc": "例：hello@example.com",
                     "step": {"t": "extract", "find": r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                              "group": 0, "mode": "all", "sep": "\n", "dedupe": True}},
    "extractNums": {"name": "提取数字", "desc": "挑出所有数字",
                    "step": {"t": "extract", "find": r"\d+(?:\.\d+)?",
                             "group": 0, "mode": "all", "sep": "，", "dedupe": False}},
}

PALETTE_GROUPS = [
    {"name": "空白与换行", "keys": ["squeeze", "joinlines", "trimLines", "trimAll", "stripinvis"]},
    {"name": "行整理", "keys": ["dropEmpty", "dedupe", "sortAsc", "sortDesc", "reverse"]},
    {"name": "每行增删", "keys": ["prefix", "suffix", "firstN", "lastN", "filterIn", "filterOut"]},
    {"name": "字符与网页", "keys": ["full2half", "half2full", "stripHtml"]},
    {"name": "一键提取", "keys": ["extractLinks", "extractMails", "extractNums"]},
]

# 方案 B 顶部 4 个高频快捷
QUICK_KEYS = ["squeeze", "dropEmpty", "joinlines", "extractLinks"]

# 新文本处理块默认配方（与方案 B 演示一致：先把常见清理做掉）
DEFAULT_RULES = [
    {"t": "lines", "on": True, "op": "trim", "arg": "", "key": "trimLines"},
    {"t": "preset", "on": True, "op": "squeeze", "key": "squeeze"},
    {"t": "lines", "on": True, "op": "dropEmpty", "arg": "", "key": "dropEmpty"},
]

# 编辑窗试运行默认示例原文（可改，也可一键读取当前选区 / 剪贴板）
SAMPLE_TEXT = (
    "\u3000\u3000这是一段从网页上复制下来的文字，里面混着全角空格、  多余的空格，"
    "还有 English words。\u200b\n"
    "\n\n\n"
    "并且中间有很多空行……   \n\n"
    "第二段内容，带有链接 https://example.com/a?x=1 和邮箱 hello@example.com 。\n\n"
    "最后一行，   \n\n\n"
)


# ---------------- 规则规范化 ----------------

def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off", ""):
            return False
    return default


def new_rule(t):
    """返回某种自定义类型的空白规则。"""
    if t == "replace":
        return {"t": "replace", "on": True, "find": "", "repl": "",
                "rx": False, "ci": True, "all": True}
    if t == "extract":
        return {"t": "extract", "on": True, "find": "", "group": 0,
                "mode": "all", "sep": "\n", "dedupe": False}
    if t == "lines":
        return {"t": "lines", "on": True, "op": "dropEmpty", "arg": ""}
    if t == "preset":
        return {"t": "preset", "on": True, "op": "squeeze"}
    raise ValueError(f"未知的处理类型：{t}")


def preset_rule(key):
    """按预设 key 生成一条规则（title 显示预设名，step 填默认参数）。"""
    if key not in PRESETS:
        raise KeyError(key)
    r = dict(PRESETS[key]["step"])
    out = {"t": r["t"], "on": True}
    for k, v in r.items():
        if k != "t":
            out[k] = v
    out["key"] = key
    return out


def normalize_rule(rule):
    """把一条规则补全为统一结构；格式非法时抛 ValueError。"""
    if not isinstance(rule, dict):
        raise ValueError("处理步骤格式不正确")
    key = rule.get("key")
    if isinstance(key, str) and key in PRESETS:
        out = preset_rule(key)
    else:
        t = str(rule.get("t") or "")
        if t not in ("replace", "extract", "lines", "preset"):
            raise ValueError(f"未知的处理类型：{t or '（空）'}")
        out = new_rule(t)
    out["on"] = _as_bool(rule.get("on", out.get("on", True)), True)
    t = out["t"]
    if t == "replace":
        out["find"] = str(rule.get("find", out.get("find", "")) or "")
        out["repl"] = str(rule.get("repl", out.get("repl", "")) or "")
        out["rx"] = _as_bool(rule.get("rx", out.get("rx", False)), False)
        out["ci"] = _as_bool(rule.get("ci", out.get("ci", True)), True)
        out["all"] = _as_bool(rule.get("all", out.get("all", True)), True)
    elif t == "extract":
        out["find"] = str(rule.get("find", out.get("find", "")) or "")
        try:
            g = int(rule.get("group", out.get("group", 0)) or 0)
        except (TypeError, ValueError):
            g = 0
        out["group"] = max(0, min(9, g))
        out["mode"] = "first" if str(rule.get("mode", out.get("mode", "all"))) == "first" else "all"
        sep = rule.get("sep", out.get("sep", "\n"))
        if sep == "\\n":
            sep = "\n"
        out["sep"] = sep if isinstance(sep, str) else "\n"
        out["dedupe"] = _as_bool(rule.get("dedupe", out.get("dedupe", False)), False)
    elif t == "lines":
        op = str(rule.get("op", out.get("op", "dropEmpty")) or "dropEmpty")
        out["op"] = op if op in LINE_OPS else "dropEmpty"
        arg = rule.get("arg", out.get("arg", ""))
        out["arg"] = "" if arg is None else str(arg)
    elif t == "preset":
        op = str(rule.get("op", out.get("op", "squeeze")) or "squeeze")
        out["op"] = op if op in PRESET_OPS else "squeeze"
    return out


def normalize_rules(rules, strict=True):
    """规范化规则列表。strict=True 遇非法步骤抛 ValueError；否则跳过非法步骤。"""
    if rules is None:
        rules = []
    if not isinstance(rules, (list, tuple)):
        if strict:
            raise ValueError("处理步骤（rules）必须是列表")
        return []
    out, errs = [], []
    for i, raw in enumerate(rules):
        try:
            out.append(normalize_rule(raw))
        except ValueError as e:
            errs.append(f"第 {i + 1} 步：{e}")
            if not strict:
                continue
    if strict and errs:
        raise ValueError("；".join(errs))
    return out


# ---------------- 执行引擎 ----------------

_CJK_RE = re.compile(r"[\u3000-\u303F\u3400-\u9FFF\uFF00-\uFFEF]")
_INVIS_RE = re.compile(r"[\u200B-\u200D\uFEFF\u0000-\u0008\u000B\u000C\u000E-\u001F]")
_FULL_RE = re.compile(r"[\uFF01-\uFF5E]")
_HALF_RE = re.compile(r"[\x21-\x7E]")


def _is_cjk(ch):
    return bool(ch) and bool(_CJK_RE.match(ch))


def _to_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _build_replacement(repl, pat):
    """把替换文本解析成字面量 + $1/${name} 分组引用；分组不存在时抛 ValueError。"""
    parts, lit = [], []
    i, n = 0, len(repl)

    def flush():
        if lit:
            parts.append(("lit", "".join(lit)))
            lit.clear()

    while i < n:
        c = repl[i]
        if c == "$" and i + 1 < n:
            nxt = repl[i + 1]
            if nxt == "$":
                lit.append("$")
                i += 2
                continue
            if nxt.isdigit():
                j = i + 1
                while j < n and repl[j].isdigit():
                    j += 1
                ref = int(repl[i + 1:j])
                if ref > pat.groups:
                    raise ValueError(
                        f"替换内容里的 ${ref} 没有对应的分组（此正则共有 {pat.groups} 个分组）")
                flush()
                parts.append(("ref", ref))
                i = j
                continue
            if nxt == "{":
                j = repl.find("}", i + 2)
                if j > 0:
                    name = repl[i + 2:j]
                    if name not in pat.groupindex:
                        raise ValueError(f"替换内容里的 ${{{name}}} 没有对应的命名分组")
                    flush()
                    parts.append(("ref", name))
                    i = j + 1
                    continue
        lit.append(c)
        i += 1
    flush()

    def fn(m):
        out = []
        for kind, val in parts:
            if kind == "lit":
                out.append(val)
            else:
                g = m.group(val)
                out.append(g if g is not None else "")
        return "".join(out)

    return fn


def apply_step(text, rule):
    r = normalize_rule(rule)
    t = r["t"]

    if t == "replace":
        find = r["find"]
        if find == "":
            return text
        flags = re.IGNORECASE if r["ci"] else 0
        count = 0 if r["all"] else 1
        if r["rx"]:
            pat = re.compile(find, flags)
            return pat.sub(_build_replacement(r["repl"], pat), text, count=count)
        pat = re.compile(re.escape(find), flags)
        if r["repl"] == "":
            return pat.sub("", text, count=count)
        return pat.sub(lambda _m: r["repl"], text, count=count)

    if t == "extract":
        find = r["find"]
        if find == "":
            return text
        pat = re.compile(find)
        g = r["group"]
        out = []
        guard = 0
        for m in pat.finditer(text):
            v = (m.group(g) or "") if g <= pat.groups else ""
            if v != "":
                out.append(v)
            if r["mode"] == "first":
                break
            guard += 1
            if guard > 20000:
                break
        if r["dedupe"]:
            seen, ded = set(), []
            for v in out:
                if v not in seen:
                    seen.add(v)
                    ded.append(v)
            out = ded
        return r["sep"].join(out)

    if t == "lines":
        lines = re.split(r"\r?\n", text)
        op, arg = r["op"], r["arg"]
        n = _to_int(arg, 0)
        if op == "dropEmpty":
            lines = [l for l in lines if l.strip() != ""]
        elif op == "trim":
            lines = [l.strip() for l in lines]
        elif op == "dedupe":
            seen, uniq = set(), []
            for l in lines:
                if l not in seen:
                    seen.add(l)
                    uniq.append(l)
            lines = uniq
        elif op == "sortAsc":
            lines = sorted(lines, key=lambda s: s.casefold())
        elif op == "sortDesc":
            lines = sorted(lines, key=lambda s: s.casefold(), reverse=True)
        elif op == "reverse":
            lines = list(reversed(lines))
        elif op == "filterIn":
            if arg != "":
                lines = [l for l in lines if arg in l]
        elif op == "filterOut":
            if arg != "":
                lines = [l for l in lines if arg not in l]
        elif op == "prefix":
            lines = [l if l == "" else arg + l for l in lines]
        elif op == "suffix":
            lines = [l if l == "" else l + arg for l in lines]
        elif op == "first":
            lines = lines[:n] if n > 0 else []
        elif op == "last":
            lines = lines[-n:] if n > 0 else []
        return "\n".join(lines)

    if t == "preset":
        op = r["op"]
        if op == "squeeze":
            return re.sub(r"[ \t\u3000]+", " ", text)
        if op == "joinlines":
            parts = [l.strip() for l in re.split(r"\r?\n", text)]
            parts = [l for l in parts if l != ""]
            if not parts:
                return ""
            out = parts[0]
            for p in parts[1:]:
                if _is_cjk(out[-1]) or _is_cjk(p[0]):
                    out += p
                else:
                    out += " " + p
            return out
        if op == "trimAll":
            return text.strip()
        if op == "stripinvis":
            return _INVIS_RE.sub("", text)
        if op == "full2half":
            s = _FULL_RE.sub(lambda m: chr(ord(m.group(0)) - 0xFEE0), text)
            return s.replace("\u3000", " ")
        if op == "half2full":
            return _HALF_RE.sub(lambda m: chr(ord(m.group(0)) + 0xFEE0), text)
    return text


def apply_pipeline(text, rules):
    """按顺序执行所有启用的步骤，返回 {"text": 结果, "error": 错误信息或 None}。"""
    cur = text if isinstance(text, str) else ""
    for i, raw in enumerate(rules or []):
        try:
            r = normalize_rule(raw)
        except ValueError as e:
            return {"text": cur, "error": f"第 {i + 1} 步出错：{e}"}
        if not r.get("on", True):
            continue
        try:
            cur = apply_step(cur, r)
        except Exception as e:
            return {"text": cur, "error": f"第 {i + 1} 步出错：{e}"}
    return {"text": cur, "error": None}


# ---------------- 展示辅助 ----------------

def _cut(v, n=16):
    v = str(v or "")
    return v if len(v) <= n else v[:n] + "…"


def rule_title(rule):
    """一条规则的简短标题（用于预览、导入确认与导出摘要）。"""
    try:
        r = normalize_rule(rule)
    except ValueError:
        return "（无效步骤）"
    key = r.get("key")
    if isinstance(key, str) and key in PRESETS:
        p = PRESETS[key]
        name = p["name"]
        if p.get("argPh") and r.get("arg"):
            name += f"「{_cut(r['arg'])}」"
        return name
    t = r["t"]
    if t == "replace":
        return ("正则替换" if r["rx"] else "查找替换") + (
            "：" + _cut(r["find"]) if r["find"] else "（未填写）")
    if t == "extract":
        return "正则提取" + ("：" + _cut(r["find"]) if r["find"] else "（未填写）")
    if t == "lines":
        name = LINE_OPS.get(r["op"], ("行操作", False))[0]
        return name + (f"「{_cut(r['arg'])}」" if r["arg"] else "")
    return "清理 · " + PRESET_OPS.get(r["op"], r["op"])


def pipeline_summary(rules, limit=6):
    """规则列表摘要，如「每行去首尾空白 → 压缩连续空格 → 删除空行」。"""
    rules = normalize_rules(rules, strict=False)
    if not rules:
        return "（未添加处理步骤）"
    names = [rule_title(r) for r in rules if r.get("on", True)]
    if not names:
        return "（所有步骤均已停用）"
    if len(names) > limit:
        return " → ".join(names[:limit]) + f" → …（共 {len(names)} 步）"
    return " → ".join(names)


if __name__ == "__main__":
    import sys
    data = sys.stdin.read() if len(sys.argv) < 2 else sys.argv[1]
    print(apply_pipeline(data, DEFAULT_RULES)["text"], end="")
