#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OneTap 文本处理引擎（纯 Python，无 GTK 依赖）。

一个文本处理块由若干「步骤」按顺序组成，每步是一个 dict：
  t=replace  查找 / 正则替换     find, repl, rx, ci, all
  t=extract  正则提取           find, group, mode(all|first), sep, dedupe
  t=lines    行操作             op, arg
  t=preset   清理空白等预设      op
  t=template 模板输出           tpl（支持 {text} {input} {match} {match:1} {lines}
                                {chars} {date} {time}，{{ }} 输出字面花括号）
  t=table    字面替换对照表      rows=[{find, repl}, ...], ci
  t=if       一层「如果 / 否则」  cond={type, arg}, then=[步骤...], else=[步骤...]
所有步骤都带 on(bool) 开关；除 if 外都可以带 cond={type, arg}（仅当条件成立才执行）；
从预设添加的步骤额外带 key（用于界面显示预设名）。
"""

import re
import time

# 规则类型（自定义规则下拉里可选的四类）
TYPES = [
    ("replace", "查找 / 正则替换"),
    ("extract", "正则提取"),
    ("lines", "行操作"),
    ("preset", "清理空白"),
]

# P1 新增的步骤类型：模板输出 / 字面替换对照表 / 一层如果否则
P1_TYPES = [
    ("template", "模板输出"),
    ("table", "字面替换对照表"),
    ("if", "如果 / 否则（一层分支）"),
]

# 普通自定义步骤可在配方头部切换的类型（if 不参与切换，只能单独添加）
CUSTOM_TYPES = TYPES + [("template", "模板输出"), ("table", "字面替换对照表")]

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

# 模板占位符：token -> 说明（界面上的占位符小按钮与提示）
PLACEHOLDERS = [
    ("{text}", "进入这一步时的当前文字"),
    ("{input}", "触发块时的原始文字（选区 / 剪贴板）"),
    ("{match}", "最近一次正则替换 / 提取的第一个匹配"),
    ("{match:1}", "同一匹配里的第 1 个括号分组"),
    ("{lines}", "当前文字的行数"),
    ("{chars}", "当前文字的字符数"),
    ("{date}", "今天的日期，如 2027-01-01"),
    ("{time}", "当前时间，时:分"),
]

# 每步条件开关（also 用于「如果 / 否则」）
COND_TYPES = [
    ("always", "总是执行"),
    ("contains", "仅当 包含…"),
    ("notContains", "仅当 不包含…"),
    ("regex", "仅当 匹配正则…"),
    ("notRegex", "仅当 不匹配正则…"),
    ("empty", "仅当 为空"),
    ("notEmpty", "仅当 不为空"),
    ("longer", "仅当 字数 > N"),
    ("linesOver", "仅当 行数 > N"),
]
IF_COND_TYPES = [c for c in COND_TYPES if c[0] != "always"]
COND_ARG = ("contains", "notContains", "regex", "notRegex", "longer", "linesOver")
COND_PH = {
    "contains": "关键词，如：http",
    "notContains": "关键词，如：参考",
    "regex": "正则，如：https?://",
    "notRegex": r"正则，如：^\s*$",
    "longer": "字符数，如：200",
    "linesOver": "行数，如：8",
}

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
    {"t": "lines", "on": True, "op": "dropEmpty", "key": "dropEmpty"},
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

# 编辑窗「填入示例」里的示例原文（名字, 文本）
SAMPLES = [
    ("网页段落", SAMPLE_TEXT),
    ("链接清单",
     "https://cn.bing.com/search?q=onetap\n"
     "  https://github.com/AaronJP/onetap  \n"
     "https://github.com/AaronJP/onetap\n"
     "https://aaronjp.github.io/onetap/\n"),
    ("会议记录",
     "\u3000\u3000会议记录 · 2027-01-01\n\n参会：张三、李四、王五\n\n"
     "摘要：本季度重点推进 OneTap 面板\n决定：每周五下午同步进度，  会议改到周一\n\n"
     "链接：https://github.com/AaronJP/onetap\n\n备注：请提前准备周报\n"),
    ("术语草稿",
     "周会纪要：QA 反馈本周 ASAP 要修复的两个问题，OK 后同步给产品。\n\n"
     "下周安排：周会照常，ASAP 提交测试报告，qa 结果已确认。"),
    ("无链接短文",
     "您好，关于您反馈的登录问题，我们已经记录并转交技术同学处理。\n"
     "预计 1-2 个工作日内回复您，感谢理解。"),
    ("订单消息", "您好，您的订单：A-1024 已发货，预计明天送达，请注意查收。"),
]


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
    if t == "template":
        return {"t": "template", "on": True, "tpl": ""}
    if t == "table":
        return {"t": "table", "on": True,
                "rows": [{"find": "", "repl": ""}, {"find": "", "repl": ""}], "ci": True}
    if t == "if":
        return {"t": "if", "on": True, "cond": {"type": "contains", "arg": ""},
                "then": [], "else": []}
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


def normalize_cond(cond, allow_always=True):
    """规范化一个执行条件；无条件/总是返回 None。非法时抛 ValueError。"""
    if cond is None or cond == "":
        if allow_always:
            return None
        raise ValueError("「如果 / 否则」需要一个条件")
    if not isinstance(cond, dict):
        if allow_always:
            return None
        raise ValueError("「如果 / 否则」的条件格式不正确")
    ctype = str(cond.get("type") or "always")
    if ctype == "always":
        if allow_always:
            return None
        raise ValueError("「如果 / 否则」的条件不能是「总是执行」")
    valid = {c[0] for c in IF_COND_TYPES}
    if ctype not in valid:
        raise ValueError(f"未知的执行条件：{ctype}")
    arg = cond.get("arg", "")
    arg = "" if arg is None else str(arg)
    if ctype in ("longer", "linesOver"):
        try:
            arg = str(int(str(arg).strip()))
        except (TypeError, ValueError):
            arg = "0"
    elif ctype in ("empty", "notEmpty"):
        arg = ""
    return {"type": ctype, "arg": arg}


def normalize_rule(rule):
    """把一条规则补全为统一结构；格式非法时抛 ValueError。"""
    if not isinstance(rule, dict):
        raise ValueError("处理步骤格式不正确")
    key = rule.get("key")
    if isinstance(key, str) and key in PRESETS:
        out = preset_rule(key)
    else:
        t = str(rule.get("t") or "")
        if t not in ("replace", "extract", "lines", "preset", "template", "table", "if"):
            raise ValueError(f"未知的处理类型：{t or '（空）'}")
        out = new_rule(t)
    out["on"] = _as_bool(rule.get("on", out.get("on", True)), True)
    t = out["t"]
    if t == "if":
        out["cond"] = normalize_cond(rule.get("cond"), allow_always=False)
        for bk in ("then", "else"):
            raw = rule.get(bk, out.get(bk, []))
            if raw is None:
                raw = []
            if not isinstance(raw, (list, tuple)):
                raise ValueError("「如果 / 否则」的分支必须是步骤列表")
            subs = []
            for sub in raw:
                sr = normalize_rule(sub)
                if sr.get("t") == "if":
                    raise ValueError("「如果 / 否则」分支内不能再嵌套「如果 / 否则」（只支持一层）")
                subs.append(sr)
            out[bk] = subs
        return out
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
    elif t == "template":
        out["tpl"] = str(rule.get("tpl", out.get("tpl", "")) or "")
    elif t == "table":
        raw_rows = rule.get("rows", out.get("rows", []))
        if raw_rows is None:
            raw_rows = []
        if not isinstance(raw_rows, (list, tuple)):
            raise ValueError("字面替换表的对照行必须是列表")
        rows = []
        for row in raw_rows:
            if isinstance(row, dict):
                rows.append({"find": str(row.get("find", "") or ""),
                             "repl": str(row.get("repl", "") or "")})
        out["rows"] = rows
        out["ci"] = _as_bool(rule.get("ci", out.get("ci", True)), True)
    cond = normalize_cond(rule.get("cond"))
    if cond:
        out["cond"] = cond
    else:
        out.pop("cond", None)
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


# ---------------- 条件判断与执行引擎 ----------------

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


def _line_count(text):
    if text == "":
        return 0
    return len(re.split(r"\r?\n", text))


def eval_cond(cond, text):
    """判断条件是否成立；条件里的正则写错时抛 ValueError。"""
    if not cond or cond.get("type") in (None, "", "always"):
        return True
    ctype = cond.get("type")
    arg = "" if cond.get("arg") is None else str(cond.get("arg"))
    if ctype == "contains":
        return arg in text
    if ctype == "notContains":
        return arg not in text
    if ctype == "regex":
        try:
            return re.search(arg, text, re.MULTILINE) is not None
        except re.error as e:
            raise ValueError(f"条件里的正则写错：{e}")
    if ctype == "notRegex":
        try:
            return re.search(arg, text, re.MULTILINE) is None
        except re.error as e:
            raise ValueError(f"条件里的正则写错：{e}")
    if ctype == "empty":
        return text == ""
    if ctype == "notEmpty":
        return text != ""
    if ctype == "longer":
        return len(text) > _to_int(arg, 0)
    if ctype == "linesOver":
        return _line_count(text) > _to_int(arg, 0)
    return True


def template_render(tpl, text, ctx):
    """渲染模板里的占位符；不认识的占位符原样保留，{{ }} 输出字面花括号。"""
    state = ctx or {}

    def repl(m):
        whole = m.group(0)
        if whole == "{{":
            return "{"
        if whole == "}}":
            return "}"
        name = (m.group(1) or "").lower()
        grp = m.group(2)
        if name == "text":
            return text
        if name == "input":
            return str(state.get("input", text))
        if name == "lines":
            return str(_line_count(text))
        if name == "chars":
            return str(len(text))
        if name == "date":
            return time.strftime("%Y-%m-%d")
        if name == "time":
            return time.strftime("%H:%M")
        if name == "match":
            match = state.get("match")
            if not match:
                return ""
            n = int(grp) if grp else 0
            if n < len(match) and match[n] is not None:
                return str(match[n])
            return ""
        return whole

    return re.sub(r"\{\{|\}\}|\{([a-zA-Z]+)(?::(\d))?\}", repl, str(tpl or ""))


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


def apply_step(text, rule, ctx=None):
    """执行单步（不含 if）；ctx 用于共享原始文字与最近匹配。"""
    r = normalize_rule(rule)
    if ctx is None:
        ctx = {"input": text, "text": text, "match": None}
    t = r["t"]

    if t == "if":
        raise ValueError("「如果 / 否则」需要在流水线中执行")

    if t == "replace":
        find = r["find"]
        if find == "":
            return text
        flags = re.IGNORECASE if r["ci"] else 0
        count = 0 if r["all"] else 1
        if r["rx"]:
            pat = re.compile(find, flags)
            m = pat.search(text)
            if m:
                ctx["match"] = [m.group(0)] + list(m.groups())
            return pat.sub(_build_replacement(r["repl"], pat), text, count=count)
        pat = re.compile(re.escape(find), flags)
        m = pat.search(text)
        if m:
            ctx["match"] = [m.group(0)]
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
            if ctx.get("match") is None:
                ctx["match"] = [m.group(0)] + list(m.groups())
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

    if t == "template":
        return template_render(r["tpl"], text, ctx)

    if t == "table":
        out = text
        flags = re.IGNORECASE if r["ci"] else 0
        for row in r.get("rows") or []:
            find = row.get("find", "")
            if find == "":
                continue
            repl = row.get("repl", "")
            out = re.sub(re.escape(find), lambda _m, rep=repl: rep, out, flags=flags)
        return out

    return text


class _StepError(Exception):
    """流水线步骤错误（消息已带「第 N 步出错：」前缀）。"""


def _run_rule_list(rules, state, trace, prefix=""):
    """按顺序执行规则列表，把每步状态写入 trace。"""
    for i, raw in enumerate(rules or []):
        entry = {"status": "run"}
        trace.append(entry)
        at = f"{prefix}第 {i + 1} 步）" if prefix else f"第 {i + 1} 步"
        try:
            r = normalize_rule(raw)
        except ValueError as e:
            entry["status"] = "error"
            raise _StepError(f"{at}出错：{e}")
        if not r.get("on", True):
            entry["status"] = "off"
            continue
        try:
            if r["t"] == "if":
                branch = "then" if eval_cond(r.get("cond"), state["text"]) else "else"
                entry["status"] = branch
                entry["then_trace"] = []
                entry["else_trace"] = []
                sub = r.get("then") if branch == "then" else r.get("else")
                sub_trace = entry["then_trace"] if branch == "then" else entry["else_trace"]
                sub_prefix = at + ("（然后分支" if branch == "then" else "（否则分支")
                _run_rule_list(sub or [], state, sub_trace, sub_prefix)
                continue
            cond = r.get("cond")
            if cond is not None and not eval_cond(cond, state["text"]):
                entry["status"] = "skip"
                continue
            state["text"] = apply_step(state["text"], r, state)
        except _StepError:
            if entry["status"] == "run":
                entry["status"] = "error"
            raise
        except Exception as e:
            if entry["status"] == "run":
                entry["status"] = "error"
            raise _StepError(f"{at}出错：{e}")


def apply_pipeline(text, rules):
    """按顺序执行所有启用的步骤。

    返回 {"text": 结果, "error": 错误信息或 None, "trace": 每步执行轨迹}。
    trace 与顶层步骤一一对应，元素形如：
      {"status": "run|skip|off|error|then|else"}
      if 步骤另有 "then_trace"/"else_trace"（仅实际走的分支会填充）。
    """
    cur = text if isinstance(text, str) else ""
    state = {"input": cur, "text": cur, "match": None}
    trace = []
    try:
        _run_rule_list(rules or [], state, trace, "")
    except _StepError as e:
        return {"text": state["text"], "error": str(e), "trace": trace}
    except Exception as e:
        return {"text": state["text"], "error": str(e), "trace": trace}
    return {"text": state["text"], "error": None, "trace": trace}


# ---------------- 展示辅助 ----------------

def _cut(v, n=16):
    v = str(v or "")
    return v if len(v) <= n else v[:n] + "…"


def cond_short(cond):
    """条件的简短说法（不带「仅当」前缀）：含「x」/ 匹配 /…/ / 为空 / 字数 > 100。"""
    if not cond or cond.get("type") in (None, "", "always"):
        return "总是"
    ctype = cond.get("type")
    arg = "" if cond.get("arg") is None else str(cond.get("arg"))
    a = _cut(arg, 9) if arg else ""
    if ctype == "contains":
        return f"含「{a}」" if a else "含…"
    if ctype == "notContains":
        return f"不含「{a}」" if a else "不含…"
    if ctype == "regex":
        return f"匹配 /{a}/" if a else "匹配…"
    if ctype == "notRegex":
        return f"不匹配 /{a}/" if a else "不匹配…"
    if ctype == "empty":
        return "为空"
    if ctype == "notEmpty":
        return "不为空"
    if ctype == "longer":
        return f"字数 > {arg or 0}"
    if ctype == "linesOver":
        return f"行数 > {arg or 0}"
    return "总是"


def cond_label(cond):
    """条件 chip 上显示的文字：总是 / 仅当 含「x」…"""
    if not cond or cond.get("type") in (None, "", "always"):
        return "总是"
    return "仅当 " + cond_short(cond)


def _rule_base_title(r):
    key = r.get("key")
    if isinstance(key, str) and key in PRESETS:
        p = PRESETS[key]
        name = p["name"]
        if p.get("argPh") and r.get("arg"):
            name += f"「{_cut(r['arg'])}」"
        return name
    t = r["t"]
    if t == "if":
        tn = len(r.get("then") or [])
        en = len(r.get("else") or [])
        return f"如果 {cond_short(r.get('cond'))}：然后 {tn} 步 / 否则 {en} 步"
    if t == "replace":
        return ("正则替换" if r["rx"] else "查找替换") + (
            "：" + _cut(r["find"]) if r["find"] else "（未填写）")
    if t == "extract":
        return "正则提取" + ("：" + _cut(r["find"]) if r["find"] else "（未填写）")
    if t == "lines":
        name = LINE_OPS.get(r["op"], ("行操作", False))[0]
        return name + (f"「{_cut(r['arg'])}」" if r["arg"] else "")
    if t == "template":
        tpl = r.get("tpl", "")
        if not tpl:
            return "模板输出（未填写）"
        return "模板输出：" + _cut(tpl.replace("\n", "⏎"), 14)
    if t == "table":
        n = len([x for x in (r.get("rows") or []) if x.get("find")])
        if not n:
            return "字面替换表（未填写）"
        first = [x for x in r["rows"] if x.get("find")][0]
        return f"字面替换表：{_cut(first['find'], 6)}→{_cut(first['repl'], 6)} 等 {n} 组"
    return "清理 · " + PRESET_OPS.get(r["op"], r["op"])


def rule_title(rule):
    """一条规则的简短标题（用于预览、导入确认与导出摘要）。"""
    try:
        r = normalize_rule(rule)
    except ValueError:
        return "（无效步骤）"
    base = _rule_base_title(r)
    if r["t"] != "if" and r.get("cond"):
        base += f"（{cond_label(r['cond'])}）"
    return base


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
