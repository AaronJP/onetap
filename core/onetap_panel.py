#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
OneTap —— Linux Mint Cinnamon 自定义面板与系统托盘。

每个「块」可自定义三种动作：
  command  启动软件或运行命令（含前面做好的 Wolai 块合并/分拆等脚本）
  keys     按顺序模拟任意按键组合，如 "Tab Return Delete" 或 "ctrl+a ctrl+c Tab Return"，
           可插入纯延时 wait:3000（毫秒）实现「先等几秒再截图」等场景
  text     输入一段文字（xdotool type）

特点：
  - GTK3 原生窗口，无边框、可置顶、可拖动、网格布局，点块即执行
  - 窗口不接受焦点，且持续记录最近的活动窗口；模拟按键前先还原焦点，不会把按键发到面板自己
  - 面板内可直接新增/编辑/删除块，配置保存到 ~/.config/onetap-panel/panel.json
  - --toggle 由 Cinnamon 快捷键或桌面图标调用，可随时显示/隐藏面板
  - --quit 彻底退出面板进程（系统托盘「退出」、面板内「退出面板」块；标题栏 ✕ 仅隐藏面板）

键名使用 xdotool 规范：Tab Return Delete BackSpace Escape space Up Down Left Right
Home End F1..F12 ctrl+a alt+Tab shift+Return super 等，组合键用 + 连接，多个按键用空格分隔，
需要间隔可写 "Tab Return@150 Delete"（@后为毫秒）。
"""

import argparse
import json
import os
import queue
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

try:
    import hotkeys
except ImportError:
    hotkeys = None

try:
    from quiet_notify import notify as quiet_notify, STYLE_SPECS, DEFAULT_STYLE
except ImportError:
    quiet_notify = None
    STYLE_SPECS = {}
    DEFAULT_STYLE = "apple"

try:
    from fa_icons import FA_CATEGORIES, FA_ICONS, fa_char, resolve_icon as _fa_resolve_icon, filter_icons
except ImportError:
    FA_CATEGORIES, FA_ICONS = [], []
    def fa_char(name):
        return None
    def _fa_resolve_icon(spec):
        return (spec or "★"), "tile-icon"
    def filter_icons(query="", category="全部"):
        return []

try:
    from color_icons import COLOR_CATEGORIES, COLOR_ICONS, filter_color_icons
except ImportError:
    COLOR_CATEGORIES, COLOR_ICONS = [], []
    def filter_color_icons(query="", category="全部"):
        return []

try:
    import onetap_textproc as textproc
except ImportError:
    textproc = None


_COLOR_CHARS = frozenset(ch for ch, _label, _cat in COLOR_ICONS)


def is_color_emoji(spec):
    """判断图标值是否为彩色 emoji（彩色图标表内字符或 Emoji 主区字符）。

    仅匹配彩色表字符与 U+1F000 以上主区，避免把旧配置里的单色符号（如 ★）误判为彩色。
    """
    if not isinstance(spec, str) or not spec or spec.startswith("fa:"):
        return False
    if spec in _COLOR_CHARS:
        return True
    return any(ord(ch) >= 0x1F000 or ord(ch) == 0xFE0F for ch in spec)


def resolve_icon(spec):
    """把配置里的 icon 值解析为 (显示字符, CSS class)，兼容 fa: / 彩色 emoji / 任意字符。"""
    if is_color_emoji(spec):
        return spec, "tile-icon-emoji"
    return _fa_resolve_icon(spec)


FAVICON_DIR = os.path.expanduser("~/.cache/onetap/favicons")
TYPE_LABELS = {
    "command": "启动软件 / 运行命令",
    "keys": "模拟按键序列",
    "url": "打开网址",
    "text": "输入文字",
    "textproc": "文本处理（规则流水线）",
}


def normalize_url(text):
    """把用户输入的网址规范化：补 https://、本地路径转 file:// URI。"""
    s = (text or "").strip()
    if not s:
        return ""
    if s.startswith(("http://", "https://", "ftp://", "file://", "about:", "data:")):
        return s
    if s.startswith("/") or s.startswith("~"):
        return "file://" + urllib.parse.quote(os.path.abspath(os.path.expanduser(s)), safe="/")
    if "://" not in s and "." in s and not any(c.isspace() for c in s):
        return "https://" + s
    return s


def fetch_favicon(url, favicon_dir=FAVICON_DIR):
    """下载网站 favicon 并保存为本地 PNG，返回 (ok, 路径或原因)。供后台线程调用。"""
    import hashlib
    import urllib.request

    norm = normalize_url(url)
    p = urllib.parse.urlparse(norm)
    host = p.hostname or ""
    if p.scheme not in ("http", "https") or not host:
        return False, "请输入有效的 http/https 网址"
    os.makedirs(favicon_dir, exist_ok=True)
    name = hashlib.md5((p.scheme + "://" + host + p.path).encode("utf-8")).hexdigest()[:12]
    out = os.path.join(favicon_dir, f"fav-{name}.png")
    candidates = [urllib.parse.urlunparse((p.scheme, p.netloc, "/favicon.ico", "", "", ""))]
    try:
        req = urllib.request.Request(p.scheme + "://" + p.netloc + "/",
                                     headers={"User-Agent": "Mozilla/5.0 OneTap"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read(200000).decode("utf-8", "ignore")
        for m in re.finditer(r'<link[^>]+(?:rel|href)=[^>]*>', html, re.I):
            tag = m.group(0)
            if not re.search(r'rel=["\']?[^"\'>]*icon', tag, re.I):
                continue
            hm = re.search(r'href=["\']([^"\']+)["\']', tag, re.I)
            if hm:
                candidates.insert(0, urllib.parse.urljoin(norm, hm.group(1)))
    except Exception:
        pass
    for u in candidates[:4]:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 OneTap"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = resp.read(200000)
            loader = GdkPixbuf.PixbufLoader()
            loader.write(data)
            loader.close()
            pb = loader.get_pixbuf()
            if pb is None or pb.get_width() < 4 or pb.get_height() < 4:
                continue
            scale = min(64.0 / max(pb.get_width(), pb.get_height()), 1.0)
            if scale < 1.0:
                pb = pb.scale_simple(int(pb.get_width() * scale),
                                     int(pb.get_height() * scale),
                                     GdkPixbuf.InterpType.BILINEAR)
            pb.savev(out, "png", [], [])
            return True, out
        except Exception:
            continue
    return False, "未能获取该网站的图标（可能离线或站点无 favicon）"


def installed_browsers():
    """扫描本机 .desktop 文件，返回 [(可执行文件, 显示名)]，只列真正安装的浏览器。"""
    out, seen = [], set()
    dirs = ("/usr/share/applications", "/usr/local/share/applications",
            os.path.expanduser("~/.local/share/applications"))
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".desktop"):
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8", errors="ignore") as f:
                    fields = {}
                    in_main = False
                    for line in f:
                        line = line.strip()
                        if line.startswith("["):
                            in_main = (line == "[Desktop Entry]")
                            continue
                        if in_main and "=" in line and not line.startswith("#"):
                            k, v = line.split("=", 1)
                            fields.setdefault(k.strip(), v.strip())
                    if "WebBrowser" not in fields.get("Categories", ""):
                        continue
                    if fields.get("NoDisplay") in ("true", "1") or fields.get("Hidden") in ("true", "1"):
                        continue
                    exe = shlex.split(fields.get("Exec", ""))
                    if not exe:
                        continue
                    cmd = exe[0]
                    if cmd.startswith("%"):
                        continue
                    if not (shutil.which(cmd) or (cmd.startswith("/") and os.path.isfile(cmd))):
                        continue
                    name = fields.get("Name") or os.path.basename(cmd)
                    key = (cmd, name)
                    if key not in seen:
                        seen.add(key)
                        out.append((cmd, name))
            except Exception:
                continue
    return out


def get_selected_text():
    """读取当前 X11 选中文字：优先鼠标拖选（PRIMARY），为空再取剪贴板（CLIPBOARD）。
    先用 Xlib 检查 selection owner，避免无选中文字时 xclip 干等超时。"""
    owners = {"primary": True, "clipboard": True}
    try:
        from Xlib import display, X
        d = display.Display()
        atoms = {"primary": d.intern_atom("PRIMARY"),
                 "clipboard": d.intern_atom("CLIPBOARD")}
        owners = {k: d.get_selection_owner(a) != X.NONE for k, a in atoms.items()}
        d.close()
    except Exception:
        pass
    for sel in ("primary", "clipboard"):
        if not owners.get(sel, True):
            continue
        for tool in ("xclip", "xsel"):
            exe = shutil.which(tool)
            if not exe:
                continue
            args = ([exe, "-selection", sel, "-o"] if tool == "xclip"
                    else [exe, "-o", "-p" if sel == "primary" else "-b"])
            try:
                p = subprocess.run(args, capture_output=True, timeout=1.5)
                txt = p.stdout.decode("utf-8", "ignore").strip()
                if txt:
                    return txt
            except Exception:
                continue
    return ""


def read_selection_or_clipboard_raw():
    """读取当前鼠标选中文字（PRIMARY），为空再读剪贴板（CLIPBOARD）。
    与 get_selected_text 不同：不 strip，保留首尾空格与换行，供文本处理逐字处理。"""
    owners = {"primary": True, "clipboard": True}
    try:
        from Xlib import display, X
        d = display.Display()
        atoms = {"primary": d.intern_atom("PRIMARY"),
                 "clipboard": d.intern_atom("CLIPBOARD")}
        owners = {k: d.get_selection_owner(a) != X.NONE for k, a in atoms.items()}
        d.close()
    except Exception:
        pass
    for sel in ("primary", "clipboard"):
        if not owners.get(sel, True):
            continue
        for tool in ("xclip", "xsel"):
            exe = shutil.which(tool)
            if not exe:
                continue
            args = ([exe, "-selection", sel, "-o"] if tool == "xclip"
                    else [exe, "-o", "-p" if sel == "primary" else "-b"])
            try:
                p = subprocess.run(args, capture_output=True, timeout=1.5)
                txt = p.stdout.decode("utf-8", "ignore")
                if p.returncode == 0 and txt.strip():
                    return txt
            except Exception:
                continue
    return ""


def set_clipboard_text(text):
    """把文本写入 X11 剪贴板（不 strip，不依赖 Qt）。失败返回 False。"""
    data = str(text or "").encode("utf-8")
    xclip = shutil.which("xclip")
    if xclip:
        try:
            p = subprocess.Popen(
                [xclip, "-selection", "clipboard", "-i", "-t", "UTF8_STRING"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p.communicate(data)
            return p.returncode == 0
        except Exception:
            pass
    xsel = shutil.which("xsel")
    if xsel:
        try:
            p = subprocess.Popen(
                [xsel, "-b", "-i"], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p.communicate(data)
            return p.returncode == 0
        except Exception:
            pass
    return False


def apply_selection_to_url(url, sel_mode, selected_text):
    """按 sel_mode 把选中文字并入网址；返回 (新网址, 实际用到的文字)。"""
    text = (selected_text or "").strip()
    enc = urllib.parse.quote(text, safe="")
    if sel_mode == "append":
        return (url + enc, text) if text else (url, "")
    if sel_mode == "template":
        if "{selection}" in url or "{q}" in url:
            return url.replace("{selection}", enc).replace("{q}", enc), text
        # 选了占位符模式却没写占位符时，退化为追加到末尾
        return (url + enc, text) if text else (url, "")
    return url, ""


_CHROMIUM_RE = re.compile(
    r"(^|[-_/.])(chrome|chromium|msedge|edge|brave|vivaldi|opera|whale|360|qqbrowser)",
    re.I)


def build_url_command(browser, url, window_mode="normal"):
    """根据浏览器与打开方式生成启动 argv（非 shell）。返回 (argv, 降级提示)。"""
    browser = (browser or "").strip()
    if window_mode != "app":
        return ([browser, url] if browser and browser != "default"
                else ["xdg-open", url]), ""
    is_chromium = lambda cmd: bool(_CHROMIUM_RE.search(os.path.basename(cmd)))
    if browser and browser != "default":
        if is_chromium(browser):
            return [browser, "--app=" + url], ""
        if "firefox" in os.path.basename(browser).lower():
            return [browser, "--new-window", url], "该浏览器不支持无地址栏 APP 窗口，已用独立新窗口打开"
        return [browser, url], "该浏览器不支持 APP 模式，已按普通窗口打开"
    for cmd, _name in installed_browsers():
        if is_chromium(cmd):
            return [cmd, "--app=" + url], ""
    return ["xdg-open", url], "本机未检测到支持 APP 模式的浏览器，已用默认浏览器打开"


def icon_widget(spec, size=20):
    """返回图标控件：img:<路径> 显示真实图片（如网站 favicon），其余显示字形。"""
    spec = (spec or "").strip()
    if spec.startswith("img:"):
        path = spec[4:]
        if os.path.isfile(path):
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_size(path, size * 2, size * 2)
                img = Gtk.Image.new_from_pixbuf(pb)
                img.set_pixel_size(size)
                img.get_style_context().add_class("tile-icon-image")
                return img
            except Exception:
                pass
        lbl = Gtk.Label(label="🔗")
        lbl.get_style_context().add_class("tile-icon-emoji")
        return lbl
    glyph, icon_cls = resolve_icon(spec)
    lbl = Gtk.Label(label=glyph)
    lbl.set_line_wrap(False)
    lbl.get_style_context().add_class(icon_cls)
    return lbl


_LAST_RANDOM_ICON = [None]


def random_default_icon():
    """新增块时从内置图库随机挑一个常用图标，避免无意义的小方点。"""
    pool = [name for name, _label, cat in FA_ICONS if cat == "常用"] or [n for n, _l, _c in FA_ICONS]
    if not pool:
        return "fa:star"
    choices = [x for x in pool if x != _LAST_RANDOM_ICON[0]] or pool
    pick = random.choice(choices)
    _LAST_RANDOM_ICON[0] = pick
    return "fa:" + pick

CONFIG_DIR = os.path.expanduser("~/.config/onetap-panel")
CONFIG_FILE = os.path.join(CONFIG_DIR, "panel.json")
PID_FILE = os.path.join(CONFIG_DIR, "panel.pid")
AUTOSTART_FILE = os.path.expanduser("~/.config/autostart/onetap-panel.desktop")
BIN_DIR = os.path.expanduser("~/.local/bin")
# 当前程序文件的实际路径：自启动 Exec、默认「退出面板」块都指向它，不写死某个用户目录
SELF_PATH = os.path.abspath(__file__)
BLOCK_FILE_EXT = ".onetap.json"  # 功能块导出文件扩展名（块名.onetap.json）
BLOCK_EXPORT_DIR = os.path.expanduser("~/OneTap备份")  # 导出默认目录

# 「选择按键」分类：按键按用途归类，一次只展示一类，
# 避免把所有按键平铺在界面上；同时覆盖 Ctrl/Shift/Alt/Win、F1~F12、Print、
# 字符、数字、方向、数字键盘、媒体键、特殊键。键值为 X11/xdotool keysym。
KEY_LIBRARY = [
    ("常用", [
        ("Tab", "Tab"), ("Enter", "Return"), ("空格", "space"), ("Esc", "Escape"),
        ("退格", "BackSpace"), ("删除", "Delete"), ("插入", "Insert"),
        ("Ctrl+C", "ctrl+c"), ("Ctrl+V", "ctrl+v"), ("Ctrl+A", "ctrl+a"),
        ("Ctrl+S", "ctrl+s"), ("Ctrl+Z", "ctrl+z"), ("Ctrl+X", "ctrl+x"),
        ("Print", "Print"), ("Alt+Tab", "alt+Tab"),
    ]),
    ("功能键", [
        ("Ctrl", "ctrl"), ("Shift", "shift"), ("Alt", "alt"), ("Win", "super"),
        ("Return(回车)", "Return"), ("Esc", "Escape"), ("Backspace(退格)", "BackSpace"),
        ("Insert", "Insert"), ("Delete", "Delete"), ("Home", "Home"), ("End", "End"),
        ("Page Up", "Prior"), ("Page Down", "Next"), ("Tab", "Tab"),
        ("CapsLock", "Caps_Lock"), ("Num Lock", "Num_Lock"),
        ("Scroll Lock", "Scroll_Lock"), ("Pause", "Pause"),
        ("Apps(右键菜单)", "Menu"), ("Print Screen", "Print"), ("SysRq", "Sys_Req"),
    ]),
    ("F键", [(f"F{i}", f"F{i}") for i in range(1, 13)]),
    ("方向", [
        ("↑", "Up"), ("↓", "Down"), ("←", "Left"), ("→", "Right"),
        ("Home", "Home"), ("End", "End"), ("PgUp", "Prior"), ("PgDn", "Next"),
    ]),
    ("数字", [(str(i), str(i)) for i in range(10)]),
    ("字符", [
        (c, c) for c in "abcdefghijklmnopqrstuvwxyz"
    ] + [
        (";", "semicolon"), ("=", "equal"), (",", "comma"), ("-", "minus"),
        (".", "period"), ("/", "slash"), ("'", "apostrophe"), ("[", "bracketleft"),
        ("\\", "backslash"), ("]", "bracketright"), ("`", "grave"),
    ]),
    ("数字键盘", [
        ("KP_0", "KP_0"), ("KP_1", "KP_1"), ("KP_2", "KP_2"), ("KP_3", "KP_3"),
        ("KP_4", "KP_4"), ("KP_5", "KP_5"), ("KP_6", "KP_6"), ("KP_7", "KP_7"),
        ("KP_8", "KP_8"), ("KP_9", "KP_9"), ("KP_Add", "KP_Add"),
        ("KP_Subtract", "KP_Subtract"), ("KP_Multiply", "KP_Multiply"),
        ("KP_Divide", "KP_Divide"), ("KP_Decimal", "KP_Decimal"), ("KP_Enter", "KP_Enter"),
    ]),
    ("媒体按键", [
        ("静音", "XF86AudioMute"), ("音量-", "XF86AudioLowerVolume"),
        ("音量+", "XF86AudioRaiseVolume"), ("下一首", "XF86AudioNext"),
        ("上一首", "XF86AudioPrev"), ("停止", "XF86AudioStop"),
        ("暂停/继续", "XF86AudioPlay"), ("播放", "XF86AudioPlay"),
    ]),
    ("特殊按键", [
        ("浏览器后退", "XF86Back"), ("浏览器前进", "XF86Forward"),
        ("浏览器刷新", "XF86Reload"), ("浏览器主页", "XF86HomePage"),
        ("浏览器搜索", "XF86Search"), ("收藏夹", "XF86Favorites"),
        ("邮件", "XF86Mail"), ("计算器", "XF86Calculator"),
        ("睡眠", "XF86Sleep"), ("亮度-", "XF86MonBrightnessDown"),
        ("亮度+", "XF86MonBrightnessUp"), ("触控板开关", "XF86TouchpadToggle"),
        ("左Win", "Super_L"), ("右Win", "Super_R"), ("左Ctrl", "Control_L"),
        ("右Ctrl", "Control_R"), ("左Shift", "Shift_L"), ("右Shift", "Shift_R"),
    ]),
]
KEY_CATEGORIES = [c for c, _ in KEY_LIBRARY]
KEY_PRESETS = [item for _, items in KEY_LIBRARY for item in items]
_KEY_GROUP_OF = {spec: cat for cat, items in KEY_LIBRARY for _lbl, spec in items}
# 常用组合键快捷项（在「组合键」模式里可一键追加到已勾选的修饰键后）
KEY_MODIFIERS = [("Ctrl", "ctrl"), ("Shift", "shift"), ("Alt", "alt"), ("Win", "super")]


def key_label(spec):
    """由键值反查友好显示名（找不到则原样返回）。"""
    for _cat, items in KEY_LIBRARY:
        for lbl, s in items:
            if s == spec:
                return lbl
    return spec


def split_key_spec(spec):
    """把 'ctrl+shift+Print' 拆成修饰键与主键，用于键帽展示。"""
    parts = [p for p in str(spec or "").split("+") if p]
    return parts


def _parse_delay_ms(d, default_delay):
    d = d.strip().lower()
    try:
        if d.endswith("ms"):
            return int(round(float(d[:-2])))
        if d.endswith("s"):
            return int(round(float(d[:-1]) * 1000))
        return int(float(d))
    except ValueError:
        return default_delay


def parse_key_steps(seq, default_delay=0):
    """把 keys 块的 value 解析成 [{key, delay(ms), kind}]。
    kind: key(单键/组合键) / text(文本串, text:<urlquote>) / wait(纯延时, wait:<ms>)。
    兼容旧格式 'Tab Return@300' 与 '@0.5s'。
    """
    steps = []
    if not seq:
        return steps
    tokens = seq if isinstance(seq, (list, tuple)) else str(seq).replace(",", " ").split()
    for part in tokens:
        if isinstance(part, dict):
            key = str(part.get("key", ""))
            delay = int(part.get("delay", default_delay))
            kind = part.get("kind", "key")
            steps.append({"key": key, "delay": max(0, delay), "kind": kind})
            continue
        part = str(part)
        if part.startswith("text:"):
            body = part[5:]
            if "@" in body:
                enc, d = body.rsplit("@", 1)
                delay = _parse_delay_ms(d, 0)
            else:
                enc, delay = body, 0
            steps.append({"key": urllib.parse.unquote(enc), "delay": max(0, delay), "kind": "text"})
            continue
        if part.startswith("wait:"):
            steps.append({"key": "", "delay": max(0, _parse_delay_ms(part[5:], 0)), "kind": "wait"})
            continue
        key, delay = part, default_delay
        if "@" in part:
            key, d = part.rsplit("@", 1)
            delay = _parse_delay_ms(d, default_delay)
        if key:
            steps.append({"key": key, "delay": max(0, delay), "kind": "key"})
    return steps


def inject_action_params(value, params, values):
    """把参数窗收集的 {参数名} 注入动作内容；text 参数落在 text: 片段内时做 URL 编码。"""
    for p in params:
        key = str(p.get("name") or "").strip()
        if not key:
            continue
        token = "{" + key + "}"
        if token not in value:
            continue
        val = str(values.get(key, ""))
        if p.get("kind") == "text":
            # 逐处替换：若占位符所在 token 以 text: 开头，则整体编码避免空格/中文被拆键
            out = []
            pos = 0
            while True:
                idx = value.find(token, pos)
                if idx < 0:
                    out.append(value[pos:])
                    break
                start = value.rfind(" ", 0, idx) + 1
                if value[start:idx].startswith("text:"):
                    val_use = urllib.parse.quote(val, safe="")
                else:
                    val_use = val
                out.append(value[pos:idx])
                out.append(val_use)
                pos = idx + len(token)
            value = "".join(out)
        else:
            value = value.replace(token, val)
    return value


def format_key_steps(steps, default_delay=70):
    """把 [{key, delay(ms), kind}] 序列化为 value 字符串，向后兼容 'Tab Return@300'。"""
    out = []
    for s in steps:
        kind = s.get("kind", "key")
        d = int(s.get("delay", default_delay))
        if kind == "wait":
            out.append(f"wait:{max(0, d)}")
        elif kind == "text":
            t = s.get("key", "")
            if not t:
                continue
            enc = urllib.parse.quote(t, safe="")
            out.append(f"text:{enc}" if d == 0 else f"text:{enc}@{d}")
        else:
            k = s.get("key", "")
            if not k:
                continue
            out.append(k if d == default_delay else f"{k}@{d}")
    return " ".join(out)


DEFAULT_CONFIG = {
    "columns": 4,
    "tile_width": 64,
    "tile_height": 64,
    "panel_width": 290,
    "always_on_top": True,
    "opacity": 0.96,
    "key_delay": 70,
    "panel_hotkey": "Ctrl+Alt+Space",
    "middle_click": True,
    "follow_mouse": True,
    "pinned": False,
    "notify_style": "apple",
    # 面板本身只是「容器」：默认不含任何功能块。
    # 用户可通过「＋ 新建功能块」自己设计，或导入 / 拖入从功能块市场下载的 .onetap.json。
    "groups": [],
}


def migrate_action(act):
    """把旧版右键动作（delay_prompt）升级为通用 params 格式；已是新格式则补齐键后原样返回。"""
    if not isinstance(act, dict):
        return act
    out = dict(act)
    params = out.get("params")
    if isinstance(params, list):
        return out
    if out.pop("delay_prompt", False):
        val = str(out.get("value", "") or "")
        placeholder = "{延时}s"
        if "{delay}" in val:
            val = val.replace("{delay}", placeholder)
        else:
            val = (f"wait:{placeholder} " + val).strip()
        out["value"] = val
        out["params"] = [{
            "name": "延时", "kind": "number", "default": "2",
            "options": "", "hint": "先摆好鼠标位置，再执行（秒）",
        }]
    else:
        out["params"] = []
    return out


def sanitize_block_filename(name):
    """把块名规范成可作文件名的字符串（保留中文，去掉路径/非法字符）。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t ]+', "_", str(name or "").strip())
    s = s.strip("._") or "功能块"
    return s[:60]


def normalize_block_export_path(path):
    """导出路径统一以 .onetap.json 结尾；用户只写 .json 或没写扩展名时自动补齐。"""
    p = str(path or "").strip()
    if not p:
        return p
    if p.endswith(BLOCK_FILE_EXT):
        return p
    if p.lower().endswith(".json"):
        return p[:-5] + BLOCK_FILE_EXT
    return p + BLOCK_FILE_EXT


_EMBED_CMD_RE = re.compile(
    r'(?:\$HOME|~|' + re.escape(BIN_DIR) + r')/\.local/bin/([A-Za-z0-9_.+-]+)'
    r'|' + re.escape(BIN_DIR) + r'/([A-Za-z0-9_.+-]+)')


def _script_refs_in_block(block):
    """收集块及其右键动作命令中引用到的 ~/.local/bin 下的脚本文件名。"""
    refs = set()
    def scan(v):
        if isinstance(v, str):
            for m in _EMBED_CMD_RE.finditer(v):
                name = m.group(1) or m.group(2)
                if name and "/" not in name and name not in (".", ".."):
                    refs.add(name)
        elif isinstance(v, dict):
            for x in v.values():
                scan(x)
        elif isinstance(v, list):
            for x in v:
                scan(x)
    for k, v in (block or {}).items():
        if k not in ("files", "rules"):
            scan(v)
    return refs


def serialize_block(tile, embed_scripts=False):
    """生成导出用 JSON 结构：只带块本身字段，剔除 slot/magnet 等面板运行时信息。

    embed_scripts=True 时，把命令引用的 ~/.local/bin 脚本源码内嵌到 files 字段，
    使导出的 .onetap.json 成为自包含安装包，别人下载导入后无需手动装脚本。
    """
    block = {}
    for k, v in (tile or {}).items():
        if k in ("slot", "magnet"):
            continue
        block[k] = v
    try:
        block = json.loads(json.dumps(block, ensure_ascii=False))
    except (TypeError, ValueError):
        pass
    doc = {"format": "onetap-block", "version": 1, "app": "OneTap", "block": block}
    if embed_scripts:
        files = {}
        for name in sorted(_script_refs_in_block(block)):
            path = os.path.join(BIN_DIR, name)
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        files[name] = f.read()
                except (OSError, UnicodeDecodeError):
                    pass
        if files:
            doc["files"] = files
            doc["version"] = 2
    return doc


def extract_embedded_files(data):
    """从功能块文件顶层 files 字段提取随附脚本 {文件名: 源码}，做路径与体积安全校验。"""
    files = (data or {}).get("files")
    if not isinstance(files, dict):
        return {}
    out = {}
    for name, content in files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            continue
        if "/" in name or "\\" in name or name in (".", "..") or not name.strip():
            continue
        if len(content.encode("utf-8")) > 2 * 1024 * 1024:
            continue
        out[name] = content
    return out


def install_embedded_files(files):
    """把随附脚本落地到 ~/.local/bin 并加可执行权限；返回安装的文件名列表。"""
    installed = []
    if not files:
        return installed
    os.makedirs(BIN_DIR, exist_ok=True)
    for name, content in files.items():
        path = os.path.join(BIN_DIR, name)
        tmp = path + ".onetap.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(tmp, 0o755 if content.startswith("#!") else 0o644)
        os.replace(tmp, path)
        installed.append(name)
    return installed


def read_block_package(path):
    """读取功能块文件，返回 (规范化后的块 dict, 随附脚本 dict)。"""
    with open(path, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            raise ValueError("不是有效的 JSON 文件")
    return normalize_imported_block(data), extract_embedded_files(data)


def normalize_imported_block(data):
    """校验并规范导入的块数据：返回可直接加入面板的块 dict，无效时抛 ValueError。"""
    if isinstance(data, dict) and isinstance(data.get("block"), dict) and (
            data.get("format") == "onetap-block" or "name" in data["block"]):
        raw = data["block"]
    elif isinstance(data, dict) and ("name" in data or "type" in data):
        raw = data
    else:
        raise ValueError("不是有效的 OneTap 功能块文件")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("功能块缺少名称")
    kind = str(raw.get("type") or "command").strip()
    value = raw.get("value")
    value = "" if value is None else str(value)
    if kind == "text":
        # 旧版「输入文字」类型迁移为按键序列的 text: 文本步骤
        kind = "keys"
        if not value.startswith("text:"):
            value = "text:" + urllib.parse.quote(value, safe="")
    if kind == "textproc":
        value = ""
    if kind not in ("command", "keys", "url", "textproc"):
        raise ValueError(f"不支持的功能块类型：{kind}")
    out = {
        "name": name,
        "icon": str(raw.get("icon") or "").strip() or random_default_icon(),
        "type": kind,
        "value": value,
        "hint": str(raw.get("hint") or ""),
        "shortcut": str(raw.get("shortcut") or "").strip(),
        "notify": bool(raw.get("notify", False)),
    }
    acts = raw.get("actions")
    if isinstance(acts, list):
        acts = [migrate_action(a) for a in acts if isinstance(a, dict)]
        if acts:
            out["actions"] = acts
    if kind == "url":
        out["browser"] = str(raw.get("browser") or "default")
        wm = raw.get("window_mode")
        out["window_mode"] = wm if wm in ("normal", "app") else "normal"
        sm = raw.get("sel_mode")
        out["sel_mode"] = sm if sm in ("none", "append", "replace") else "none"
    if kind == "textproc":
        if textproc is None:
            raise ValueError("当前面板缺少文本处理模块，请重新运行 install.sh 更新")
        try:
            rules = textproc.normalize_rules(raw.get("rules"), strict=True)
        except ValueError as e:
            raise ValueError(f"文本处理块的处理步骤有误：{e}")
        if not rules:
            raise ValueError("文本处理块至少需要一个处理步骤")
        out["rules"] = rules
        out["output"] = raw.get("output") if raw.get("output") in ("paste", "append", "copy") else "paste"
        out["keep"] = bool(raw.get("keep", True))
    return out


def load_block_file(path):
    """读取 .onetap.json 功能块文件，返回规范化后的块 dict；失败抛 ValueError。"""
    return read_block_package(path)[0]


def _ensure_tile_slots(cfg):
    """确保每个块都有唯一、非负的自由网格格位 slot（线性序号：col = slot % columns）。

    旧配置没有 slot 时按原顺序补齐（视觉与紧凑排布完全一致）；若出现重复 slot，
    保留先出现的块，其余补到最小的空位。返回是否有改动。
    """
    tiles = [t for g in (cfg.get("groups") or []) for t in (g.get("tiles") or [])
             if isinstance(t, dict)]
    seen = set()
    missing = []
    for t in tiles:
        s = t.get("slot")
        if isinstance(s, int) and not isinstance(s, bool) and s >= 0 and s not in seen:
            seen.add(s)
        else:
            missing.append(t)
    changed = False
    nxt = 0
    for t in missing:
        while nxt in seen:
            nxt += 1
        t["slot"] = nxt
        seen.add(nxt)
        changed = True
    return changed


def load_config():
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict) and isinstance(cfg.get("groups"), list):
                # 旧版配置迁移：补齐新键，并把旧默认的大块尺寸升级为紧凑正方形
                changed = False
                for key, val in (
                    ("columns", 4), ("panel_width", 290), ("panel_hotkey", "Ctrl+Alt+Space"),
                    ("middle_click", True), ("follow_mouse", True),
                    ("opacity", 0.96), ("key_delay", 70),
                    ("always_on_top", True), ("pinned", False),
                    ("notify_style", "apple"),
                ):
                    if key not in cfg:
                        cfg[key] = val
                        changed = True
                if cfg.get("tile_width") == 122:
                    cfg["tile_width"] = 64
                    changed = True
                if cfg.get("tile_height") == 92:
                    cfg["tile_height"] = 64
                    changed = True
                for group in cfg.get("groups", []):
                    for tile in group.get("tiles", []):
                        if isinstance(tile, dict) and tile.get("type") == "text":
                            # 旧「输入文字」块迁移为按键序列的文本串步骤，避免丢失
                            txt = str(tile.get("value", ""))
                            tile["type"] = "keys"
                            tile["value"] = "text:" + urllib.parse.quote(txt, safe="")
                            changed = True
                        if isinstance(tile, dict) and isinstance(tile.get("actions"), list):
                            migrated = [migrate_action(a) for a in tile["actions"]]
                            if migrated != tile["actions"]:
                                tile["actions"] = migrated
                                changed = True
                if _ensure_tile_slots(cfg):
                    changed = True
                if changed:
                    save_config(cfg)
                return cfg
        except Exception as e:
            print("配置读取失败，使用默认配置：", e, file=sys.stderr)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    _ensure_tile_slots(cfg)
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def selection_owner_window():
    """从 X11 PRIMARY 选区反查所属应用窗口。"""
    try:
        from Xlib import Xatom, display
        d = display.Display()
        owner = d.get_selection_owner(Xatom.PRIMARY)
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


def watch_active_window(panel_wid, out_queue, stop_event):
    """后台监听 _NET_ACTIVE_WINDOW，记录点击面板前用户正在使用的窗口。"""
    try:
        from Xlib import X, display
        d = display.Display()
        root = d.screen().root
        atom = d.intern_atom("_NET_ACTIVE_WINDOW")
        root.change_attributes(event_mask=X.PropertyChangeMask)
        while not stop_event.is_set():
            if d.pending_events():
                e = d.next_event()
                if e.type == X.PropertyNotify and e.atom == atom:
                    prop = root.get_full_property(atom, X.AnyPropertyType)
                    if prop and prop.value:
                        wid = prop.value[0]
                        if wid and wid != panel_wid.get():
                            out_queue.put(str(wid))
            else:
                stop_event.wait(0.05)
    except Exception:
        pass


def pointer_root_pos():
    """查询当前鼠标在 X11 root 坐标系中的物理位置，返回 (x, y) 或 None。"""
    try:
        out = subprocess.check_output(
            ["xdotool", "getmouselocation", "--shell"],
            text=True, stderr=subprocess.DEVNULL, timeout=1)
        vals = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals[k] = v
        return int(vals["X"]), int(vals["Y"])
    except Exception:
        return None


def middle_click_watcher(out_queue, stop_event):
    """后台用 X11 RECORD 监听全局鼠标按键：
    - 中键（ButtonPress 2）-> ('show', x, y)
    - 左/右键（ButtonPress 1/3）-> ('outside_click', x, y)
    只被动监听，不拦截原事件。
    """
    try:
        from Xlib import X, display
        from Xlib.ext import record
        from Xlib.protocol import rq
    except ImportError:
        return
    try:
        rec_dpy = display.Display()
        if not rec_dpy.has_extension("RECORD"):
            return

        def callback(reply):
            if reply.category != record.FromServer or reply.client_swapped:
                return
            if not len(reply.data) or reply.data[0] < 2:
                return
            data = reply.data
            while len(data):
                event, data = rq.EventField(None).parse_binary_value(
                    data, rec_dpy.display, None, None
                )
                if event.type == X.ButtonPress and event.detail in (1, 2, 3):
                    kind = "show" if event.detail == 2 else "outside_click"
                    out_queue.put((kind, event.root_x, event.root_y))

        ctx = rec_dpy.record_create_context(
            0, [record.AllClients],
            [{
                "core_requests": (0, 0),
                "core_replies": (0, 0),
                "ext_requests": (0, 0, 0, 0),
                "ext_replies": (0, 0, 0, 0),
                "delivered_events": (0, 0),
                "device_events": (X.ButtonPress, X.ButtonRelease),
                "errors": (0, 0),
                "client_started": False,
                "client_died": False,
            }],
        )
        rec_dpy.record_enable_context(ctx, callback)
        while not stop_event.is_set():
            stop_event.wait(0.1)
        rec_dpy.record_disable_context(ctx)
        rec_dpy.record_free_context(ctx)
    except Exception:
        pass


def command_from_pid(pid):
    """由进程 PID 反查完整启动命令行（shlex 转义后可直接贴进 shell 运行）。"""
    if not pid:
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
        parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
        # D-Bus 激活的 GApplication 应用（如 gnome-disks）进程命令行会带
        # --gapplication-service，这是「仅作后台服务、不弹窗口」的启动模式；
        # 原样照抄再运行不会打开应用窗口，故剔除这类服务模式参数。
        parts = [p for p in parts
                 if p != "--gapplication-service"
                 and not p.startswith("--gapplication-app-id=")]
        if parts:
            return " ".join(shlex.quote(p) for p in parts)
    except Exception:
        pass
    return None


def pick_window_command(out_queue, stop_event, exclude_wids=()):
    """用 xdotool selectwindow 让用户点选桌面已打开的窗口，反查其完整启动命令。
    结果放入 out_queue：('ok', 命令字符串) / ('cancel',) / ('none', 原因)。
    在线程中调用；点击目标窗口即返回，点面板自身或超时视为取消。
    """
    if not shutil.which("xdotool"):
        out_queue.put(("none", "缺少 xdotool，无法拾取窗口"))
        return
    exclude = {str(int(w)) for w in exclude_wids if w}
    try:
        # selectwindow 会 grab 指针并高亮，点目标窗口后返回其窗口 ID；超时自动结束
        proc = subprocess.Popen(
            ["xdotool", "selectwindow"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            out, _ = proc.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            out_queue.put(("cancel",))
            return
        if stop_event.is_set():
            return
        wid = out.strip().splitlines()[-1] if out.strip() else ""
        if not wid.isdigit() or wid in exclude:
            out_queue.put(("cancel",))
            return
        # getwindowpid 会沿窗口树向上找 _NET_WM_PID，再从 /proc/<pid>/cmdline 取完整命令
        try:
            pid = subprocess.check_output(
                ["xdotool", "getwindowpid", wid], text=True,
                stderr=subprocess.DEVNULL, timeout=3).strip()
        except Exception:
            pid = ""
        cmd = command_from_pid(pid) if pid.isdigit() else None
        if cmd:
            out_queue.put(("ok", cmd))
        else:
            out_queue.put(("none", "未能识别该窗口的启动命令，请点应用主窗口或手动填写"))
    except Exception as e:
        out_queue.put(("none", f"拾取失败：{e}"))


class TileButton(Gtk.Button):
    def __init__(self, tile, cfg, panel):
        super().__init__()
        self.tile = tile
        self.cfg = cfg
        self.panel = panel
        self.get_style_context().add_class("tile")
        tw = int(cfg.get("tile_width", 64))
        th = int(cfg.get("tile_height", 64))
        self.set_size_request(tw, th)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        icon = icon_widget(tile.get("icon"), 20)
        name = Gtk.Label(label=tile.get("name", "未命名"))
        name.get_style_context().add_class("tile-name")
        name.set_line_wrap(True)
        name.set_line_wrap_mode(Pango.WrapMode.CHAR)
        name.set_lines(2)
        name.set_max_width_chars(6)
        name.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        name.set_justify(Gtk.Justification.CENTER)
        box.pack_start(icon, False, False, 0)
        box.pack_start(name, False, False, 0)
        if tile.get("shortcut"):
            sc = Gtk.Label(label=tile["shortcut"])
            sc.get_style_context().add_class("tile-shortcut")
            sc.set_ellipsize(3)
            box.pack_start(sc, False, False, 0)
        self.add(box)
        # 悬浮提示只展示名称/类型/说明/快捷键，不展示内容（keys 等内容可能很长，影响美观且无必要）
        tip = f"{tile.get('name','')}\n类型：{TYPE_LABELS.get(tile.get('type',''), tile.get('type',''))}"
        if tile.get("hint"):
            tip += f"\n说明：{tile['hint']}"
        if tile.get("shortcut"):
            tip += f"\n快捷键：{tile['shortcut']}"
        self.set_tooltip_text(tip)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.connect("clicked", self.on_clicked)
        self.connect("button-press-event", self.on_button_press)
        self.connect("motion-notify-event", self.on_motion)
        self.connect("button-release-event", self.on_release)

    def on_motion(self, _btn, event):
        return self.panel._on_drag_motion(self, event)

    def on_release(self, _btn, event):
        return self.panel._on_drag_release(self, event)

    def _toggle_notify(self, item):
        self.tile["notify"] = item.get_active()
        save_config(self.panel.cfg)

    def on_clicked(self, _btn):
        # 拖动排序时会发出 clicked，须忽略以免误执行该块
        if self.panel._tile_drag is not None or self.panel._tile_drag_just_finished:
            return
        # 点击任意块执行后即收起面板，避免面板留在桌面打扰；固定状态下保持显示
        if self.panel.hide_after_run and not self.panel.pinned:
            self.panel.hide()
        self.panel.run_tile(self.tile)

    def on_button_press(self, _btn, event):
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self.panel._tile_drag_begin(self, event)
            return False
        if event.button == 3:
            menu = Gtk.Menu()
            self.panel._append_action_items(menu, self.tile)
            edit = Gtk.MenuItem(label="编辑")
            edit.connect("activate", lambda _m: self.panel.edit_tile(self.tile))
            export_item = Gtk.MenuItem(label="导出")
            export_item.connect("activate", lambda _m: self.panel.export_tile_file(self.tile))
            notify_item = Gtk.CheckMenuItem(label="执行后提示")
            notify_item.set_active(bool(self.tile.get("notify", False)))
            notify_item.connect("activate", self._toggle_notify)
            mag_item = Gtk.MenuItem(label="悬浮")
            mag_item.connect("activate", lambda _m: self.panel.make_magnet(
                self.tile, *self.panel._tile_root_center(self)))
            delete = Gtk.MenuItem(label="删除")
            delete.connect("activate", lambda _m: self.panel.delete_tile(self.tile))
            # 顺序：编辑 / 悬浮 / 导出 / 删除 / 执行后提示（最下面）
            menu.append(edit)
            menu.append(mag_item)
            menu.append(export_item)
            menu.append(delete)
            menu.append(notify_item)
            menu.show_all()
            menu.popup_at_pointer(event)
            return True
        return False


class AddTileSlot(Gtk.Button):
    """空白格里的隐藏添加入口：平时透明，鼠标悬浮时浮现大加号；点击在该格添加，拖动块也可落在此格。"""

    def __init__(self, cfg, panel, slot=None):
        super().__init__()
        self.tile = None  # 非功能块，供拖动排序遍历时跳过
        self.slot = slot  # 该空白格在网格里的线性格位
        self.cfg = cfg
        self.panel = panel
        self.get_style_context().add_class("add-tile-slot")
        tw = int(cfg.get("tile_width", 64))
        th = int(cfg.get("tile_height", 64))
        self.set_size_request(tw, th)
        self.set_relief(Gtk.ReliefStyle.NONE)
        self.set_tooltip_text("点击：在此新建或导入功能块（也可把导出的 .onetap.json 拖到这里）"
                              if slot is not None else "点击：新建或导入功能块")

        circle = Gtk.Box()
        circle.set_halign(Gtk.Align.CENTER)
        circle.set_valign(Gtk.Align.CENTER)
        circle.set_size_request(min(42, tw - 8), min(42, th - 8))
        circle.get_style_context().add_class("add-tile-circle")
        plus = Gtk.Label(label="+")
        plus.get_style_context().add_class("add-tile-plus")
        plus.set_halign(Gtk.Align.CENTER)
        plus.set_valign(Gtk.Align.CENTER)
        circle.pack_start(plus, True, True, 0)  # 撑满圆圈并居中，避免加号靠左
        self.add(circle)
        self.connect("clicked", self.on_clicked)

    def on_clicked(self, _btn):
        # 点空白格加号弹出菜单：在此新建功能块，或把导出的块文件导入到本格
        self.panel.open_slot_menu(self)


MAGNET_SIZE = 46  # 悬浮磁块卡片默认边长，比标准 64px 块更小巧
MAGNET_MIN_SIZE = 34  # 缩放下限（卡片边长）
MAGNET_MAX_SIZE = 260  # 缩放上限（卡片边长）
MAGNET_BORDER = 4  # 卡片外的阴影留白（四边各 4px）
MAGNET_EDGE = 9  # 距窗口边缘多少逻辑像素内视为可拖动缩放的边框/边角

_RESIZE_CURSOR_NAMES = {
    "n": "n-resize", "s": "s-resize", "e": "e-resize", "w": "w-resize",
    "nw": "nw-resize", "ne": "ne-resize", "sw": "sw-resize", "se": "se-resize",
}
_RESIZE_CURSOR_TYPES = {
    "n": "TOP_SIDE", "s": "BOTTOM_SIDE", "e": "RIGHT_SIDE", "w": "LEFT_SIDE",
    "nw": "TOP_LEFT_CORNER", "ne": "TOP_RIGHT_CORNER",
    "sw": "BOTTOM_LEFT_CORNER", "se": "BOTTOM_RIGHT_CORNER",
}


def disable_wm_shadow_for(win):
    """告知 WM 此无边框窗口无需阴影/装饰框，避免拖动后在原位置残留隐形轮廓。"""
    if not win:
        return
    try:
        subprocess.run(
            ["xprop", "-id", str(win.get_xid()),
             "-f", "_GTK_FRAME_EXTENTS", "32c",
             "-set", "_GTK_FRAME_EXTENTS", "0,0,0,0"],
            timeout=2, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class MagnetTile(Gtk.Window):
    """桌面悬浮功能块：独立贴在桌面上的小卡片，可拖动移位、拖边框/边角缩放、左键执行、右键管理。"""

    def __init__(self, tile, cfg, panel, at_x=None, at_y=None):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.tile = tile
        self.cfg = cfg
        self.panel = panel
        self._drag = None
        self._drag_moved = False
        self._resize = None  # 缩放状态：{dir, start_x/y_root, start_x/y/w/h}
        self._hover_dir = None
        self._resize_cursors = {}
        self._seat = None
        self._card = None
        self._icon_lbl = None
        self._name_lbl = None

        self.set_decorated(False)
        self.set_accept_focus(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_keep_above(True)
        self.set_type_hint(Gdk.WindowTypeHint.TOOLTIP)
        self.set_app_paintable(True)
        self.set_position(Gtk.WindowPosition.NONE)
        self.get_style_context().add_class("magnet-win")
        visual = Gdk.Screen.get_default().get_rgba_visual()
        if visual:
            self.set_visual(visual)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.connect("button-press-event", self.on_button_press)
        self.connect("motion-notify-event", self.on_motion)
        self.connect("button-release-event", self.on_release)

        self.build_content()
        self.show_all()
        self.present()
        self.set_keep_above(True)
        self._place(at_x, at_y)

    def _saved_size(self):
        """读取持久化的卡片尺寸（宽, 高），缺省用默认正方形。"""
        pos = self.tile.get("magnet")
        if isinstance(pos, dict):
            w, h = pos.get("w"), pos.get("h")
            if isinstance(w, int) and isinstance(h, int):
                return (min(max(w, MAGNET_MIN_SIZE), MAGNET_MAX_SIZE),
                        min(max(h, MAGNET_MIN_SIZE), MAGNET_MAX_SIZE))
        return (MAGNET_SIZE, MAGNET_SIZE)

    def _apply_content_scale(self, cw, ch):
        """按卡片当前尺寸等比调整图标与名称字号，让放大/缩小真正体现在显示上。"""
        if not self._icon_lbl or not self._name_lbl:
            return
        ratio = min(cw, ch) / float(MAGNET_SIZE)
        icon_px = max(10, min(40, int(round(18 * ratio))))
        name_px = max(7, min(16, int(round(9 * ratio))))
        name = self.tile.get("name", "未命名")
        if isinstance(self._icon_lbl, Gtk.Image):
            self._icon_lbl.set_pixel_size(icon_px)
        else:
            glyph, _cls = resolve_icon(self.tile.get("icon"))
            # Pango markup 的 size 单位是 1/1024 pt，px * 0.75 * 1024
            self._icon_lbl.set_markup(
                f'<span size="{int(icon_px * 768)}">{GLib.markup_escape_text(glyph)}</span>')
        self._name_lbl.set_markup(
            f'<span size="{int(name_px * 768)}">{GLib.markup_escape_text(name)}</span>')
        # 用 Pango 实测「0」的字宽，把标签自然宽度限制在卡片内宽，让长名称按字符换行而不是溢出/截断
        try:
            avail = max(16, cw - 8)
            layout = self._name_lbl.create_pango_layout("0")
            layout.set_markup(f'<span size="{int(name_px * 768)}">0</span>')
            zero_w = max(1, layout.get_pixel_size()[0])
            self._name_lbl.set_max_width_chars(max(1, int((avail + zero_w - 1) // zero_w)))
        except Exception:
            pass

    def build_content(self):
        for child in self.get_children():
            self.remove(child)
        cw, ch = self._saved_size()
        wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        wrap.get_style_context().add_class("magnet-win")
        wrap.set_border_width(MAGNET_BORDER)  # 给阴影留出空间
        card = Gtk.EventBox()
        card.get_style_context().add_class("magnet-card")
        card.set_size_request(cw, ch)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        # 卡片宽度约束文字区宽度，让较长名称自动换行而不是被 4 个字截断
        box.set_size_request(max(20, cw - 8), -1)
        icon = icon_widget(self.tile.get("icon"), 18)
        name = Gtk.Label(label=self.tile.get("name", "未命名"))
        name.get_style_context().add_class("tile-name")
        name.set_line_wrap(True)
        name.set_line_wrap_mode(Pango.WrapMode.CHAR)
        name.set_lines(2)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.set_justify(Gtk.Justification.CENTER)
        name.set_xalign(0.5)
        name.set_halign(Gtk.Align.FILL)
        box.pack_start(icon, False, False, 0)
        box.pack_start(name, False, False, 0)
        card.add(box)
        wrap.pack_start(card, False, False, 0)
        self.add(wrap)
        self._card, self._icon_lbl, self._name_lbl = card, icon, name
        self._apply_content_scale(cw, ch)

        tip = f"{self.tile.get('name','')}\n类型：{TYPE_LABELS.get(self.tile.get('type',''), self.tile.get('type',''))}"
        if self.tile.get("hint"):
            tip += f"\n说明：{self.tile['hint']}"
        if self.tile.get("shortcut"):
            tip += f"\n快捷键：{self.tile['shortcut']}"
        tip += "\n左键执行 · 拖动移位 · 拖边框/边角调整大小 · 右键菜单"
        card.set_tooltip_text(tip)
        wrap.show_all()

    def refresh(self):
        self.build_content()
        self.queue_resize()
        self._place()

    def _place(self, at_x=None, at_y=None):
        """按 GDK 逻辑坐标放置磁块并夹紧在屏幕内；at_x/at_y 为原面板块中心的逻辑坐标。"""
        cw, ch = self._saved_size()
        w, h = cw + 2 * MAGNET_BORDER, ch + 2 * MAGNET_BORDER
        self.resize(w, h)
        screen = Gdk.Screen.get_default()
        sw, sh = screen.get_width(), screen.get_height()
        pos = self.tile.get("magnet")
        if at_x is not None and at_y is not None:
            x, y = int(at_x - w / 2), int(at_y - h / 2)
        elif isinstance(pos, dict) and isinstance(pos.get("x"), int) and isinstance(pos.get("y"), int):
            x, y = int(pos["x"]), int(pos["y"])
        else:
            x, y = sw - w - 16, 80
        x = min(max(2, x), max(2, sw - w - 2))
        y = min(max(2, y), max(2, sh - h - 2))
        self.move(x, y)
        disable_wm_shadow_for(self.get_window())
        self.tile["magnet"] = {"x": x, "y": y, "w": cw, "h": ch}

    # ---------------- 边框/边角缩放 ----------------

    def _edge_at(self, x, y):
        """按窗口内逻辑坐标判断落在哪条边/哪个角；不在边缘区返回 None。"""
        w, h = self.get_size()
        if w <= 2 * MAGNET_EDGE or h <= 2 * MAGNET_EDGE:
            return None
        left, right = x < MAGNET_EDGE, x > w - MAGNET_EDGE
        top, bottom = y < MAGNET_EDGE, y > h - MAGNET_EDGE
        if top and left:
            return "nw"
        if top and right:
            return "ne"
        if bottom and left:
            return "sw"
        if bottom and right:
            return "se"
        if top:
            return "n"
        if bottom:
            return "s"
        if left:
            return "w"
        if right:
            return "e"
        return None

    def _cursor_for(self, direction):
        if not direction:
            return None
        if direction not in self._resize_cursors:
            cursor = None
            try:
                cursor = Gdk.Cursor.new_from_name(
                    Gdk.Display.get_default(), _RESIZE_CURSOR_NAMES[direction])
            except Exception:
                pass
            if cursor is None:
                try:
                    ctype = getattr(Gdk.CursorType, _RESIZE_CURSOR_TYPES[direction])
                    cursor = Gdk.Cursor(ctype)
                except Exception:
                    cursor = None
            self._resize_cursors[direction] = cursor
        return self._resize_cursors[direction]

    def _set_cursor(self, direction):
        win = self.get_window()
        if win:
            win.set_cursor(self._cursor_for(direction))

    def _set_resizing_style(self, active):
        if self._card:
            ctx = self._card.get_style_context()
            if active:
                ctx.add_class("magnet-resizing")
            else:
                ctx.remove_class("magnet-resizing")

    def _resize_begin(self, event, direction):
        pos = self.get_position()
        w, h = self.get_size()
        self._resize = {
            "dir": direction,
            "sx": event.x_root, "sy": event.y_root,
            "x": pos[0], "y": pos[1], "w": w, "h": h,
        }
        self._set_cursor(direction)
        self._set_resizing_style(True)
        self._grab_pointer(event)

    def _resize_update(self, event):
        st = self._resize
        if not st:
            return True
        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            self._resize_end()
            return False
        d = st["dir"]
        dx, dy = event.x_root - st["sx"], event.y_root - st["sy"]
        min_w, min_h = MAGNET_MIN_SIZE + 2 * MAGNET_BORDER, MAGNET_MIN_SIZE + 2 * MAGNET_BORDER
        max_w, max_h = MAGNET_MAX_SIZE + 2 * MAGNET_BORDER, MAGNET_MAX_SIZE + 2 * MAGNET_BORDER
        x, y, w, h = st["x"], st["y"], st["w"], st["h"]
        if "e" in d:
            w = min(max(st["w"] + dx, min_w), max_w)
        if "w" in d:
            nw = min(max(st["w"] - dx, min_w), max_w)
            x = st["x"] + (st["w"] - nw)
            w = nw
        if "s" in d:
            h = min(max(st["h"] + dy, min_h), max_h)
        if "n" in d:
            nh = min(max(st["h"] - dy, min_h), max_h)
            y = st["y"] + (st["h"] - nh)
            h = nh
        screen = Gdk.Screen.get_default()
        sw, sh = screen.get_width(), screen.get_height()
        if "w" not in d:
            w = min(w, max(min_w, sw - 2 - x))
        if "n" not in d:
            h = min(h, max(min_h, sh - 2 - y))
        x = min(max(2, x), max(2, sw - w - 2))
        y = min(max(2, y), max(2, sh - h - 2))
        cw, ch = max(MAGNET_MIN_SIZE, int(w - 2 * MAGNET_BORDER)), max(MAGNET_MIN_SIZE, int(h - 2 * MAGNET_BORDER))
        if self._card:
            self._card.set_size_request(cw, ch)
        self._apply_content_scale(cw, ch)
        self.resize(cw + 2 * MAGNET_BORDER, ch + 2 * MAGNET_BORDER)
        self.move(int(x), int(y))
        disable_wm_shadow_for(self.get_window())
        st["last"] = (int(x), int(y), cw, ch)
        return True

    def _resize_end(self):
        st = self._resize
        self._resize = None
        self._ungrab_pointer()
        self._set_resizing_style(False)
        if st:
            last = st.get("last")
            if last:
                x, y, cw, ch = last
            else:
                pos = self.get_position()
                w, h = self.get_size()
                x, y = int(pos[0]), int(pos[1])
                cw = max(MAGNET_MIN_SIZE, int(w - 2 * MAGNET_BORDER))
                ch = max(MAGNET_MIN_SIZE, int(h - 2 * MAGNET_BORDER))
            self.tile["magnet"] = {"x": x, "y": y, "w": cw, "h": ch}
            save_config(self.panel.cfg)
            self._hover_dir = None
            self._set_cursor(None)

    def _grab_pointer(self, event):
        """抓取指针，保证拖出磁块范围后仍持续收到 motion 与 release。"""
        try:
            seat = Gdk.Display.get_default().get_default_seat()
            seat.grab(self.get_window(), Gdk.SeatCapabilities.POINTER,
                      False, None, event, None, None)
            self._seat = seat
        except Exception:
            self._seat = None

    def _ungrab_pointer(self):
        seat = getattr(self, "_seat", None)
        self._seat = None
        if seat:
            try:
                seat.ungrab()
            except Exception:
                pass

    def on_button_press(self, _w, event):
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            direction = self._edge_at(event.x, event.y)
            if direction:
                self._resize_begin(event, direction)
            else:
                pos = self.get_position()
                self._drag = (event.x_root, event.y_root, pos[0], pos[1])
                self._drag_moved = False
                self._grab_pointer(event)
            return True
        if event.button == 3:
            menu = Gtk.Menu()
            self.panel._append_action_items(menu, self.tile)
            edit = Gtk.MenuItem(label="编辑")
            edit.connect("activate", lambda _m: self.panel.edit_tile(self.tile))
            export_item = Gtk.MenuItem(label="导出")
            export_item.connect("activate", lambda _m: self.panel.export_tile_file(self.tile))
            recall = Gtk.MenuItem(label="关闭")
            recall.connect("activate", lambda _m: self.panel.remove_magnet(self.tile))
            show = Gtk.MenuItem(label="显示面板")
            show.connect("activate", lambda _m: self.panel.show_panel())
            for item in (edit, export_item, recall, show):
                menu.append(item)
            menu.show_all()
            menu.popup_at_pointer(event)
            return True
        return False

    def on_motion(self, _w, event):
        if self._resize:
            return self._resize_update(event)
        if self._drag:
            if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
                self.on_release(_w, event)
                return False
            sx, sy, wx, wy = self._drag
            dx, dy = event.x_root - sx, event.y_root - sy
            if not self._drag_moved and dx * dx + dy * dy < 16:  # 4px 阈值区分点击与拖动
                return True
            self._drag_moved = True
            self.move(int(wx + dx), int(wy + dy))
            return True
        # 未按下：按悬停位置切换缩放光标，给出「可拖边框/边角」反馈
        direction = self._edge_at(event.x, event.y)
        if direction != self._hover_dir:
            self._hover_dir = direction
            self._set_cursor(direction)
            self._set_resizing_style(direction is not None)
        return False

    def on_release(self, _w, _event):
        if self._resize:
            self._resize_end()
            return True
        if not self._drag:
            return False
        moved = self._drag_moved
        self._drag = None
        self._drag_moved = False
        self._ungrab_pointer()
        if moved:
            pos = self.get_position()
            cw, ch = self._saved_size()
            self.tile["magnet"] = {"x": int(pos[0]), "y": int(pos[1]), "w": cw, "h": ch}
            save_config(self.panel.cfg)
        else:
            self.panel.run_tile(self.tile)
        return True


class OneTapPanel(Gtk.Window):
    def __init__(self, start_hidden=False, middle_click=True):
        super().__init__(title="OneTap 面板")
        self.cfg = load_config()
        self.last_external_wid = None
        self.win_events = queue.Queue()
        self.stop_event = threading.Event()
        self.hide_after_run = True
        self._drag_start = None
        self._tile_drag = None  # 块拖动排序状态
        self._tile_drag_just_finished = False  # 抑制拖动结束紧随的 clicked
        self._drag_ghost = None  # 拖动时跟随指针的悬浮块窗口
        self._grab_cursor = None  # 拖动时的手型光标
        self.magnets = {}  # 桌面悬浮磁块：id(tile) -> MagnetTile
        self.middle_events = queue.Queue()
        self.middle_click_enabled = middle_click
        self.pinned = bool(self.cfg.get("pinned", False))
        self.start_hidden = start_hidden
        self.hotkey_mgr = hotkeys.HotkeyManager(on_error=self.notify) if hotkeys else None

        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.connect("motion-notify-event", self._on_drag_motion)
        self.connect("button-release-event", self._on_drag_release)

        self.set_decorated(False)
        self.set_accept_focus(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_keep_above(self.cfg.get("always_on_top", True))
        # 不使用 set_opacity()：半透明 ARGB 窗口在 Muffin/Cinnamon 下会留下
        # 只有阴影边框的「隐形框」残影（拖走后面板原位置若隐若现的那个框）。
        # 背景改由 CSS 控制为不透明，视觉几乎一致，且 WM 不会为它绘制阴影。
        self.set_default_size(int(self.cfg.get("panel_width", 290)), 300)
        self.set_position(Gtk.WindowPosition.NONE)
        self.connect("delete-event", lambda *a: self.quit())

        self._add_css()
        self._build_ui()
        self.render()

        # 监听活动窗口，并在主循环里把结果收进来
        holder = {"wid": 0}
        def notify_realized(_w):
            holder["wid"] = self.get_window().get_xid() if self.get_window() else 0
        self.connect("realize", notify_realized)
        if self.start_hidden:
            # 先放回用户上次的位置，再 show_all() 让所有子控件完成显示，
            # 随后用控件级 hide() 收起：呼出时 present() 才能完整绘制内容。
            # （只 realize() 顶层窗口会让子控件从未显示，呼出后变成无内容的黑色空框。）
            self._restore_position()
            self.show_all()
            self._disable_wm_shadow()
            self.hide()
        else:
            self.show_all()
        self._disable_wm_shadow()
        self._restore_position()
        if self.get_window():
            holder["wid"] = self.get_window().get_xid()
        GLib.idle_add(self._start_watcher, holder)
        if self.middle_click_enabled:
            GLib.idle_add(self._start_middle_watcher)
        GLib.idle_add(self._start_hotkeys)
        GLib.idle_add(self._setup_block_dnd)
        self._build_tray()

    def _build_tray(self):
        """系统托盘图标与菜单：显示/隐藏、设置、固定、退出。"""
        menu = Gtk.Menu()
        show_item = Gtk.MenuItem(label="显示 / 隐藏 OneTap")
        show_item.connect("activate", lambda _m: self.toggle())
        menu.append(show_item)

        settings_item = Gtk.MenuItem(label="设置")
        settings_item.connect("activate", lambda _m: self.open_settings())
        menu.append(settings_item)

        self.tray_pin_item = Gtk.CheckMenuItem(label="固定面板")
        self.tray_pin_item.set_active(self.pinned)
        self.tray_pin_item.connect("activate", lambda _m: self.toggle_pin())
        menu.append(self.tray_pin_item)

        clear_mag_item = Gtk.MenuItem(label="收回全部悬浮功能块")
        clear_mag_item.connect("activate", lambda _m: self.clear_magnets())
        menu.append(clear_mag_item)

        quit_item = Gtk.MenuItem(label="退出")
        quit_item.connect("activate", lambda _m: self.quit())
        menu.append(quit_item)
        menu.show_all()

        icon_name = "onetap-panel-icon"

        ind = None
        try:
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3
            ind = AyatanaAppIndicator3.Indicator.new(
                "onetap-panel", icon_name,
                AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS)
            ind.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
            ind.set_menu(menu)
            if hasattr(ind, "set_title"):
                ind.set_title("OneTap")
        except (ImportError, ValueError):
            ind = None

        if ind is not None:
            self.tray = ind
        else:
            # 回退：无 AppIndicator 时用 Gtk.StatusIcon
            icon = Gtk.StatusIcon()
            icon.set_from_icon_name(icon_name)
            icon.set_tooltip_text("OneTap")
            icon.connect("popup-menu", lambda _i, button, time:
                         menu.popup(None, None, None, None, button, time))
            icon.connect("activate", lambda _i: self.toggle())
            self.tray = icon

    def _start_watcher(self, holder):
        t = threading.Thread(target=watch_active_window,
                             args=(holder, self.win_events, self.stop_event), daemon=True)
        t.start()
        GLib.timeout_add(120, self._drain_watcher)
        return False

    def _start_middle_watcher(self):
        t = threading.Thread(target=middle_click_watcher,
                             args=(self.middle_events, self.stop_event), daemon=True)
        t.start()
        GLib.timeout_add(60, self._drain_middle_events)
        return False

    def _start_hotkeys(self):
        self.reload_hotkeys()
        GLib.timeout_add(80, self._drain_hotkeys)
        return False

    def _collect_bindings(self):
        """从配置汇总所有全局快捷键：呼出面板 + 每个块的 shortcut。"""
        bindings = {}
        ph = (self.cfg.get("panel_hotkey") or "").strip()
        if ph:
            bindings[ph] = self.toggle
        for group in self.cfg.get("groups", []):
            for tile in group.get("tiles", []):
                sc = (tile.get("shortcut") or "").strip()
                if sc:
                    bindings[sc] = (lambda t=tile: self.run_tile(t))
        return bindings

    def reload_hotkeys(self):
        if not self.hotkey_mgr:
            return
        self.hotkey_mgr.reload(self._collect_bindings())

    def _drain_hotkeys(self):
        if self.hotkey_mgr:
            self.hotkey_mgr.drain()
        return not self.stop_event.is_set()

    def _panel_root_rect(self):
        """查询面板窗口在 root 坐标系中的矩形（与 RECORD 事件同一坐标系，避免 HiDPI 缩放误差）。"""
        win = self.get_window()
        if not win:
            return None
        try:
            out = subprocess.check_output(
                ["xdotool", "getwindowgeometry", "--shell", str(win.get_xid())],
                text=True, stderr=subprocess.DEVNULL
            )
            vals = {}
            for line in out.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    vals[k] = v
            return (int(vals["X"]), int(vals["Y"]), int(vals["WIDTH"]), int(vals["HEIGHT"]))
        except Exception:
            return None

    def _drain_middle_events(self):
        while True:
            try:
                kind, x, y = self.middle_events.get_nowait()
            except queue.Empty:
                break
            if kind == "show":
                self.show_panel(x, y)
            elif kind == "outside_click" and self.is_visible() and not self.pinned:
                rect = self._panel_root_rect()
                if rect:
                    rx, ry, rw, rh = rect
                    # 点击点在面板窗口之外 -> 自动隐藏；点面板内部或已固定则不隐藏
                    if not (rx <= x <= rx + rw and ry <= y <= ry + rh):
                        self.hide()
        return not self.stop_event.is_set()

    def _drain_watcher(self):
        while True:
            try:
                self.last_external_wid = self.win_events.get_nowait()
            except queue.Empty:
                break
        return not self.stop_event.is_set()

    def _add_css(self):
        css = b"""
        .panel-head { background: #263242; padding: 2px 5px; }
        .panel-title { color: #ffffff; font-weight: bold; font-size: 13px; }
        .head-btn { background: transparent; border: none; box-shadow: none;
                    color: #dbe5f0; font-size: 13px; padding: 0px 2px; }
        .head-btn:hover { background: rgba(255, 255, 255, 0.18); color: #ffffff; }
        .head-btn-pinned { background: rgba(106, 166, 245, 0.50); color: #ffffff; }
        .head-btn-pinned:hover { background: rgba(106, 166, 245, 0.68); color: #ffffff; }
        .panel-body { background: #f5f7fa; }
        .tile { border-radius: 8px; background: #ffffff; border: 1px solid #d7dee7; }
        .tile:hover { background: #e8f1ff; border-color: #6aa6f5; }
        .tile-dragging { background: #eaf2ff; border: 2px dashed #9ec2f5;
                         opacity: 0.45; }
        .tile-drop-target { background: #cfe3ff; border: 2px dashed #2f6fd0; }
        .add-tile-slot { background: rgba(255, 255, 255, 0.32);
                         border: 1px dashed rgba(158, 194, 245, 0.60);
                         border-radius: 8px; box-shadow: none; padding: 0; }
        .add-tile-slot:hover { background: rgba(232, 241, 255, 0.75);
                               border: 1px dashed #6aa6f5; }
        .add-tile-circle { border-radius: 50%; background: rgba(159, 216, 180, 0.62);
                           opacity: 0.9; }
        .add-tile-plus { font-size: 30px; font-weight: bold; color: #ffffff;
                         padding-bottom: 4px; }
        .add-tile-slot:hover .add-tile-circle { background: #9fd8b4; opacity: 0.95; }
        .add-tile-slot.tile-drop-target { background: #cfe3ff;
                                          border: 2px dashed #2f6fd0; }
        .add-tile-slot.tile-drop-target .add-tile-circle { background: #9fd8b4;
                                                           opacity: 0.95; }
        .drag-ghost-win { background: transparent; }
        .drag-ghost { background: #ffffff; border: 2px solid #4a90e2;
                      border-radius: 10px;
                      box-shadow: 0 8px 20px rgba(31, 45, 61, 0.32);
                      opacity: 0.94; }
        .drag-ghost .tile-icon { font-size: 22px; }
        .drag-ghost .tile-icon-fa { font-size: 22px; }
        .drag-ghost .tile-icon-emoji { font-family: 'Noto Color Emoji'; font-size: 22px; }
        .magnet-win { background: transparent; }
        .magnet-card { background: #ffffff; border: 1px solid #b8d2f5;
                       border-radius: 10px;
                       box-shadow: 0 4px 14px rgba(31, 45, 61, 0.24); }
        .magnet-card:hover { background: #e8f1ff; border: 2px solid #4a90e2; }
        .magnet-resizing { background: #dbeaff; border: 2px solid #2f6fd0;
                           box-shadow: 0 6px 20px rgba(47, 111, 208, 0.35); }
        .magnet-card .tile-icon { font-size: 18px; }
        .magnet-card .tile-icon-fa { font-size: 18px; }
        .magnet-card .tile-icon-emoji { font-family: 'Noto Color Emoji'; font-size: 18px; }
        .magnet-card .tile-name { font-size: 9px; }
        .tile-icon { font-size: 20px; font-weight: bold; color: #2f6fd0; }
        .tile-icon-fa { font-family: 'Font Awesome 6 Free'; font-weight: 900;
                        font-size: 20px; color: #2f6fd0; }
        .tile-icon-emoji { font-family: 'Noto Color Emoji'; font-size: 20px; }
        .tile-name { font-size: 10px; font-weight: bold; color: #1f2d3d; }
        .tile-shortcut { font-size: 8px; color: #2f6fd0; font-weight: bold; }
        .add-btn { color: #2f6fd0; font-weight: bold; }
        .icon-trigger { background: transparent; border: 1px solid transparent;
                        border-radius: 8px; box-shadow: none; padding: 0; }
        .icon-trigger:hover { background: rgba(128, 128, 128, 0.16); }
        .icon-trigger-glyph { font-size: 20px; }
        .icon-trigger-glyph.fa-glyph { font-family: 'Font Awesome 6 Free'; font-weight: 900; }
        .icon-trigger-glyph.emoji-glyph { font-family: 'Noto Color Emoji'; }
        .icon-preview { font-family: 'Font Awesome 6 Free'; font-weight: 900;
                        font-size: 18px; color: #2f6fd0; min-width: 26px; }
        .icon-preview-plain { font-size: 18px; color: #2f6fd0; min-width: 26px; }
        .fa-pick-glyph { font-family: 'Font Awesome 6 Free'; font-weight: 900;
                         font-size: 20px; color: #2f6fd0; }
        .color-pick-glyph { font-family: 'Noto Color Emoji'; font-size: 20px; }
        .fa-pick-label { font-size: 9px; color: #45576e; }
        .fa-pick-btn { border: 1px solid #e2e8f0; border-radius: 8px;
                       background: #ffffff; padding: 4px 2px; }
        .fa-pick-btn:hover { background: #e8f1ff; border-color: #6aa6f5; }
        /* key sequence step-flow styles: theme-neutral, no hardcoded white */
        .seq-num { font-size: 10px; opacity: 0.6; }
        .seq-badge { font-size: 10px; border-radius: 4px;
                     background: rgba(128,128,128,0.14); padding: 1px 2px; }
        .seq-caps { padding: 1px 0; }
        .seq-cap { font-size: 12px; font-weight: bold; font-family: monospace;
                   border: 1px solid rgba(128,128,128,0.35); border-radius: 4px;
                   background: rgba(128,128,128,0.10); padding: 1px 6px; }
        .seq-cap-mod { font-size: 12px; font-weight: bold; font-family: monospace;
                       border: 1px solid rgba(47,111,208,0.45); border-radius: 4px;
                       background: rgba(47,111,208,0.18); padding: 1px 6px; }
        .seq-plus { font-size: 10px; opacity: 0.5; }
        .seq-chip { font-size: 11px; font-style: italic; opacity: 0.85;
                    background: rgba(128,128,128,0.12); border-radius: 4px; padding: 1px 6px; }
        .seq-add-btn { border-style: dashed; }
        .seq-mode-on { background: rgba(47,111,208,0.20);
                       border-color: rgba(47,111,208,0.55); }
        .seq-cat-on { background: rgba(47,111,208,0.22);
                      border-color: rgba(47,111,208,0.60); }
        .seq-preview { font-family: monospace; font-size: 11px;
                       background: rgba(47,111,208,0.14); border-radius: 4px; padding: 2px 6px; }
        .seq-note { font-size: 10px; opacity: 0.7; }
        /* textproc block editor */
        .tp-chip { padding: 1px 8px; }
        .tp-chip.tp-chip-on { background: rgba(47,111,208,0.18); font-weight: bold;
                              border-color: rgba(47,111,208,0.55); }
        .tp-title { font-weight: bold; }
        .tp-desc { font-size: 10px; opacity: 0.65; }
        .tp-note { font-size: 10px; opacity: 0.7; }
        .tp-err { color: #c0392b; font-size: 11px; }
        .tp-preview { font-family: monospace; font-size: 11px; }
        .tp-rule-off { opacity: 0.55; }
        .tp-cond { padding: 0 8px; min-height: 18px; font-size: 11px; }
        .tp-cond.tp-cond-on { background: rgba(47,111,208,0.16); font-weight: bold;
                              border-color: rgba(47,111,208,0.55); }
        .tp-badge { font-size: 9px; padding: 0 6px; border-radius: 8px; min-height: 0; }
        .tp-st-run { color: #1c7c46; background: rgba(76,159,112,0.18); }
        .tp-st-skip { color: #9a6408; background: rgba(200,150,40,0.18); }
        .tp-st-off { color: #7b8b9c; background: rgba(130,140,150,0.16); }
        .tp-st-err { color: #b03a2e; background: rgba(192,57,43,0.16); }
        .tp-st-then { color: #1d4f9c; background: rgba(47,111,208,0.16); }
        .tp-st-else { color: #6b3fa0; background: rgba(140,90,200,0.18); }
        .tp-st-untaken { color: #9aa8b6; background: rgba(150,160,170,0.12); }
        .tp-branch { padding: 4px 6px 5px 6px; border-radius: 6px;
                     border: 1px solid rgba(120,140,160,0.28); }
        .tp-branch-title { font-size: 10px; font-weight: bold; opacity: 0.8; }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(root)

        # Gtk.Box 是无窗口控件，set_events() 无效，必须用 Gtk.EventBox 才能收到鼠标拖动事件
        head_event = Gtk.EventBox()
        head_event.set_visible_window(True)
        head_event.get_style_context().add_class("panel-head")
        head_event.connect("button-press-event", self._on_head_drag)

        self._head_bar = head_event
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        head_event.add(head)

        # 左侧标题区：应用图标 + 标题，留出左边距避免紧贴标题栏边缘
        # 图标直接用矢量 SVG 按「逻辑尺寸 × 屏幕缩放倍数」光栅化，并带缩放系数绘制，
        # 这样在 HiDPI（如 2x）屏幕上也是 1:1 物理像素，清晰不发虚
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        title_box.set_margin_start(7)
        app_icon = None
        icon_px = 18
        scale = 1
        try:
            scr = Gdk.Screen.get_default()
            scale = max(1, int(scr.get_monitor_scale_factor(0)))
        except Exception:
            try:
                scale = max(1, int(self.get_scale_factor() or 1))
            except Exception:
                scale = 1
        svg_path = os.path.expanduser(
            "~/.local/share/icons/hicolor/scalable/apps/onetap-panel-icon.svg")
        png_path = os.path.expanduser(
            "~/.local/share/icons/hicolor/256x256/apps/onetap-panel-icon.png")
        target_px = icon_px * scale
        for path, is_svg in ((svg_path, True), (png_path, False)):
            if not os.path.isfile(path):
                continue
            try:
                if is_svg:
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        path, target_px, target_px, True)
                else:
                    src = GdkPixbuf.Pixbuf.new_from_file(path)
                    pb = src.scale_simple(target_px, target_px, GdkPixbuf.InterpType.TILES)
                if hasattr(Gdk, "cairo_surface_create_from_pixbuf"):
                    surf = Gdk.cairo_surface_create_from_pixbuf(pb, scale, None)
                    app_icon = Gtk.Image.new_from_surface(surf)
                else:
                    app_icon = Gtk.Image.new_from_pixbuf(pb)
                break
            except Exception:
                app_icon = None
        if app_icon is None:
            app_icon = Gtk.Image.new_from_icon_name("onetap-panel-icon", Gtk.IconSize.MENU)
        app_icon.set_valign(Gtk.Align.CENTER)
        title_box.pack_start(app_icon, False, False, 0)
        title = Gtk.Label(label="OneTap")
        title.get_style_context().add_class("panel-title")
        title.set_halign(Gtk.Align.START)
        title_box.pack_start(title, False, False, 0)
        head.pack_start(title_box, True, True, 0)

        def icon_btn(icon_name, tip, handler):
            b = Gtk.Button()
            b.set_image(Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU))
            b.set_size_request(22, 22)
            b.get_style_context().add_class("head-btn")
            b.set_tooltip_text(tip)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.connect("clicked", handler)
            return b

        self.pin_btn = icon_btn("view-pin-symbolic", "固定面板", lambda _b: self.toggle_pin())

        buttons = (
            icon_btn("preferences-system-symbolic", "设置（呼出快捷键 / 开机自启 / 中键）", lambda _b: self.open_settings()),
            icon_btn("list-add-symbolic", "新建 / 导入功能块", self.open_add_menu),
            self.pin_btn,
            # 右上角 × 只隐藏面板，不退出程序；真正退出请从系统托盘菜单点「退出」
            icon_btn("window-close-symbolic", "隐藏面板", lambda _b: self.hide()),
        )
        for b in buttons:
            head.pack_start(b, False, False, 0)
        root.pack_start(head_event, False, False, 0)
        self.update_pin_ui()

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.get_style_context().add_class("panel-body")
        root.pack_start(self.scrolled, True, True, 0)

    def _on_head_drag(self, _widget, event):
        # 记录按下时的鼠标屏幕坐标和窗口位置，随后由 motion 事件直接 move 窗口。
        # 不用 begin_move_drag()：它对无边框 UTILITY 窗口在部分 WM（如 Muffin）下不生效。
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            pos = self.get_position()
            self._drag_start = (event.x_root, event.y_root, pos[0], pos[1])
            return True
        return False

    # ---------------- 块自由摆放与拖动 ----------------

    def _flat_tiles(self):
        """返回所有块（展平分组）。"""
        out = []
        for group in self.cfg.get("groups", []):
            out.extend(group.get("tiles", []))
        return out

    def _tile_slot_map(self):
        """返回 {网格格位 slot: 块}；顺带保证每个块都有唯一 slot。"""
        _ensure_tile_slots(self.cfg)
        out = {}
        for t in self._flat_tiles():
            if isinstance(t, dict):
                out[int(t["slot"])] = t
        return out

    def _set_grab_cursor(self, active):
        """拖动期间把指针切成手型（grabbing），结束恢复默认。"""
        try:
            display = Gdk.Display.get_default()
            win = self.get_window()
            if active:
                if self._grab_cursor is None:
                    try:
                        self._grab_cursor = Gdk.Cursor.new_from_name(display, "grabbing")
                    except Exception:
                        self._grab_cursor = Gdk.Cursor(Gdk.CursorType.HAND2)
                if win:
                    win.set_cursor(self._grab_cursor)
            else:
                if win:
                    win.set_cursor(None)
        except Exception:
            pass

    def _drag_ghost_create(self, tile):
        """创建一个跟随指针的悬浮块窗口（无焦点、输入穿透，不会干扰拖拽事件）。"""
        try:
            self._drag_ghost_destroy()
            ghost = Gtk.Window(type=Gtk.WindowType.POPUP)
            ghost.set_decorated(False)
            ghost.set_accept_focus(False)
            ghost.set_keep_above(True)
            ghost.set_type_hint(Gdk.WindowTypeHint.TOOLTIP)
            ghost.set_app_paintable(True)
            ghost.set_position(Gtk.WindowPosition.NONE)
            ghost.get_style_context().add_class("drag-ghost-win")
            screen = Gdk.Screen.get_default()
            visual = screen.get_rgba_visual()
            if visual:
                ghost.set_visual(visual)

            wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            wrap.get_style_context().add_class("drag-ghost-win")
            wrap.set_border_width(10)  # 给阴影留出空间
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            card.set_halign(Gtk.Align.CENTER)
            card.set_valign(Gtk.Align.CENTER)
            card.get_style_context().add_class("drag-ghost")

            tw = int(self.cfg.get("tile_width", 64))
            th = int(self.cfg.get("tile_height", 64))
            card.set_size_request(tw, th)

            icon = icon_widget(tile.get("icon"), 20)
            name = Gtk.Label(label=tile.get("name", "未命名"))
            name.get_style_context().add_class("tile-name")
            name.set_max_width_chars(6)
            name.set_ellipsize(3)
            name.set_justify(Gtk.Justification.CENTER)
            card.pack_start(icon, False, False, 0)
            card.pack_start(name, False, False, 0)
            wrap.pack_start(card, False, False, 0)
            ghost.add(wrap)
            ghost.show_all()
            gwin = ghost.get_window()
            if gwin and self._grab_cursor:
                gwin.set_cursor(self._grab_cursor)
            self._drag_ghost = ghost
        except Exception:
            self._drag_ghost = None

    def _drag_ghost_move(self, root_x, root_y):
        """把悬浮块中心对齐指针（GDK 逻辑坐标）。"""
        ghost = self._drag_ghost
        if not ghost:
            return
        try:
            w, h = ghost.get_size()
            ghost.move(int(root_x - w / 2), int(root_y - h / 2))
        except Exception:
            pass

    def _drag_ghost_destroy(self):
        ghost = getattr(self, "_drag_ghost", None)
        if ghost is not None:
            self._drag_ghost = None
            try:
                ghost.destroy()
            except Exception:
                pass

    def _tile_drag_begin(self, tile_btn, event):
        """左键按住某个块，记录起点；移动超过阈值才进入拖动。"""
        tile = getattr(tile_btn, "tile", None)
        if not isinstance(tile, dict):
            return
        try:
            from_slot = int(tile.get("slot", 0))
        except (TypeError, ValueError):
            return
        self._tile_drag = {
            "button": tile_btn,
            "tile": tile,
            "from": from_slot,
            "target": from_slot,
            "start_x": event.x_root,
            "start_y": event.y_root,
            "active": False,
        }
        self._tile_drag_just_finished = False

    def _cell_at_root_point(self, rx, ry):
        """返回 GDK root 逻辑坐标 (rx, ry) 所在网格格的 slot（含空白格），不在任何格上返回 None。"""
        win = self.get_window()
        if not win or not getattr(self, "_grid", None):
            return None
        _win, ox, oy = win.get_origin()
        for child in self._grid.get_children():
            pos = child.translate_coordinates(self, 0, 0)
            if pos is None:
                continue
            alloc = child.get_allocation()
            x, y = ox + pos[0], oy + pos[1]
            if x <= rx <= x + alloc.width and y <= ry <= y + alloc.height:
                s = getattr(child, "slot", None)
                if s is None and isinstance(getattr(child, "tile", None), dict):
                    s = child.tile.get("slot")
                return int(s) if isinstance(s, int) else None
        return None

    def _tile_root_center(self, tile_btn):
        """返回某块在面板上当前位置的 GDK root 逻辑坐标中心，供磁块原地浮起。"""
        win = self.get_window()
        if not win:
            return (None, None)
        try:
            _win, ox, oy = win.get_origin()
            pos = tile_btn.translate_coordinates(self, 0, 0)
            alloc = tile_btn.get_allocation()
            if pos is not None:
                return (ox + pos[0] + alloc.width / 2, oy + pos[1] + alloc.height / 2)
        except Exception:
            pass
        return (None, None)

    def _tile_drag_update(self, event):
        drag = self._tile_drag
        if drag is None:
            return False
        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            self._tile_drag_end()
            return False
        dx = event.x_root - drag["start_x"]
        dy = event.y_root - drag["start_y"]
        if not drag["active"]:
            if dx * dx + dy * dy < 36:  # 6px 阈值，区分点击与拖动
                return True
            drag["active"] = True
            try:
                drag["button"].get_style_context().add_class("tile-dragging")
            except Exception:
                pass
            self._set_grab_cursor(True)
            self._drag_ghost_create(drag["tile"])
            self._drag_ghost_move(event.x_root, event.y_root)
        if drag["active"]:
            self._drag_ghost_move(event.x_root, event.y_root)
        hit = self._cell_at_root_point(event.x_root, event.y_root)
        if hit is not None and hit != drag["target"]:
            drag["target"] = hit
            # 目标格高亮（含空白格），给出落点反馈
            for child in self._grid.get_children():
                ctx = child.get_style_context()
                ctx.remove_class("tile-drop-target")
                s = getattr(child, "slot", None)
                if s is None and isinstance(getattr(child, "tile", None), dict):
                    s = child.tile.get("slot")
                if s == hit and child is not drag["button"]:
                    ctx.add_class("tile-drop-target")
        return True

    def _tile_drag_end(self):
        drag = self._tile_drag
        self._tile_drag = None
        if drag is None:
            return
        drag["button"].get_style_context().remove_class("tile-dragging")
        for child in self._grid.get_children():
            child.get_style_context().remove_class("tile-drop-target")
        self._drag_ghost_destroy()
        self._set_grab_cursor(False)
        if drag["active"]:
            self._tile_drag_just_finished = True
            GLib.timeout_add(0, lambda: setattr(self, "_tile_drag_just_finished", False) or False)
            from_slot, to_slot = drag["from"], drag["target"]

            def apply_move():
                tile = drag["tile"]
                slots = self._tile_slot_map()
                if to_slot is None or to_slot == from_slot or tile.get("slot") != from_slot:
                    return False
                other = slots.get(to_slot)
                if other is tile:
                    return False
                if other is None:
                    tile["slot"] = to_slot  # 落在空白格：移动到该格，原位留空
                else:
                    tile["slot"], other["slot"] = to_slot, from_slot  # 落在已有块上：交换位置
                save_config(self.cfg)
                self.render()
                self.reload_hotkeys()
                return False

            if to_slot is not None and to_slot != from_slot:
                GLib.idle_add(apply_move)

    def _on_drag_motion(self, _widget, event):
        if self._tile_drag is not None:
            return self._tile_drag_update(event)
        if self._drag_start is None:
            return False
        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            self._drag_start = None
            return False
        sx, sy, wx, wy = self._drag_start
        self.move(int(wx + event.x_root - sx), int(wy + event.y_root - sy))
        return True

    def _on_drag_release(self, _widget, _event):
        if self._tile_drag is not None:
            was_active = self._tile_drag["active"]
            self._tile_drag_end()
            return was_active  # 拖动过则吞掉 clicked，普通点击放行以执行块
        # 记录用户拖到的位置，下次呼出直接回到这里，不再弹到屏幕中央
        if self._drag_start is not None:
            try:
                pos = self.get_position()
                if pos[0] >= 0 and pos[1] >= 0:
                    self.cfg["panel_x"], self.cfg["panel_y"] = int(pos[0]), int(pos[1])
                    save_config(self.cfg)
            except Exception:
                pass
        self._drag_start = None
        return False

    def _disable_wm_shadow(self):
        disable_wm_shadow_for(self.get_window())

    def _restore_position(self):
        """把面板放回用户上次拖到的位置；首次启动不居中，避免占用桌面中央。"""
        x, y = self.cfg.get("panel_x"), self.cfg.get("panel_y")
        if isinstance(x, int) and isinstance(y, int) and x >= 0 and y >= 0:
            self.move(x, y)

    def _move_follow_mouse(self, root_x=None, root_y=None):
        """把面板弹到鼠标所在位置，并保证整个面板落在屏幕内。

        RECORD/xdotool 给的是 X11 物理像素，self.move() 用 GDK 逻辑坐标，
        HiDPI（缩放 2x）下须按 get_scale_factor() 换算，否则位置会偏一倍。
        """
        if root_x is None or root_y is None:
            pos = pointer_root_pos()
            if not pos:
                self._restore_position()
                return
            root_x, root_y = pos
        scale = max(1, self.get_scale_factor())
        lx, ly = root_x / scale, root_y / scale
        w, h = self.get_size()
        if w <= 1 or h <= 1:
            w, h = self.get_default_size()
        screen = Gdk.Screen.get_default()
        sw, sh = screen.get_width(), screen.get_height()
        margin = 4
        offset = 6  # 略向右下偏移，避免面板左上角正好压住鼠标指针
        x = min(max(margin, lx + offset), max(margin, sw - w - margin))
        y = min(max(margin, ly + offset), max(margin, sh - h - margin))
        self.move(int(x), int(y))

    def render(self):
        for child in self.scrolled.get_children():
            self.scrolled.remove(child)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body.set_border_width(8)
        cols = max(1, int(self.cfg.get("columns", 4)))

        # 全局自由网格：每个块放在自己 slot 对应的格子，空格保留（可拖入或点击添加），不强制紧凑
        slot_map = self._tile_slot_map()

        grid = Gtk.Grid(column_spacing=6, row_spacing=6)
        max_slot = max(slot_map) if slot_map else -1
        # 在最后一个块之后保留可点击的空白「＋」格：补齐最后一行剩余格位；
        # 最后一行刚好排满（或空面板）时再放一个空白格，保证随时能看到加号入口。
        total_cells = max_slot + 1
        rem = total_cells % cols
        if total_cells == 0:
            total_cells = 1
        elif rem == 0:
            total_cells += 1
        else:
            total_cells += cols - rem
        body.set_border_width(8)
        for cell in range(total_cells):
            r, c = divmod(cell, cols)
            tile = slot_map.get(cell)
            if tile is not None:
                btn = TileButton(tile, self.cfg, self)
                btn.slot = cell
                grid.attach(btn, c, r, 1, 1)
            else:
                grid.attach(AddTileSlot(self.cfg, self, cell), c, r, 1, 1)
        self._grid = grid
        body.pack_start(grid, False, False, 0)

        self.scrolled.add(body)
        body.show_all()

        # 按实际占用行数自适应窗口高度（含末尾的空白「＋」格），块多时内部滚动
        rows = (total_cells + cols - 1) // cols if total_cells > 0 else 0
        tw = int(self.cfg.get("tile_width", 64))
        th = int(self.cfg.get("tile_height", 64))
        # 宽度严格按实际网格内容计算：左右各 8px 内边距 + 块宽 + 间距，左右留白完全对称
        pw = cols * tw + (cols - 1) * 6 + 16
        if rows > 0:
            content_h = 16 + rows * th + max(0, rows - 1) * 6
        else:
            content_h = 0
        head_h = 24
        try:
            head_h = max(20, self._head_bar.get_preferred_height()[1])
        except Exception:
            pass
        need_scroll = content_h > (660 - head_h)
        win_h = 660 if need_scroll else head_h + content_h
        # 内容能完整显示时不启用滚动条，避免右侧被滚动条预留 15px 造成左右不对称
        self.scrolled.set_policy(
            Gtk.PolicyType.NEVER,
            Gtk.PolicyType.AUTOMATIC if need_scroll else Gtk.PolicyType.NEVER)
        self.set_size_request(pw, -1)
        if self.get_realized():
            self.resize(pw, win_h)
        else:
            self.set_default_size(pw, win_h)
        self._sync_magnets()
        if self.get_realized():
            GLib.idle_add(self._setup_block_dnd)  # render 重建块/空白格后重新注册拖放目标

    # ---------------- 桌面悬浮磁块 ----------------

    def _magnet_tiles(self):
        """返回当前被设为悬浮磁块的块（id(tile) -> tile）。"""
        out = {}
        for group in self.cfg.get("groups", []):
            for tile in group.get("tiles", []):
                if isinstance(tile.get("magnet"), dict):
                    out[id(tile)] = tile
        return out

    def _sync_magnets(self, at=None):
        """按配置同步桌面磁块窗口：新增、刷新内容或收回。"""
        want = self._magnet_tiles()
        for key in list(self.magnets):
            if key not in want:
                try:
                    self.magnets.pop(key).destroy()
                except Exception:
                    self.magnets.pop(key, None)
        for key, tile in want.items():
            win = self.magnets.get(key)
            sig = (tile.get("name"), tile.get("icon"), tile.get("type"),
                   tile.get("hint"), tile.get("shortcut"))
            if win is None:
                win = MagnetTile(tile, self.cfg, self,
                                 at[0] if at else None, at[1] if at else None)
                win._sig = sig
                self.magnets[key] = win
            elif win.tile is not tile or getattr(win, "_sig", None) != sig:
                win.tile = tile
                win._sig = sig
                win.refresh()

    def make_magnet(self, tile, x_root=None, y_root=None):
        """把指定块单独放到桌面成为悬浮磁块，并收起主面板。"""
        # TileButton 的 button-press-event 坐标为 GDK 逻辑坐标，与 window.move() 同系，无需按缩放换算
        at = (x_root, y_root) if x_root is not None and y_root is not None else None
        tile["magnet"] = {}  # 占位标记，_sync_magnets 会按本次右键位置创建磁块并写入坐标
        self.hide()
        self._sync_magnets(at=at)
        save_config(self.cfg)
        return self.magnets.get(id(tile))

    def remove_magnet(self, tile):
        """收回某个悬浮磁块（面板里的块本身仍保留）。"""
        tile.pop("magnet", None)
        save_config(self.cfg)
        self._sync_magnets()

    def clear_magnets(self):
        """收回全部悬浮功能块。"""
        for group in self.cfg.get("groups", []):
            for tile in group.get("tiles", []):
                tile.pop("magnet", None)
        save_config(self.cfg)
        self._sync_magnets()

    # ---------------- 动作执行 ----------------

    def _target_window(self):
        """优先用最近的活动窗口；其次用 PRIMARY 选区所属窗口。"""
        return self.last_external_wid or selection_owner_window()

    def _run_textproc(self, tile):
        """执行文本处理块：读取选区/剪贴板 → 按规则流水线处理 → 写回剪贴板（可选粘贴替换）。"""
        if textproc is None:
            self.notify("缺少文本处理模块 onetap_textproc.py，请重新运行 install.sh 安装面板")
            return
        rules = textproc.normalize_rules(tile.get("rules"), strict=False)
        if not rules:
            self.notify("文本处理块还没有添加任何处理步骤")
            return
        name = tile.get("name", "") or "文本处理"
        output = tile.get("output") or "paste"
        keep = bool(tile.get("keep", True))
        want_notify = bool(tile.get("notify", False))
        wid = self._target_window()

        def work():
            try:
                text = read_selection_or_clipboard_raw()
                if not text:
                    GLib.idle_add(self.notify, "没有读到文字：请先选中文字或复制内容，再点此块")
                    return
                res = textproc.apply_pipeline(text, rules)
                if res.get("error"):
                    GLib.idle_add(self.notify, f"{name} · {res['error']}")
                    return
                out = res["text"]
                if output == "append":
                    final = text if out == "" else text + "\n" + out
                else:
                    final = out
                if keep and final == text:
                    if want_notify:
                        GLib.idle_add(self.notify, f"{name}：文字没有变化，未改动剪贴板")
                    return
                if not set_clipboard_text(final):
                    GLib.idle_add(self.notify, "写入剪贴板失败：请确认已安装 xclip")
                    return
                if output in ("paste", "append"):
                    time.sleep(0.06)
                    target = wid or selection_owner_window()
                    if target:
                        # 不用 --sync：目标窗口已关闭/无法激活时会阻塞，非 sync 加超时即可
                        try:
                            subprocess.run(["xdotool", "windowactivate", target],
                                           timeout=1.5, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                        time.sleep(0.08)
                    try:
                        subprocess.run(["xdotool", "key", "--clearmodifiers",
                                        "--delay", "18", "ctrl+v"], timeout=3,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                if want_notify:
                    GLib.idle_add(self.notify, f"{name} 已完成")
            except Exception as e:
                GLib.idle_add(self.notify, f"{name} 执行失败：{e}")

        threading.Thread(target=work, daemon=True).start()

    def run_tile(self, tile):
        kind = tile.get("type", "command")
        value = tile.get("value", "")
        if kind == "textproc":
            self._run_textproc(tile)
            return
        if not value:
            return
        want_notify = bool(tile.get("notify", False))
        try:
            if kind == "command":
                env = os.environ.copy()
                wid = self._target_window()
                if wid:
                    env["ONETAP_LAST_WID"] = str(wid)
                # 块级通知开关联动脚本自身的静音提示
                env["ONETAP_QUIET"] = "0" if want_notify else "1"
                subprocess.Popen(value, shell=True, cwd=os.path.expanduser("~"),
                                 env=env, start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                # 脚本本身会弹提示的不再重复弹，其余块按需补一条完成提示
                self_notifying = ("auto_merge_selection.py" in value or "zh_clean_icon.py" in value)
                if want_notify and not self_notifying:
                    self.notify(f"{tile.get('name', '')} 已完成")
            elif kind == "url":
                url = normalize_url(value)
                if not url:
                    return
                sel_mode = tile.get("sel_mode") or "none"
                if sel_mode != "none":
                    url, _used = apply_selection_to_url(url, sel_mode, get_selected_text())
                browser = (tile.get("browser") or "").strip()
                cmd, note = build_url_command(browser, url, tile.get("window_mode") or "normal")
                subprocess.Popen(cmd, start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if note and quiet_notify:
                    quiet_notify(note, 2200, style=self.cfg.get("notify_style", DEFAULT_STYLE))
                if want_notify:
                    self.notify(f"{tile.get('name', '')} 已完成")
            elif kind in ("keys", "text"):
                wid = self._target_window()
                delay = int(self.cfg.get("key_delay", 70))
                seq = value
                tile_name = tile.get("name", "")

                def _run_keys():
                    try:
                        if wid:
                            # 不用 --sync：若目标窗口已关闭/最小化/无法激活，--sync 会让 xdotool
                            # 无限阻塞执行线程，若干秒后按键才错发到别的窗口。
                            # 非 sync 只发激活请求并加超时，绝不挂起。
                            try:
                                subprocess.run(["xdotool", "windowactivate", wid], timeout=1.5,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            except (subprocess.TimeoutExpired, OSError):
                                pass
                            time.sleep(0.08)
                        if kind == "keys":
                            self._send_keys(seq, delay)
                        else:
                            subprocess.run(["xdotool", "type", "--clearmodifiers",
                                            "--delay", "12", "--", seq], timeout=5,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        if want_notify:
                            GLib.idle_add(self.notify, f"{tile_name} 已完成")
                    except Exception as e:
                        GLib.idle_add(self.notify, f"执行失败：{e}")

                # 后台线程执行：序列开头的纯延时（如截图前等几秒）不会卡住 GTK 主线程，
                # 延时期间用户仍可自由移动鼠标、切换窗口或呼出面板。
                threading.Thread(target=_run_keys, daemon=True).start()
        except Exception as e:
            self.notify(f"执行失败：{e}")

    def _append_action_items(self, menu, tile):
        """把块的右键扩展动作插到菜单顶部，再用分隔线隔开管理项。"""
        actions = tile.get("actions") or []
        if not actions:
            return
        for act in actions:
            label = act.get("name") or act.get("value", "")
            if not label:
                continue
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _m, a=act: self.run_action(tile, a))
            menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())

    def run_action(self, tile, action):
        """执行块的右键扩展动作：按参数定义收集输入、替换 {参数名}，再复用 run_tile 执行。"""
        act_type = action.get("type") or tile.get("type", "command")
        value = action.get("value", "")
        label = action.get("name") or "扩展动作"
        params = [p for p in (action.get("params") or []) if isinstance(p, dict)]
        input_params = [p for p in params if p.get("kind") != "note"]
        if input_params:
            values = self._prompt_params(f"{tile.get('name', '')} · {label}", params)
            if values is None:
                return  # 用户取消
            value = inject_action_params(value, input_params, values)
        pseudo = {
            "name": f"{tile.get('name', '')} · {label}",
            "type": act_type,
            "value": value,
            "notify": action.get("notify", tile.get("notify", False)),
        }
        for k in ("browser", "window_mode", "sel_mode"):
            if k in action:
                pseudo[k] = action[k]
        ms = 0
        if action.get("delay_prompt"):
            entered = self._prompt_delay(f"{tile.get('name', '')} · {label}")
            if entered is None:
                return  # 兼容旧配置里的延时动作
            ms = entered
            if "{delay}" in pseudo["value"]:
                pseudo["value"] = pseudo["value"].replace("{delay}", str(ms))
                ms = 0
        # 与左键执行块一致：确认执行后立刻收起面板（延时截图需露出桌面摆鼠标），
        # 固定(pinned)状态下保持显示；参数窗/延时窗取消时上面已 return，面板不受影响。
        if getattr(self, "hide_after_run", True) and not getattr(self, "pinned", False):
            self.hide()
        if ms > 0:
            def _delayed_fire():
                time.sleep(ms / 1000.0)
                GLib.idle_add(self.run_tile, pseudo)
            threading.Thread(target=_delayed_fire, daemon=True).start()
        else:
            self.run_tile(pseudo)

    def _prompt_params(self, title, params):
        """按参数定义渲染通用输入窗，返回 {参数名: 值}；取消返回 None。
        参数类型：text 文本文字 / number 数字(秒) / select 下拉 / toggle 开关 / note 说明描述。
        用自建 MainLoop 而非 dlg.run()，与 _tile_dialog 一致，避免模态嵌套问题。"""
        inputs = [p for p in params if p.get("kind") != "note"]
        dlg = Gtk.Dialog(title="输入参数", modal=True)
        dlg.set_position(Gtk.WindowPosition.CENTER)
        dlg.add_buttons("取消", Gtk.ResponseType.CANCEL, "执行", Gtk.ResponseType.OK)
        dlg.set_default_size(380, max(120, 90 + len(inputs) * 46))
        content = dlg.get_content_area()
        content.set_border_width(12)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.pack_start(box, True, True, 0)

        tip = Gtk.Label(label=title)
        tip.set_halign(Gtk.Align.START)
        tip.set_ellipsize(3)
        tip.set_max_width_chars(42)
        tip.get_style_context().add_class("seq-note")
        box.pack_start(tip, False, False, 0)

        widgets = []
        for p in params:
            kind = p.get("kind") or "text"
            name = str(p.get("name") or "参数").strip()
            default = str(p.get("default") or "")
            hint = str(p.get("hint") or "")
            if kind == "note":
                lbl = Gtk.Label(label=hint or name)
                lbl.set_halign(Gtk.Align.START)
                lbl.set_line_wrap(True)
                note_ctx = lbl.get_style_context()
                note_ctx.add_class("seq-note")
                box.pack_start(lbl, False, False, 0)
                continue
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            head = Gtk.Label(label=name)
            head.set_width_chars(7)
            head.set_halign(Gtk.Align.START)
            head.set_ellipsize(3)
            head.set_max_width_chars(8)
            row.pack_start(head, False, False, 0)
            if kind == "select":
                w = Gtk.ComboBoxText()
                opts = [o.strip() for o in re.split(r"[,，]", p.get("options") or "") if o.strip()]
                if not opts and default:
                    opts = [default]
                for o in opts:
                    w.append(o, o)
                if default in opts:
                    w.set_active_id(default)
                elif opts:
                    w.set_active(0)
            elif kind == "toggle":
                w = Gtk.CheckButton()
                w.set_active(default.strip().lower() in ("是", "开", "true", "1", "yes"))
            elif kind == "number":
                w = Gtk.Entry(text=default)
                w.set_width_chars(8)
                w.set_placeholder_text("数字，可含小数")
            else:
                w = Gtk.Entry(text=default)
                w.set_placeholder_text(hint or name)
            row.pack_start(w, True, True, 0)
            if kind == "number" and re.search(r"秒|延|等", name):
                row.pack_start(Gtk.Label(label="秒"), False, False, 0)
            box.pack_start(row, False, False, 0)
            if hint and kind != "note":
                sub = Gtk.Label(label=hint)
                sub.set_halign(Gtk.Align.START)
                sub.set_line_wrap(True)
                sub.set_max_width_chars(44)
                sub.get_style_context().add_class("seq-note")
                box.pack_start(sub, False, False, 0)
            widgets.append((name, kind, w))

        dlg.show_all()

        loop = GLib.MainLoop()
        answer = {"resp": None}

        def on_resp(_d, rid):
            answer["resp"] = rid
            loop.quit()

        def on_del(_d, _e):
            answer["resp"] = Gtk.ResponseType.DELETE_EVENT
            loop.quit()
            return True

        dlg.connect("response", on_resp)
        dlg.connect("delete-event", on_del)
        dlg.present()
        loop.run()
        resp = answer["resp"]
        out = None
        if resp == Gtk.ResponseType.OK:
            out = {}
            for name, kind, w in widgets:
                if kind == "select":
                    out[name] = w.get_active_id() or ""
                elif kind == "toggle":
                    out[name] = "是" if w.get_active() else "否"
                else:
                    out[name] = w.get_text().strip()
        dlg.destroy()
        return out

    def _prompt_delay(self, title, default_ms=2000):
        """兼容旧配置的延时小框，返回毫秒；取消返回 None。"""
        dlg = Gtk.Dialog(title="自定义延时", modal=True)
        dlg.set_position(Gtk.WindowPosition.CENTER)
        dlg.add_buttons("取消", Gtk.ResponseType.CANCEL, "执行", Gtk.ResponseType.OK)
        dlg.set_default_size(320, 120)
        content = dlg.get_content_area()
        content.set_border_width(12)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.pack_start(Gtk.Label(label="延时"), False, False, 0)
        spin = Gtk.SpinButton.new_with_range(0.0, 60.0, 0.1)
        spin.set_digits(2)
        spin.set_value(default_ms / 1000.0)
        spin.set_width_chars(6)
        row.pack_start(spin, True, True, 0)
        row.pack_start(Gtk.Label(label="秒后执行"), False, False, 0)
        content.pack_start(row, False, False, 0)
        tip = Gtk.Label(label=title)
        tip.set_halign(Gtk.Align.START)
        tip.set_ellipsize(3)
        tip.set_max_width_chars(38)
        tip.get_style_context().add_class("seq-note")
        content.pack_start(tip, False, False, 0)
        dlg.show_all()

        loop = GLib.MainLoop()
        answer = {"resp": None}

        def on_resp(_d, rid):
            answer["resp"] = rid
            loop.quit()

        def on_del(_d, _e):
            answer["resp"] = Gtk.ResponseType.DELETE_EVENT
            loop.quit()
            return True

        dlg.connect("response", on_resp)
        dlg.connect("delete-event", on_del)
        dlg.present()
        loop.run()
        resp = answer["resp"]
        ms = int(round(spin.get_value() * 1000)) if resp == Gtk.ResponseType.OK else None
        dlg.destroy()
        return ms

    def _send_keys(self, seq, default_delay):
        """逐步发送按键/文本/延时，每步都带超时，任何一步卡住都不会挂起整个面板。"""
        for step in parse_key_steps(seq, default_delay):
            kind = step.get("kind", "key")
            if kind == "wait":
                if step["delay"] > 0:
                    time.sleep(step["delay"] / 1000.0)
                continue
            try:
                if kind == "text":
                    # 文本串用 xdotool type 逐字输入（支持中文需输入法，这里按字面字符输入）
                    subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "12",
                                    step["key"]], timeout=8,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    subprocess.run(["xdotool", "key", "--clearmodifiers", "--delay", "18",
                                    step["key"]], timeout=3,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (subprocess.TimeoutExpired, OSError):
                # 单步超时就中止后续按键，避免迟到按键错发到其他窗口
                return
            if step["delay"] > 0:
                time.sleep(step["delay"] / 1000.0)

    def notify(self, msg):
        """静音弹窗提示，跟随用户在设置里选中的样式。"""
        if quiet_notify is not None:
            quiet_notify(msg, 1800, style=self.cfg.get("notify_style", DEFAULT_STYLE))

    # ---------------- 功能块导出 / 导入 ----------------

    def _popup_menu_at(self, menu, widget):
        """把菜单贴到指定控件下方；控件不可用时退回鼠标位置。"""
        if widget is not None:
            try:
                menu.attach_to_widget(widget, None)
                menu.popup_at_widget(widget, Gdk.Gravity.SOUTH_WEST,
                                     Gdk.Gravity.NORTH_WEST, None)
                return
            except Exception:
                pass
        menu.popup_at_pointer(None)

    def open_add_menu(self, btn=None):
        """标题栏「＋」：新建功能块，或从导出的 .onetap.json 文件导入功能块。"""
        menu = Gtk.Menu()
        add_item = Gtk.MenuItem(label="新建功能块…")
        add_item.connect("activate", lambda _m: self.add_tile())
        imp_item = Gtk.MenuItem(label="导入功能块…")
        imp_item.connect("activate", lambda _m: self.import_block_choose())
        menu.append(add_item)
        menu.append(imp_item)
        menu.show_all()
        self._popup_menu_at(menu, btn)

    def open_slot_menu(self, slot_btn):
        """空白格「＋」：在本格新建功能块，或导入功能块到本格。"""
        menu = Gtk.Menu()
        add_item = Gtk.MenuItem(label="新建功能块…")
        add_item.connect("activate", lambda _m: self.add_tile(slot=slot_btn.slot))
        imp_item = Gtk.MenuItem(label="导入功能块…")
        imp_item.connect("activate", lambda _m: self.import_block_choose(slot=slot_btn.slot))
        menu.append(add_item)
        menu.append(imp_item)
        menu.show_all()
        self._popup_menu_at(menu, slot_btn)

    def _default_block_export_path(self, tile):
        try:
            os.makedirs(BLOCK_EXPORT_DIR, exist_ok=True)
        except OSError:
            pass
        return os.path.join(BLOCK_EXPORT_DIR,
                            sanitize_block_filename(tile.get("name")) + BLOCK_FILE_EXT)

    def _write_block_export(self, tile, path, embed_scripts=False):
        """把块写入 .onetap.json 文件（自动补扩展名、建目录、原子替换）。"""
        path = normalize_block_export_path(path)
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(serialize_block(tile, embed_scripts=embed_scripts),
                      f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return path

    def export_tile_file(self, tile, restore=None):
        """弹出系统保存对话框，把功能块导出为 .onetap.json 备份文件。

        restore: 由模态编辑窗调用时传入，对话框选完路径后用于恢复被暂时隐藏的编辑窗。
        """
        if not isinstance(tile, dict):
            return
        zenity = shutil.which("zenity")
        if not zenity:
            if restore:
                restore()
            self.notify("缺少 zenity，无法弹出保存对话框")
            return
        default_path = self._default_block_export_path(tile)
        q = queue.Queue()

        def run_chooser():
            try:
                p = subprocess.run(
                    [zenity, "--file-selection", "--save", "--confirm-overwrite",
                     "--title=导出功能块", f"--filename={default_path}"],
                    capture_output=True, text=True, timeout=180)
                q.put(("ok", p.stdout.strip()) if p.returncode == 0 and p.stdout.strip()
                      else ("cancel",))
            except Exception as e:
                q.put(("err", str(e)))

        threading.Thread(target=run_chooser, daemon=True).start()

        def poll():
            try:
                res = q.get_nowait()
            except queue.Empty:
                return True
            if restore:
                try:
                    restore()
                except Exception:
                    pass
            if res[0] == "ok":
                try:
                    path = self._write_block_export(tile, res[1], embed_scripts=True)
                    self.notify(f"已导出「{tile.get('name', '')}」到 {path}")
                except Exception as e:
                    self.notify(f"导出失败：{e}")
            elif res[0] == "err":
                self.notify(f"导出失败：{res[1]}")
            return False

        GLib.timeout_add(80, poll)

    def _resolve_import_target(self, slot=None):
        """返回 (落点格位, 是否落在用户指定的空白格)。"""
        slots = self._tile_slot_map()
        if isinstance(slot, int) and slot >= 0 and slot not in slots:
            return slot, True
        return ((max(slots) + 1) if slots else 0), False

    def _insert_imported_block(self, block, slot=None, embedded_files=None):
        """把校验后的块作为新功能块加入网格（名称重复自动加序号），返回新块。

        embedded_files: 随块内嵌的脚本源码 {文件名: 内容}，导入前自动落地到 ~/.local/bin，
        使带后端脚本的功能块下载后拖入面板即可直接运行。
        """
        installed = install_embedded_files(embedded_files or {})
        target, _is_blank = self._resolve_import_target(slot)
        existing = {str(t.get("name") or "") for t in self._flat_tiles()
                    if isinstance(t, dict)}
        base = str(block.get("name") or "功能块")
        name = base
        k = 2
        while name in existing:
            name = f"{base} ({k})"
            k += 1
        new_tile = dict(block)
        new_tile["name"] = name
        new_tile["slot"] = target
        new_tile.pop("magnet", None)
        if not self.cfg.get("groups"):
            self.cfg["groups"] = [{"name": "默认", "tiles": []}]
        self.cfg["groups"][-1].setdefault("tiles", []).append(new_tile)
        save_config(self.cfg)
        self.render()
        self.reload_hotkeys()
        self._last_installed_scripts = installed
        return new_tile

    def _import_preview_dialog(self, block, slot=None, source_path="", embedded_files=None):
        """导入前预览确认：显示块信息、落点位置与快捷键冲突提醒。"""
        dlg = Gtk.Dialog(title="导入功能块", modal=True,
                         transient_for=self if self.get_visible() else None)
        dlg.add_buttons("取消", Gtk.ResponseType.CANCEL, "导入", Gtk.ResponseType.OK)
        dlg.set_default_size(430, -1)
        box = dlg.get_content_area()
        box.set_border_width(14)
        box.set_spacing(8)

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        icon = icon_widget(block.get("icon"), 26)
        icon.set_valign(Gtk.Align.START)
        card.pack_start(icon, False, False, 0)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        l_name = Gtk.Label()
        l_name.set_markup("<b>" + GLib.markup_escape_text(str(block.get("name", ""))) + "</b>")
        l_name.set_halign(Gtk.Align.START)
        info.pack_start(l_name, False, False, 0)
        l_type = Gtk.Label(label="类型：" + TYPE_LABELS.get(block.get("type", ""), str(block.get("type", ""))))
        l_type.set_halign(Gtk.Align.START)
        l_type.get_style_context().add_class("seq-note")
        info.pack_start(l_type, False, False, 0)
        val = str(block.get("value", ""))
        if block.get("type") == "textproc" and textproc is not None:
            rules = textproc.normalize_rules(block.get("rules"), strict=False)
            val = textproc.pipeline_summary(rules)
            val_row_label = "处理步骤：" + val
            if block.get("output") == "copy":
                val_row_label += "（只写回剪贴板）"
            elif block.get("output") == "append":
                val_row_label += "（追加到原文末尾）"
        else:
            if len(val) > 72:
                val = val[:69] + "…"
            val_row_label = "内容：" + val
        l_val = Gtk.Label(label=val_row_label)
        l_val.set_halign(Gtk.Align.START)
        l_val.set_line_wrap(True)
        l_val.set_max_width_chars(46)
        l_val.get_style_context().add_class("seq-note")
        info.pack_start(l_val, False, False, 0)
        n_acts = len(block.get("actions") or [])
        l_act = Gtk.Label(label=("右键动作：" + "、".join(
            str(a.get("name") or a.get("value") or "动作") for a in (block.get("actions") or [])))
            if n_acts else "右键动作：无")
        l_act.set_halign(Gtk.Align.START)
        l_act.set_line_wrap(True)
        l_act.set_max_width_chars(46)
        l_act.get_style_context().add_class("seq-note")
        info.pack_start(l_act, False, False, 0)
        card.pack_start(info, True, True, 0)
        box.pack_start(card, False, False, 0)

        target, is_blank = self._resolve_import_target(slot)
        cols = max(1, int(self.cfg.get("columns", 4)))
        row, col = divmod(target, cols)
        pos_text = f"导入位置：第 {row + 1} 行第 {col + 1} 列"
        pos_text += "（当前空白格）" if is_blank else "（追加到网格末尾，导入后可拖动调整）"
        l_pos = Gtk.Label(label=pos_text)
        l_pos.set_halign(Gtk.Align.START)
        l_pos.set_line_wrap(True)
        box.pack_start(l_pos, False, False, 0)

        sc = str(block.get("shortcut") or "").strip()
        if sc:
            for t in self._flat_tiles():
                if isinstance(t, dict) and str(t.get("shortcut") or "").strip() == sc:
                    l_warn = Gtk.Label(label=f"注意：快捷键 {sc} 已被「{t.get('name', '')}」使用，导入后请到编辑块里修改。")
                    l_warn.set_halign(Gtk.Align.START)
                    l_warn.set_line_wrap(True)
                    l_warn.set_max_width_chars(46)
                    l_warn.get_style_context().add_class("seq-note")
                    box.pack_start(l_warn, False, False, 0)
                    break

        if embedded_files:
            names = "、".join(sorted(embedded_files))
            l_files = Gtk.Label(label=f"随附脚本：{names}（导入时自动安装到 ~/.local/bin，无需手动配置）")
            l_files.set_halign(Gtk.Align.START)
            l_files.set_line_wrap(True)
            l_files.set_max_width_chars(46)
            l_files.get_style_context().add_class("seq-note")
            box.pack_start(l_files, False, False, 0)

        if source_path:
            l_src = Gtk.Label(label="来源：" + os.path.basename(source_path))
            l_src.set_halign(Gtk.Align.START)
            l_src.get_style_context().add_class("seq-note")
            box.pack_start(l_src, False, False, 0)

        l_tip = Gtk.Label(label="导入后会成为新的功能块，不会改动原来的块；名称重复时会自动加序号。")
        l_tip.set_halign(Gtk.Align.START)
        l_tip.set_line_wrap(True)
        l_tip.set_max_width_chars(46)
        l_tip.get_style_context().add_class("seq-note")
        box.pack_start(l_tip, False, False, 0)

        dlg.show_all()
        loop = GLib.MainLoop()
        ans = {"resp": None}

        def on_resp(_d, rid):
            ans["resp"] = rid
            loop.quit()

        def on_del(_d, _e):
            ans["resp"] = Gtk.ResponseType.DELETE_EVENT
            loop.quit()
            return True

        dlg.connect("response", on_resp)
        dlg.connect("delete-event", on_del)
        dlg.present()
        loop.run()
        resp = ans["resp"]
        dlg.destroy()
        if resp == Gtk.ResponseType.OK:
            try:
                added = self._insert_imported_block(block, slot=slot, embedded_files=embedded_files)
                if not self.get_visible():
                    self.show_panel()  # 打开文件选择器时面板可能已自动隐藏，导入后重新显示查看新块
                n_files = len(getattr(self, "_last_installed_scripts", []) or [])
                extra = f"（含 {n_files} 个脚本已安装）" if n_files else ""
                self.notify(f"已导入「{added.get('name', '')}」{extra}")
            except Exception as e:
                self.notify(f"导入失败：{e}")

    def _import_block_from_path(self, path, slot=None, preview=True):
        """读取功能块文件：preview=True 弹预览确认；False 直接加入面板。成功返回新块或 None。"""
        try:
            block, files = read_block_package(path)
        except ValueError as e:
            self.notify(f"导入失败：{e}")
            return None
        except Exception:
            self.notify("导入失败：无法读取该文件")
            return None
        if preview:
            self._import_preview_dialog(block, slot=slot, source_path=path, embedded_files=files)
            return None
        try:
            return self._insert_imported_block(block, slot=slot, embedded_files=files)
        except Exception as e:
            self.notify(f"导入失败：{e}")
            return None

    def import_block_choose(self, slot=None):
        """弹出系统文件选择器选择 .onetap.json，再预览确认导入。"""
        zenity = shutil.which("zenity")
        if not zenity:
            self.notify("缺少 zenity，无法弹出文件选择器")
            return
        start_dir = BLOCK_EXPORT_DIR if os.path.isdir(BLOCK_EXPORT_DIR) else os.path.expanduser("~")
        q = queue.Queue()

        def run_chooser():
            try:
                p = subprocess.run(
                    [zenity, "--file-selection", "--title=导入功能块",
                     "--file-filter=OneTap 功能块 (*.onetap.json *.json) | *.onetap.json *.json",
                     "--file-filter=所有文件 | *",
                     f"--filename={start_dir}/"],
                    capture_output=True, text=True, timeout=180)
                q.put(("ok", p.stdout.strip()) if p.returncode == 0 and p.stdout.strip()
                      else ("cancel",))
            except Exception as e:
                q.put(("err", str(e)))

        threading.Thread(target=run_chooser, daemon=True).start()

        def poll():
            try:
                res = q.get_nowait()
            except queue.Empty:
                return True
            if res[0] == "ok":
                self._import_block_from_path(res[1], slot=slot, preview=True)
            elif res[0] == "err":
                self.notify(f"导入失败：{res[1]}")
            return False

        GLib.timeout_add(80, poll)

    def _setup_block_dnd(self):
        """把面板及其子控件注册为文件拖放目标：从文件管理器拖入 .onetap.json 即直接导入。"""
        try:
            targets = [Gtk.TargetEntry.new("text/uri-list", 0, 0)]
        except Exception:
            return False

        def bind(w):
            if w is None:
                return
            try:
                w.drag_dest_set(Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY)
                if not getattr(w, "_onetap_dnd_bound", False):
                    w.connect("drag-data-received", self._on_block_drag_received)
                    w._onetap_dnd_bound = True
            except Exception:
                pass

        bind(self)
        bind(getattr(self, "scrolled", None))
        grid = getattr(self, "_grid", None)
        if grid is not None:
            for ch in grid.get_children():
                bind(ch)  # 块按钮与空白格各自注册，拖到块上/空白格上都能被接收
        return False  # 供 GLib.idle_add 只执行一次

    def _on_block_drag_received(self, widget, context, x, y, selection, info, timestamp):
        """拖放落点：落在空白格则放到该格，否则追加到末尾；可一次拖入多个块文件。"""
        try:
            uris = selection.get_uris() or []
        except Exception:
            uris = []
        try:
            context.finish(True, False, timestamp)
        except Exception:
            pass
        drop_slot = None
        try:
            gw = widget.get_window()
            if gw is not None and getattr(self, "_grid", None) is not None:
                _w, ox, oy = gw.get_origin()
                drop_slot = self._cell_at_root_point(ox + x, oy + y)
        except Exception:
            drop_slot = None
        imported, errors = [], []
        first = True
        for uri in uris:
            if not isinstance(uri, str) or not uri.startswith("file://"):
                continue
            path = urllib.parse.unquote(urllib.parse.urlparse(uri).path)
            if not path or not os.path.isfile(path):
                continue
            slot = drop_slot if first else None
            first = False
            try:
                block, files = read_block_package(path)
                added = self._insert_imported_block(block, slot=slot, embedded_files=files)
                imported.append(str(added.get("name", "")))
            except ValueError as e:
                errors.append(f"{os.path.basename(path)}：{e}")
            except Exception as e:
                errors.append(f"{os.path.basename(path)}：{e}")
        if imported:
            msg = f"已导入 {len(imported)} 个功能块：" + "、".join(imported)
            self.notify(msg[:100])
        elif errors:
            self.notify(("导入失败：" + errors[0])[:100])
        elif uris:
            self.notify("导入失败：请拖入 .onetap.json 功能块文件")
        return True

    # ---------------- 块编辑 ----------------

    def add_tile(self, slot=None):
        self._tile_dialog(None, slot=slot)

    def edit_tile(self, tile):
        self._tile_dialog(tile)

    def delete_tile(self, tile):
        for group in self.cfg["groups"]:
            if tile in group.get("tiles", []):
                group["tiles"].remove(tile)
                break
        save_config(self.cfg)
        self.render()
        self.reload_hotkeys()

    MODIFIER_KEYNAMES = {
        "Control_L", "Control_R", "Alt_L", "Alt_R", "Shift_L", "Shift_R",
        "Super_L", "Super_R", "Meta_L", "Meta_R", "Hyper_L", "Hyper_R",
        "Caps_Lock", "Num_Lock", "ISO_Level3_Shift",
    }

    def _shortcut_row(self, dlg, box, label_text, initial, placeholder="例如 Ctrl+Alt+Z"):
        """快捷键输入行：可手动填写，也可点「录制」后直接按下组合键。"""
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.pack_start(Gtk.Label(label=label_text, width_chars=6), False, False, 0)
        entry = Gtk.Entry(text=initial or "")
        entry.set_placeholder_text(placeholder)
        row.pack_start(entry, True, True, 0)
        rec = Gtk.Button(label="录制")
        row.pack_start(rec, False, False, 0)
        box.pack_start(row, False, False, 0)

        state = {"active": False}

        def start_rec(_b):
            state["active"] = True
            rec.set_label("请按键…")
            entry.grab_focus()

        rec.connect("clicked", start_rec)

        def on_key(_w, event):
            if not state["active"]:
                return False
            kname = Gdk.keyval_name(event.keyval) or ""
            if kname in self.MODIFIER_KEYNAMES:
                return True
            state["active"] = False
            rec.set_label("录制")
            if kname == "Escape":
                return True  # Esc 取消录制
            mods = []
            m = event.state
            if m & Gdk.ModifierType.CONTROL_MASK:
                mods.append("Ctrl")
            if m & Gdk.ModifierType.MOD1_MASK:
                mods.append("Alt")
            if m & (Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.MOD4_MASK):
                mods.append("Super")
            if m & Gdk.ModifierType.SHIFT_MASK:
                mods.append("Shift")
            key = hotkeys.format_keyval_name(kname) if hotkeys else kname
            entry.set_text("+".join(mods + [key]))
            return True

        dlg.connect("key-press-event", on_key)
        return entry

    def _keys_editor(self, dlg, box, initial_value, on_toggle=None):
        """步骤流按键编辑器：
        每步一张卡片（类型徽章 + 键帽 + 等待），点「＋ 添加按键」展开内嵌选择器，
        按分类展示按键（一次只显示一类，不铺满），支持组合键拼装、文本串与真实按键录制；
        点「＋ 延时」可插入纯延时步骤（不发送按键），用于截图前先等几秒等场景。"""
        frame = Gtk.Frame(label="按键序列（按顺序执行）")
        frame.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        inner.set_border_width(8)
        frame.add(inner)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(96)
        scroller.set_max_content_height(160)
        steps_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroller.add(steps_box)
        inner.pack_start(scroller, False, False, 0)

        base_delay_ms = int(self.cfg.get("key_delay", 70))
        delay_unit = {"v": "s"}  # 每个按键后的等待单位：s（秒）/ ms（毫秒）
        MOD_SET = {"ctrl", "shift", "alt", "super"}
        CAP_ALIAS = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "super": "Win",
                     "Return": "Enter", "Escape": "Esc", "space": "Space",
                     "BackSpace": "Bksp", "Prior": "PgUp", "Next": "PgDn"}
        KIND_LABEL = {"key": "单键", "combo": "组合", "text": "文本", "wait": "延时"}

        def configure_spin(spin, ms, unit):
            """按当前单位配置 SpinButton 范围/精度并写入换算后的数值。"""
            adj = spin.get_adjustment()
            ms = max(0, int(round(ms)))
            if unit == "ms":
                adj.configure(float(ms), 0, 60000, 10, 100, 0)
                spin.set_digits(0)
                spin.set_width_chars(6)
                spin.set_value(ms)
            else:
                adj.configure(ms / 1000.0, 0.0, 60.0, 0.01, 0.1, 0)
                spin.set_digits(2)
                spin.set_width_chars(5)
                spin.set_value(ms / 1000.0)

        def spin_ms(row):
            """读取某一步当前等待毫秒数。"""
            if not row._spin:
                return 0
            return int(round(row._spin.get_value() * 1000)) if delay_unit["v"] == "s" \
                else int(round(row._spin.get_value()))

        def detect_kind(spec, explicit=None):
            if explicit in ("text", "wait"):
                return explicit
            if spec.startswith("text:"):
                return "text"
            return "combo" if "+" in spec else "key"

        def renumber():
            for i, row in enumerate(steps_box.get_children(), 1):
                row._num.set_label(f"{i}.")

        def move(row, delta):
            children = steps_box.get_children()
            i = children.index(row)
            j = i + delta
            if 0 <= j < len(children):
                steps_box.reorder_child(row, j)
                renumber()

        def remove(row):
            steps_box.remove(row)
            renumber()

        def add_step(spec, delay_ms=None, kind=None):
            """添加一个按键/文本步骤：spec 为 xdotool 键名/组合或 text:<内容>。"""
            k = detect_kind(spec, kind)
            ms = base_delay_ms if delay_ms is None else delay_ms

            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            num = Gtk.Label(label="", width_chars=2)
            num.get_style_context().add_class("seq-num")
            row._num = num
            row.pack_start(num, False, False, 0)

            badge = Gtk.Label(label=KIND_LABEL[k])
            badge.get_style_context().add_class("seq-badge")
            badge.set_size_request(30, -1)
            row.pack_start(badge, False, False, 0)

            # 键帽 / 内容展示（延时步骤无键帽，纯等待）
            caps = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
            caps.get_style_context().add_class("seq-caps")
            if k == "wait":
                pass
            elif k == "text":
                chip = Gtk.Label(label=spec[5:] if spec.startswith("text:") else spec)
                chip.get_style_context().add_class("seq-chip")
                chip.set_ellipsize(3)
                chip.set_max_width_chars(22)
                caps.pack_start(chip, False, False, 0)
            else:
                parts = [p for p in spec.split("+") if p]
                if not parts:
                    parts = ["?"]
                for idx, part in enumerate(parts):
                    if idx:
                        plus = Gtk.Label(label="+")
                        plus.get_style_context().add_class("seq-plus")
                        caps.pack_start(plus, False, False, 0)
                    cap = Gtk.Label(label=CAP_ALIAS.get(part, part))
                    cap.get_style_context().add_class("seq-cap-mod" if part in MOD_SET else "seq-cap")
                    caps.pack_start(cap, False, False, 0)
            row.pack_start(caps, True, True, 0)

            row.pack_start(Gtk.Label(label="等待" if k == "wait" else "等"), False, False, 0)
            spin = Gtk.SpinButton.new_with_range(0.0, 10.0, 0.01)
            configure_spin(spin, ms, delay_unit["v"])
            row.pack_start(spin, False, False, 0)
            unit_lbl = Gtk.Label(label="毫秒" if delay_unit["v"] == "ms" else "秒")
            row.pack_start(unit_lbl, False, False, 0)

            for label, tip_txt, fn in (
                ("↑", "上移", lambda _b: move(row, -1)),
                ("↓", "下移", lambda _b: move(row, 1)),
                ("×", "删除此步", lambda _b: remove(row)),
            ):
                btn = Gtk.Button(label=label)
                btn.set_relief(Gtk.ReliefStyle.NONE)
                btn.set_tooltip_text(tip_txt)
                btn.connect("clicked", fn)
                row.pack_start(btn, False, False, 0)

            row._spec = spec
            row._kind = k
            row._spin = spin
            row._unit_lbl = unit_lbl
            steps_box.pack_start(row, False, False, 0)
            row.show_all()
            renumber()
            return row

        for step in parse_key_steps(initial_value or "", base_delay_ms):
            if step["kind"] == "text":
                add_step("text:" + step["key"], step["delay"], "text")
            elif step["kind"] == "wait":
                add_step("", step["delay"], "wait")
            else:
                add_step(step["key"], step["delay"], "key")

        # 底部操作条：添加按键 / 加延时 / 录制真实按键 / 清空 / 等待单位切换
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        add_btn = Gtk.Button(label="＋ 添加按键")
        add_btn.get_style_context().add_class("seq-add-btn")
        bar.pack_start(add_btn, False, False, 0)
        wait_btn = Gtk.Button(label="＋ 延时")
        wait_btn.set_tooltip_text("插入一段纯等待（不发送按键），可放在序列任意位置，如截图前先等几秒")
        wait_btn.connect("clicked", lambda _b: add_step("", 2000, "wait"))
        bar.pack_start(wait_btn, False, False, 0)
        rec = Gtk.Button(label="● 录制真实按键")
        rec.set_tooltip_text("点此后按下真实按键/组合键，自动加入序列")
        bar.pack_start(rec, False, False, 0)
        clear = Gtk.Button(label="清空序列")
        clear.connect("clicked", lambda _b: [steps_box.remove(r) for r in steps_box.get_children()])
        bar.pack_start(clear, False, False, 0)
        unit_btn = Gtk.Button(label="单位：秒")
        unit_btn.set_tooltip_text("切换每个按键后等待的单位，切换时自动换算数值")
        bar.pack_end(unit_btn, False, False, 0)

        def toggle_unit(_b):
            old = delay_unit["v"]
            new = "ms" if old == "s" else "s"
            for row in steps_box.get_children():
                if not row._spin:
                    continue
                ms = spin_ms(row)
                configure_spin(row._spin, ms, new)
                row._unit_lbl.set_label("毫秒" if new == "ms" else "秒")
            delay_unit["v"] = new
            unit_btn.set_label("单位：毫秒" if new == "ms" else "单位：秒")

        unit_btn.connect("clicked", toggle_unit)
        inner.pack_start(bar, False, False, 0)

        # ---- 内嵌「添加按键」选择器（非模态，避免嵌套模态引发桌面重置）----
        chooser = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        chooser.set_no_show_all(True)
        chooser.hide()

        mode_tabs = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        mode_state = {"cur": "single"}
        mode_btns = {}
        for mid, mlabel in (("single", "单个按键"), ("combo", "组合键"),
                            ("text", "文本串")):
            b = Gtk.Button(label=mlabel)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.connect("clicked", lambda _b, m=mid: apply_mode(m))
            mode_btns[mid] = b
            mode_tabs.pack_start(b, True, True, 0)
        chooser.pack_start(mode_tabs, False, False, 0)

        # 单个按键 / 组合键 共用：搜索 + 分类胶囊 + 键网格
        pane_keys = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        e_search = Gtk.Entry()
        e_search.set_placeholder_text("搜索按键，如 Print / F12 / Ctrl / 音量 / 静音 …")
        pane_keys.pack_start(e_search, False, False, 0)

        cat_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        cat_state = {"cur": "常用"}
        cat_btns = {}
        for cat in KEY_CATEGORIES:
            b = Gtk.Button(label=cat)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.connect("clicked", lambda _b, c=cat: pick_category(c))
            cat_btns[cat] = b
            cat_box.pack_start(b, False, False, 0)
        pane_keys.pack_start(cat_box, False, False, 0)

        scroller_c = Gtk.ScrolledWindow()
        scroller_c.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller_c.set_min_content_height(118)
        scroller_c.set_max_content_height(200)
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_valign(Gtk.Align.START)
        flow.set_min_children_per_line(4)
        flow.set_max_children_per_line(7)
        flow.set_row_spacing(4)
        flow.set_column_spacing(4)
        scroller_c.add(flow)
        pane_keys.pack_start(scroller_c, False, False, 0)

        # 组合键专用：修饰键勾选 + 主键预览 + 加入
        combo_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        combo_row.pack_start(Gtk.Label(label="按住"), False, False, 0)
        mod_chks = {}
        for mlabel, mspec in KEY_MODIFIERS:
            c = Gtk.CheckButton(label=mlabel)
            combo_row.pack_start(c, False, False, 0)
            mod_chks[mspec] = c
        combo_row.pack_start(Gtk.Label(label="再按"), False, False, 0)
        combo_preview = Gtk.Label(label="（点上方主键）")
        combo_preview.get_style_context().add_class("seq-preview")
        combo_row.pack_start(combo_preview, True, True, 0)
        combo_add = Gtk.Button(label="加入序列")
        combo_add.set_sensitive(False)
        combo_row.pack_start(combo_add, False, False, 0)
        pane_keys.pack_start(combo_row, False, False, 0)
        primary = {"spec": ""}

        chooser.pack_start(pane_keys, False, False, 0)

        # 文本串专用
        pane_text = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        e_text = Gtk.Entry()
        e_text.set_placeholder_text("要输入的文字（如 ## 标题、代码片段）")
        pane_text.pack_start(e_text, True, True, 0)
        text_add = Gtk.Button(label="加入序列")
        text_add.connect("clicked", lambda _b: (
            add_step("text:" + e_text.get_text()) if e_text.get_text() else None))
        pane_text.pack_start(text_add, False, False, 0)
        chooser.pack_start(pane_text, False, False, 0)
        inner.pack_start(chooser, False, False, 0)

        note = Gtk.Label(label="Fn 为硬件层修饰键，X11/xdotool 无法合成，故不作为可发送按键；"
                               "Print 等系统占用键请从分类点选，勿用录制。")
        note.set_halign(Gtk.Align.START)
        note.set_line_wrap(True)
        note.get_style_context().add_class("seq-note")
        inner.pack_start(note, False, False, 0)

        def apply_mode(mid):
            mode_state["cur"] = mid
            for k, b in mode_btns.items():
                ctx = b.get_style_context()
                ctx.remove_class("seq-mode-on")
                if k == mid:
                    ctx.add_class("seq-mode-on")
            pane_keys.set_visible(mid in ("single", "combo"))
            pane_text.set_visible(mid == "text")
            combo_row.set_visible(mid == "combo")
            if mid in ("single", "combo"):
                rebuild_keys()
                if on_toggle:
                    on_toggle(True)

        def pick_category(cat):
            cat_state["cur"] = cat
            e_search.set_text("")
            rebuild_keys()

        def update_combo_preview():
            mods = [m for m, c in mod_chks.items() if c.get_active()]
            spec = "+".join(mods + ([primary["spec"]] if primary["spec"] else []))
            combo_preview.set_label(spec or "（勾选修饰键并点选主键）")
            combo_add.set_sensitive(bool(spec))

        def rebuild_keys():
            for c in list(flow.get_children()):
                flow.remove(c)
            for cat, b in cat_btns.items():
                ctx = b.get_style_context()
                ctx.remove_class("seq-cat-on")
                if cat == cat_state["cur"] and not e_search.get_text().strip():
                    ctx.add_class("seq-cat-on")
            q = e_search.get_text().strip().lower()
            if q:
                items = [it for _c, its in KEY_LIBRARY for it in its
                         if q in it[0].lower() or q in it[1].lower()]
            else:
                items = dict(KEY_LIBRARY).get(cat_state["cur"], [])
            for _lbl, spec in items:
                b = Gtk.Button(label=_lbl)
                b.set_valign(Gtk.Align.START)
                b.set_tooltip_text(f"{_lbl}  →  {spec}")
                def picked(_b, s=spec):
                    if mode_state["cur"] == "combo":
                        if s in mod_chks:
                            mod_chks[s].set_active(not mod_chks[s].get_active())
                        else:
                            primary["spec"] = s
                        update_combo_preview()
                    else:
                        add_step(s)
                b.connect("clicked", picked)
                flow.add(b)
                ch = b.get_parent()
                if ch:
                    ch.set_valign(Gtk.Align.START)
            # no_show_all=True 的 chooser 下，新建按钮须临时放开 flow 自身才能显示
            flow.set_no_show_all(False)
            flow.show_all()
            flow.set_no_show_all(True)

        combo_add.connect("clicked", lambda _b: (
            add_step("+".join([m for m, c in mod_chks.items() if c.get_active()]
                              + ([primary["spec"]] if primary["spec"] else []))),
            primary.update({"spec": ""}),
            [c.set_active(False) for c in mod_chks.values()],
            update_combo_preview()))
        for c in mod_chks.values():
            c.connect("toggled", lambda _c: update_combo_preview())
        e_search.connect("changed", lambda _e: rebuild_keys())

        def toggle_chooser(_b):
            if chooser.get_visible():
                chooser.hide()
                add_btn.set_label("＋ 添加按键")
                if on_toggle:
                    on_toggle(False)
            else:
                apply_mode("single")
                chooser.set_no_show_all(False)
                chooser.show_all()
                chooser.set_no_show_all(True)
                apply_mode("single")
                add_btn.set_label("收起添加面板")
                def _scroll_to_keys():
                    adj = outer_scroller.get_vadjustment()
                    adj.set_value(max(0, adj.get_upper() - adj.get_page_size()))
                    return False
                GLib.idle_add(_scroll_to_keys)

        add_btn.connect("clicked", toggle_chooser)
        outer_scroller = dlg.get_content_area().get_children()[0]

        rec_state = {"active": False}

        def start_rec(_b):
            rec_state["active"] = True
            rec.set_label("请按键…（Esc 取消）")
            rec.grab_focus()

        rec.connect("clicked", start_rec)

        def on_key(_w, event):
            if not rec_state["active"]:
                return False
            kname = Gdk.keyval_name(event.keyval) or ""
            if kname in self.MODIFIER_KEYNAMES:
                return True
            rec_state["active"] = False
            rec.set_label("● 录制真实按键")
            if kname == "Escape":
                return True
            mods = []
            m = event.state
            if m & Gdk.ModifierType.CONTROL_MASK:
                mods.append("ctrl")
            if m & Gdk.ModifierType.MOD1_MASK:
                mods.append("alt")
            if m & (Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.MOD4_MASK):
                mods.append("super")
            if m & Gdk.ModifierType.SHIFT_MASK:
                mods.append("shift")
            key = hotkeys.format_keyval_name(kname) if hotkeys else kname
            add_step("+".join(mods + [key]))
            return True

        dlg.connect("key-press-event", on_key)
        box.pack_start(frame, False, False, 0)

        def get_value():
            steps = []
            for row in steps_box.get_children():
                spec = row._spec
                kind = row._kind
                delay = spin_ms(row)
                if kind == "text":
                    steps.append({"key": spec[5:], "delay": delay, "kind": "text"})
                elif kind == "wait":
                    steps.append({"key": "", "delay": delay, "kind": "wait"})
                else:
                    steps.append({"key": spec, "delay": delay, "kind": "key"})
            return format_key_steps(steps, base_delay_ms)

        return frame, get_value

    def _bind_program_pickers(self, dlg, entry, btn_browse, btn_pick, pause=None):
        """给任意编辑窗的内容框绑定「浏览程序…」「拾取窗口…」，与主编辑窗完全同源。

        zenity / 窗口拾取期间隐藏并解除该窗模态，避免与窗口管理器抢焦点导致桌面重置。
        """
        def set_pause(busy):
            if pause:
                pause(busy)
            if busy:
                dlg.set_modal(False)
                dlg.hide()
            else:
                dlg.show()
                dlg.set_modal(True)
                dlg.present()

        def quote_path(path):
            return shlex.quote(path) if any(
                ch in path for ch in " \t'\"\\$`;&|()<>!*?[]") else path

        def on_browse(_b):
            zenity = shutil.which("zenity")
            if not zenity:
                self.notify("缺少 zenity，无法弹出文件选择器")
                return
            set_pause(True)
            btn_browse.set_label("选择中…")
            start_dir = next((c for c in ("/usr/bin", "/usr/local/bin",
                                          os.path.expanduser("~/.local/bin"))
                              if os.path.isdir(c)), os.path.expanduser("~"))
            q = queue.Queue()

            def run_chooser():
                try:
                    p = subprocess.run(
                        [zenity, "--file-selection", "--title=选择本机程序",
                         f"--filename={start_dir}/"],
                        capture_output=True, text=True, timeout=90)
                    q.put(("ok", p.stdout.strip()) if p.returncode == 0 and p.stdout.strip()
                          else ("cancel",))
                except Exception as e:
                    q.put(("none", f"文件选择器启动失败：{e}"))

            threading.Thread(target=run_chooser, daemon=True).start()

            def poll():
                try:
                    result = q.get_nowait()
                except queue.Empty:
                    return True
                set_pause(False)
                btn_browse.set_label("浏览程序…")
                if result[0] == "ok":
                    entry.set_text(quote_path(result[1]))
                elif result[0] == "none" and quiet_notify:
                    quiet_notify(result[1], 2200,
                                 style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll)

        pick_state = {"stop": None}

        def on_pick(_b):
            if pick_state.get("stop"):
                return
            set_pause(True)
            btn_pick.set_label("拾取中…（点面板取消）")
            if quiet_notify:
                quiet_notify("请点一下桌面上已打开的程序窗口，自动填入启动命令（点 OneTap 面板取消）",
                             3200, style=self.cfg.get("notify_style", DEFAULT_STYLE))
            q = queue.Queue()
            stop = threading.Event()
            pick_state["stop"] = stop
            exclude = []
            get_win = getattr(self, "get_window", lambda: None)
            for w in (get_win(), dlg.get_window()):
                if w:
                    exclude.append(w.get_xid())
            threading.Thread(target=pick_window_command,
                             args=(q, stop, tuple(exclude)), daemon=True).start()

            def poll():
                if stop.is_set():
                    pick_state["stop"] = None
                    set_pause(False)
                    btn_pick.set_label("拾取窗口…")
                    return False
                try:
                    result = q.get_nowait()
                except queue.Empty:
                    return True
                pick_state["stop"] = None
                set_pause(False)
                btn_pick.set_label("拾取窗口…")
                if result[0] == "ok":
                    entry.set_text(result[1])
                elif result[0] == "none" and result[1] != "拾取超时，已取消" and quiet_notify:
                    quiet_notify(result[1], 2200,
                                 style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll)

        btn_browse.connect("clicked", on_browse)
        btn_pick.connect("clicked", on_pick)

    def _bind_html_picker(self, dlg, entry, btn_html, pause=None):
        """给网址框绑定「…」选本地 .html/.htm，转 file:// 网址；与主编辑窗同源。"""
        def set_pause(busy):
            if pause:
                pause(busy)
            if busy:
                dlg.set_modal(False)
                dlg.hide()
            else:
                dlg.show()
                dlg.set_modal(True)
                dlg.present()

        def on_html(_b):
            zenity = shutil.which("zenity")
            if not zenity:
                self.notify("缺少 zenity，无法弹出文件选择器")
                return
            set_pause(True)
            btn_html.set_label("选择中…")
            q = queue.Queue()

            def run_chooser():
                try:
                    p = subprocess.run(
                        [zenity, "--file-selection", "--title=选择本地网页文件",
                         "--file-filter=HTML 网页 | *.html *.htm",
                         f"--filename={os.path.expanduser('~')}/"],
                        capture_output=True, text=True, timeout=90)
                    q.put(("ok", p.stdout.strip()) if p.returncode == 0 and p.stdout.strip()
                          else ("cancel",))
                except Exception as e:
                    q.put(("none", f"文件选择器启动失败：{e}"))

            threading.Thread(target=run_chooser, daemon=True).start()

            def poll():
                try:
                    result = q.get_nowait()
                except queue.Empty:
                    return True
                set_pause(False)
                btn_html.set_label("…")
                if result[0] == "ok":
                    entry.set_text("file://" + urllib.parse.quote(
                        os.path.abspath(result[1]), safe="/"))
                elif result[0] == "none" and quiet_notify:
                    quiet_notify(result[1], 2200,
                                 style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll)

        btn_html.connect("clicked", on_html)

    def _actions_editor(self, box, initial_actions, parent=None, pause_palette=None,
                        primary_tile=None):
        """通用右键扩展动作编辑器：主区一行一条动作概览，详细编辑走独立大弹窗。

        点「＋ 添加动作」或某条的铅笔图标会弹出动作编辑窗，集中填写
        菜单名称 / 类型 / 内容 / 参数列表（文字 / 数字秒数 / 下拉 / 开关 / 说明描述），
        确定后回填成一行概览；行尾提供 编辑图标 / ↑ / ↓ / ×。
        编辑窗打开前先隐藏并解除父窗模态，且用回调回填而非嵌套 MainLoop，
        避免双层模态与窗口管理器抢焦点导致桌面重置（与「浏览程序…」同理）。
        """
        ACT_TYPES = [("command", "命令"), ("keys", "按键序列"), ("url", "网址")]
        TYPE_SHORT = {"command": "命令", "keys": "按键序列", "url": "网址"}
        PARAM_KINDS = [("text", "文本文字"), ("number", "数字 / 秒数"),
                       ("select", "下拉选择"), ("toggle", "开关"), ("note", "说明描述")]
        KIND_SHORT = {"text": "文字", "number": "数字", "select": "下拉",
                      "toggle": "开关", "note": "说明"}
        EXTRA_KEYS = ("browser", "window_mode", "sel_mode")

        frame = Gtk.Frame(label="右键扩展动作（可选，右键此块时显示）")
        frame.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        inner.set_border_width(8)
        frame.add(inner)

        acts_scroller = Gtk.ScrolledWindow()
        acts_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        acts_scroller.set_min_content_height(78)
        acts_scroller.set_max_content_height(230)
        acts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        acts_scroller.add(acts_box)
        inner.pack_start(acts_scroller, False, False, 0)

        state = {"acts": []}
        for a in (initial_actions or []):
            if isinstance(a, dict):
                item = {k: a[k] for k in EXTRA_KEYS if k in a and a[k]}
                item["name"] = a.get("name", "")
                item["type"] = a.get("type", "keys")
                item["value"] = a.get("value", "")
                item["params"] = [dict(p) for p in (a.get("params") or []) if isinstance(p, dict)]
                state["acts"].append(item)

        def set_busy(busy):
            """弹二级编辑窗期间隐藏并解除父窗模态，结束后恢复；同时暂停中键呼出。"""
            if pause_palette:
                pause_palette(busy)
            if parent:
                if busy:
                    parent.set_modal(False)
                    parent.hide()
                else:
                    parent.show()
                    parent.set_modal(True)
                    parent.present()

        def open_editor(act, on_done):
            """独立弹窗详细编辑一条动作；确定/取消通过 on_done(result) 回调回填。

            三种类型的编辑区与主编辑窗保持一致：命令可浏览程序/拾取窗口，
            按键序列有完整步骤编辑器，网址可选本地 html/浏览器/打开方式/选中文字；
            另提供「复制主键动作」把左键主动作复制过来再改。
            """
            is_new = act is None
            cur = dict(act) if act else {"name": "", "type": "keys", "value": "", "params": []}
            cur["params"] = [dict(p) for p in (cur.get("params") or []) if isinstance(p, dict)]
            set_busy(True)
            # 不设 transient_for：与已在编辑中的父窗不做父子模态绑定，避免 WM 抢焦点
            dlg = Gtk.Dialog(title="添加右键动作" if is_new else "编辑右键动作", modal=True)
            dlg.set_position(Gtk.WindowPosition.CENTER)
            dlg.add_buttons("取消", Gtk.ResponseType.CANCEL, "确定", Gtk.ResponseType.OK)
            dlg.set_default_size(620, 600)
            dcontent = dlg.get_content_area()
            dcontent.set_border_width(12)
            dscroll = Gtk.ScrolledWindow()
            dscroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            dbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            dbox.set_border_width(4)
            dscroll.add(dbox)
            dcontent.pack_start(dscroll, True, True, 0)

            finished = {"done": False}
            holder = {"get": lambda: ("", {}), "gen": 0}

            def field_row(label, widget, host=None):
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                row.pack_start(Gtk.Label(label=label, width_chars=6), False, False, 0)
                row.pack_start(widget, True, True, 0)
                (host or dbox).pack_start(row, False, False, 0)
                return row

            # 顶部：名称 + 复制主键动作
            top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            top_row.pack_start(Gtk.Label(label="名称", width_chars=6), False, False, 0)
            e_name = Gtk.Entry(text=cur.get("name", ""))
            e_name.set_placeholder_text="显示在右键菜单里的名称，如「延时 3 秒 · 区域截图」"
            top_row.pack_start(e_name, True, True, 0)
            b_copy = Gtk.Button(label="复制主键动作")
            b_copy.set_tooltip_text("把此块左键/主键的名称、类型、内容复制到本条右键动作，再自由编辑")
            b_copy.set_sensitive(isinstance(primary_tile, dict)
                                 and primary_tile.get("type") != "textproc")
            top_row.pack_start(b_copy, False, False, 0)
            dbox.pack_start(top_row, False, False, 0)

            cb_type = Gtk.ComboBoxText()
            for k, lbl in ACT_TYPES:
                cb_type.append(k, lbl)
            cb_type.set_active_id(cur.get("type") if cur.get("type") in dict(ACT_TYPES) else "keys")
            field_row("类型", cb_type)

            content_host = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            dbox.pack_start(content_host, False, False, 0)

            def build_command_panel():
                e_cmd = Gtk.Entry(text=cur.get("value", ""))
                e_cmd.set_placeholder_text("可执行程序路径或命令，可用 {参数名} 引用参数")
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                row.pack_start(Gtk.Label(label="内容", width_chars=6), False, False, 0)
                row.pack_start(e_cmd, True, True, 0)
                b_browse = Gtk.Button(label="浏览程序…")
                b_browse.set_tooltip_text("像文件管理器一样选择本机可执行程序，填入上方内容框")
                b_pick = Gtk.Button(label="拾取窗口…")
                b_pick.set_tooltip_text("点击桌面上已打开的程序窗口，自动填入完整启动命令")
                row.pack_start(b_browse, False, False, 0)
                row.pack_start(b_pick, False, False, 0)
                content_host.pack_start(row, False, False, 0)
                self._bind_program_pickers(dlg, e_cmd, b_browse, b_pick)
                return lambda: (e_cmd.get_text().strip(), {})

            def build_keys_panel(value):
                host = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
                _frame, get_steps = self._keys_editor(dlg, host, value or "", on_toggle=None)
                content_host.pack_start(host, False, False, 0)

                raw_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                raw_row.pack_start(Gtk.Label(label="序列文本"), False, False, 0)
                e_seq = Gtk.Entry(text=value or "")
                e_seq.set_placeholder_text("可直接编辑，支持 {参数名} 占位符")
                raw_row.pack_start(e_seq, True, True, 0)
                b_resync = Gtk.Button(label="从步骤同步")
                b_resync.set_tooltip_text("用上方可视化步骤覆盖此文本（放弃手动改动）")
                raw_row.pack_start(b_resync, False, False, 0)
                content_host.pack_start(raw_row, False, False, 0)

                sync = {"manual": False, "setting": False, "last": get_steps()}
                gen = holder["gen"]

                def do_sync(_b=None):
                    v = get_steps()
                    sync["last"] = v
                    sync["setting"] = True
                    e_seq.set_text(v)
                    sync["setting"] = False
                    sync["manual"] = False

                e_seq.connect("changed", lambda _e: sync.__setitem__(
                    "manual", False if sync["setting"] else True))
                b_resync.connect("clicked", do_sync)

                def poll_sync():
                    if finished["done"] or holder["gen"] != gen:
                        return False
                    if not sync["manual"] and get_steps() != sync["last"]:
                        do_sync()
                    return True

                GLib.timeout_add(250, poll_sync)
                return lambda: (e_seq.get_text().strip(), {})

            def build_url_panel():
                e_url = Gtk.Entry(text=cur.get("value", ""))
                e_url.set_placeholder_text("https://")
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                row.pack_start(Gtk.Label(label="网址", width_chars=6), False, False, 0)
                row.pack_start(e_url, True, True, 0)
                b_html = Gtk.Button(label="…")
                b_html.set_tooltip_text("选择本机 .html / .htm 网页文件，自动填入 file:// 网址")
                row.pack_start(b_html, False, False, 0)
                content_host.pack_start(row, False, False, 0)
                self._bind_html_picker(dlg, e_url, b_html)

                cb_brow = Gtk.ComboBoxText()
                cb_brow.append("default", "(系统默认浏览器)")
                for cmd, name in installed_browsers():
                    cb_brow.append(cmd, name)
                cb_brow.set_active_id(cur.get("browser") or "default")
                if cb_brow.get_active() < 0:
                    cb_brow.set_active(0)
                field_row("浏览器", cb_brow, content_host)

                cb_win = Gtk.ComboBoxText()
                cb_win.append("normal", "普通窗口（标签页）")
                cb_win.append("app", "APP 窗口（无地址栏，像独立应用）")
                cb_win.set_active_id(cur.get("window_mode") or "normal")
                if cb_win.get_active() < 0:
                    cb_win.set_active(0)
                field_row("打开方式", cb_win, content_host)

                cb_sel = Gtk.ComboBoxText()
                cb_sel.append("none", "不使用")
                cb_sel.append("append", "追加到网址末尾")
                cb_sel.append("template", "替换网址中的 {selection}")
                cb_sel.set_active_id(cur.get("sel_mode") or "none")
                if cb_sel.get_active() < 0:
                    cb_sel.set_active(0)
                field_row("选中文字", cb_sel, content_host)

                u_note = Gtk.Label(
                    label="选中文字可先在其他程序选中再点此块；如网址填 "
                          "https://www.bing.com/search?q= 并选「追加到网址末尾」，"
                          "或填 https://www.bing.com/search?q={selection} 并选「替换占位符」。")
                u_note.set_halign(Gtk.Align.START)
                u_note.set_line_wrap(True)
                u_note.get_style_context().add_class("seq-note")
                content_host.pack_start(u_note, False, False, 0)

                def get_url():
                    return (normalize_url(e_url.get_text()), {
                        "browser": cb_brow.get_active_id() or "default",
                        "window_mode": cb_win.get_active_id() or "normal",
                        "sel_mode": cb_sel.get_active_id() or "none",
                    })
                return get_url

            def capture_content():
                val, extras = holder["get"]()
                cur["value"] = val
                for k in EXTRA_KEYS:
                    if k in extras:
                        cur[k] = extras[k]

            def rebuild_content(capture_first=True):
                if capture_first:
                    capture_content()
                for ch in content_host.get_children():
                    content_host.remove(ch)
                holder["gen"] += 1
                atype = cb_type.get_active_id() or "keys"
                if atype == "keys":
                    holder["get"] = build_keys_panel(cur.get("value", ""))
                elif atype == "url":
                    holder["get"] = build_url_panel()
                else:
                    holder["get"] = build_command_panel()
                content_host.show_all()

            suppress = {"v": False}

            def on_type_changed(_c):
                if not suppress["v"]:
                    rebuild_content()

            cb_type.connect("changed", on_type_changed)

            def copy_primary(_b):
                if not isinstance(primary_tile, dict):
                    return
                capture_content()
                cur["name"] = primary_tile.get("name", "")
                cur["type"] = primary_tile.get("type", "command")
                cur["value"] = primary_tile.get("value", "")
                for k in EXTRA_KEYS:
                    if k in primary_tile:
                        cur[k] = primary_tile[k]
                e_name.set_text(cur["name"])
                suppress["v"] = True
                cb_type.set_active_id(cur["type"])
                suppress["v"] = False
                rebuild_content(capture_first=False)

            b_copy.connect("clicked", copy_primary)
            rebuild_content(capture_first=False)

            pframe = Gtk.Frame(label="参数（执行时弹窗输入，可留空）")
            pframe.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
            pinner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            pinner.set_border_width(8)
            pframe.add(pinner)
            plist = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            pinner.pack_start(plist, False, False, 0)
            dbox.pack_start(pframe, False, False, 0)

            def add_param_row(p=None):
                p = p or {}
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                e_pn = Gtk.Entry(text=p.get("name", ""))
                e_pn.set_placeholder_text("参数名")
                e_pn.set_width_chars(8)
                row.pack_start(e_pn, False, False, 0)
                row._pname = e_pn

                cb_pk = Gtk.ComboBoxText()
                for k, lbl in PARAM_KINDS:
                    cb_pk.append(k, lbl)
                cb_pk.set_active_id(p.get("kind") if p.get("kind") in dict(PARAM_KINDS) else "text")
                row.pack_start(cb_pk, False, False, 0)
                row._pkind = cb_pk

                raw = p.get("options", "") if cb_pk.get_active_id() == "select" else p.get("default", "")
                e_pd = Gtk.Entry(text=raw)
                e_pd.set_width_chars(12)
                row.pack_start(e_pd, True, True, 0)
                row._pdef = e_pd

                e_ph = Gtk.Entry(text=p.get("hint", ""))
                e_ph.set_placeholder_text("弹窗提示描述")
                e_ph.set_width_chars(16)
                row.pack_start(e_ph, True, True, 0)
                row._phint = e_ph

                b_rm = Gtk.Button(label="×")
                b_rm.set_relief(Gtk.ReliefStyle.NONE)
                b_rm.set_tooltip_text("删除参数")
                b_rm.connect("clicked", lambda _b: plist.remove(row))
                row.pack_start(b_rm, False, False, 0)

                def sync_kind(_c=None):
                    k = cb_pk.get_active_id() or "text"
                    if k == "select":
                        e_pd.set_placeholder_text("选项，逗号分隔")
                        e_pd.set_sensitive(True)
                    elif k == "toggle":
                        e_pd.set_placeholder_text("默认 是 / 否")
                        e_pd.set_sensitive(True)
                    elif k == "note":
                        e_pd.set_placeholder_text("不收集，仅显示提示")
                        e_pd.set_sensitive(False)
                    else:
                        e_pd.set_placeholder_text("默认值")
                        e_pd.set_sensitive(True)
                cb_pk.connect("changed", sync_kind)
                sync_kind()
                plist.pack_start(row, False, False, 0)
                row.show_all()
                return row

            for p in cur.get("params") or []:
                add_param_row(p)

            b_add_p = Gtk.Button(label="＋ 添加参数")
            b_add_p.connect("clicked", lambda _b: add_param_row())
            pinner.pack_start(b_add_p, False, False, 0)

            tip = Gtk.Label(
                label="可点「复制主键动作」把左键动作复制过来再改；三种类型的编辑方式与主编辑窗一致。"
                      "在内容里写 {参数名} 即可在执行时替换为该参数输入值；"
                      "文字参数用于 text: 片段时会自动编码。无参数则点右键直接执行。")
            tip.set_halign(Gtk.Align.START)
            tip.set_line_wrap(True)
            tip.get_style_context().add_class("seq-note")
            dbox.pack_start(tip, False, False, 0)

            dlg.show_all()

            def on_resp(_d, rid):
                if finished["done"]:
                    return
                finished["done"] = True
                result = None
                if rid == Gtk.ResponseType.OK:
                    capture_content()
                    name = e_name.get_text().strip()
                    val = (cur.get("value") or "").strip()
                    atype = cb_type.get_active_id() or "keys"
                    if name and val:
                        result = {k: cur[k] for k in EXTRA_KEYS if k in cur} if atype == "url" else {}
                        result.update({
                            "name": name,
                            "type": atype,
                            "value": val,
                        })
                        params = []
                        for pr in plist.get_children():
                            pname = pr._pname.get_text().strip()
                            kind = pr._pkind.get_active_id() or "text"
                            pdef = pr._pdef.get_text().strip()
                            phint = pr._phint.get_text().strip()
                            if not pname:
                                continue
                            entry = {"name": pname, "kind": kind, "default": "", "options": "", "hint": phint}
                            if kind == "select":
                                entry["options"] = pdef
                            else:
                                entry["default"] = pdef
                            params.append(entry)
                        if params:
                            result["params"] = params
                dlg.destroy()
                set_busy(False)
                on_done(result)

            def on_del(_d, _e):
                if not finished["done"]:
                    dlg.response(Gtk.ResponseType.CANCEL)
                return True

            def on_esc(_d, event):
                if event.keyval == Gdk.KEY_Escape:
                    dlg.response(Gtk.ResponseType.CANCEL)
                    return True
                return False

            dlg.connect("response", on_resp)
            dlg.connect("delete-event", on_del)
            dlg.connect("key-press-event", on_esc)
            dlg.present()

        def redraw():
            for ch in acts_box.get_children():
                acts_box.remove(ch)
            for idx, act in enumerate(state["acts"]):
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                num = Gtk.Label(label=f"{idx + 1}.", width_chars=2)
                num.get_style_context().add_class("seq-num")
                row.pack_start(num, False, False, 0)

                summary = f"{act.get('name') or '未命名'}   ·   {TYPE_SHORT.get(act.get('type'), '命令')}"
                params = act.get("params") or []
                if params:
                    pdesc = "、".join(
                        f"{p.get('name', '参数')}({KIND_SHORT.get(p.get('kind'), '文字')})"
                        for p in params if isinstance(p, dict))
                    summary += f"   ·   参数：{pdesc}"
                lbl = Gtk.Label(label=summary)
                lbl.set_halign(Gtk.Align.START)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.set_tooltip_text(f"{act.get('name', '')}\n内容：{act.get('value', '')}")
                row.pack_start(lbl, True, True, 0)

                # 编辑用带 tooltip 的图标按钮，避免「编辑」汉字挤占行尾空间
                b_edit = Gtk.Button()
                b_edit.set_relief(Gtk.ReliefStyle.NONE)
                b_edit.set_tooltip_text("编辑（弹窗设置名称 / 类型 / 内容 / 参数）")
                theme = Gtk.IconTheme.get_default()
                icon_name = ("document-edit-symbolic" if theme.has_icon("document-edit-symbolic")
                             else "document-edit")
                if theme.has_icon(icon_name):
                    b_edit.add(Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.BUTTON))
                else:
                    b_edit.add(Gtk.Label(label="✎"))
                b_edit.connect("clicked", lambda _b, i=idx: edit_one(i))
                row.pack_start(b_edit, False, False, 0)

                for text, tip, fn in (
                    ("↑", "上移", lambda _b, i=idx: move(i, -1)),
                    ("↓", "下移", lambda _b, i=idx: move(i, 1)),
                    ("×", "删除此动作", lambda _b, i=idx: remove(i)),
                ):
                    b = Gtk.Button(label=text)
                    b.set_relief(Gtk.ReliefStyle.NONE)
                    b.set_tooltip_text(tip)
                    b.connect("clicked", fn)
                    row.pack_start(b, False, False, 0)
                acts_box.pack_start(row, False, False, 0)
            acts_box.show_all()

        def edit_one(idx):
            def done(res):
                if res is not None:
                    state["acts"][idx] = res
                    redraw()
            open_editor(state["acts"][idx], done)

        def move(idx, delta):
            j = idx + delta
            if 0 <= j < len(state["acts"]):
                state["acts"][idx], state["acts"][j] = state["acts"][j], state["acts"][idx]
                redraw()

        def remove(idx):
            state["acts"].pop(idx)
            redraw()

        redraw()

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        b_add = Gtk.Button(label="＋ 添加动作")
        b_add.set_tooltip_text("弹窗新建一条右键动作")
        def on_add(_b):
            def done(res):
                if res is not None:
                    state["acts"].append(res)
                    redraw()
            open_editor(None, done)
        b_add.connect("clicked", on_add)
        bar.pack_start(b_add, False, False, 0)
        inner.pack_start(bar, False, False, 0)

        note = Gtk.Label(
            label="点击「＋ 添加动作」或行尾铅笔图标在弹窗中详细设置名称 / 类型 / 内容 / 参数；"
                  "右键该块时按行序显示动作。")
        note.set_halign(Gtk.Align.START)
        note.set_line_wrap(True)
        note.get_style_context().add_class("seq-note")
        inner.pack_start(note, False, False, 0)

        def get_actions():
            return [dict(a, params=[dict(p) for p in (a.get("params") or [])])
                    for a in state["acts"] if a.get("name") and a.get("value")]

        box.pack_start(frame, False, False, 0)
        return get_actions

    def _textproc_editor(self, box, initial_tile=None):
        """文本处理块编辑区（方案 B + P1：模板 / 条件开关 / 一层如果否则 / 对照表 / 追加输出）。

        返回 (frame, get_state)；get_state() -> {"rules": [...], "output": "paste|append|copy", "keep": bool}。
        """
        if textproc is None:
            frame = Gtk.Frame(label="文本处理")
            frame.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
            lbl = Gtk.Label(label="缺少文本处理模块 onetap_textproc.py，请重新运行 install.sh 更新面板后再使用。")
            lbl.set_line_wrap(True)
            lbl.set_margin_start(8)
            lbl.set_margin_end(8)
            lbl.set_margin_top(8)
            lbl.set_margin_bottom(8)
            frame.add(lbl)
            return frame, lambda: {"rules": [], "output": "paste", "keep": True}

        frame = Gtk.Frame(label="文本处理（按顺序执行：读取选中文字或剪贴板 → 逐条处理 → 写回）")
        frame.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        inner.set_border_width(7)
        frame.add(inner)

        tile = initial_tile if isinstance(initial_tile, dict) else {}
        is_existing = tile.get("type") == "textproc"
        state = {
            "rules": (textproc.normalize_rules(tile.get("rules"), strict=False) if is_existing
                      else [dict(r) for r in textproc.DEFAULT_RULES]),
            "output": (tile.get("output") or "paste") if is_existing else "paste",
            "keep": bool(tile.get("keep", True)) if is_existing else True,
            "src": textproc.SAMPLE_TEXT,
            "building": False,
            "preview_timer": None,
            "last_result": ("", None),
            "cond_open": set(),
            "cond_chips": {},
            "badges": {},
            "row_first": {},
            "focus_id": None,
        }
        if state["output"] not in ("paste", "append", "copy"):
            state["output"] = "paste"

        def build_add_popover(on_preset, on_custom, allow_if=True):
            popover = Gtk.Popover()
            pop_scroll = Gtk.ScrolledWindow()
            pop_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            pop_scroll.set_min_content_width(290)
            pop_scroll.set_max_content_height(380)
            pop_scroll.set_min_content_height(140)
            pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            pop_box.set_border_width(8)
            for grp in textproc.PALETTE_GROUPS:
                gl = Gtk.Label(label=grp["name"])
                gl.set_halign(Gtk.Align.START)
                gl.get_style_context().add_class("tp-title")
                gl.set_margin_top(4)
                pop_box.pack_start(gl, False, False, 0)
                for key in grp["keys"]:
                    p = textproc.PRESETS[key]
                    b = Gtk.Button(label="  " + p["name"])
                    b.set_relief(Gtk.ReliefStyle.NONE)
                    b.set_halign(Gtk.Align.FILL)
                    tip = p.get("desc", "")
                    if p.get("argPh"):
                        tip = (tip + "；" if tip else "") + "加入后可填写参数"
                    b.set_tooltip_text(tip)
                    b.connect("clicked", lambda _b, k=key: (on_preset(k), popover.popdown()))
                    pop_box.pack_start(b, False, False, 0)
            gl = Gtk.Label(label="自定义规则（自己写条件 / 正则）")
            gl.set_halign(Gtk.Align.START)
            gl.get_style_context().add_class("tp-title")
            gl.set_margin_top(8)
            pop_box.pack_start(gl, False, False, 0)
            for tid, tname in textproc.TYPES:
                b = Gtk.Button(label="  " + tname)
                b.set_relief(Gtk.ReliefStyle.NONE)
                b.set_halign(Gtk.Align.FILL)
                b.connect("clicked", lambda _b, t=tid: (on_custom(t), popover.popdown()))
                pop_box.pack_start(b, False, False, 0)
            gl = Gtk.Label(label="P1 新增（模板 / 对照表 / 分支）")
            gl.set_halign(Gtk.Align.START)
            gl.get_style_context().add_class("tp-title")
            gl.set_margin_top(8)
            pop_box.pack_start(gl, False, False, 0)
            for tid, tname in textproc.P1_TYPES:
                if tid == "if" and not allow_if:
                    continue
                b = Gtk.Button(label="  " + tname)
                b.set_relief(Gtk.ReliefStyle.NONE)
                b.set_halign(Gtk.Align.FILL)
                b.connect("clicked", lambda _b, t=tid: (on_custom(t), popover.popdown()))
                pop_box.pack_start(b, False, False, 0)
            pop_scroll.add(pop_box)
            popover.add(pop_scroll)
            pop_box.show_all()
            return popover


        info = Gtk.Label(label="输入：选中文字优先，没有选中则读取剪贴板；输出写回剪贴板，并按下面方式粘贴。"
                               "条件不满足的步骤会自动跳过，步骤右侧徽标显示本次是否执行。")
        info.set_halign(Gtk.Align.START)
        info.set_line_wrap(True)
        info.get_style_context().add_class("tp-note")
        inner.pack_start(info, False, False, 0)

        out_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        out_row.pack_start(Gtk.Label(label="输出", width_chars=4), False, False, 0)
        combo_out = Gtk.ComboBoxText()
        combo_out.append("paste", "直接替换选中的文字（写回剪贴板并粘贴）")
        combo_out.append("append", "追加到选中文字末尾（保留原文，结果另起一行）")
        combo_out.append("copy", "只写回剪贴板，不自动粘贴")
        combo_out.set_active_id(state["output"])
        if combo_out.get_active() < 0:
            combo_out.set_active(0)
        out_row.pack_start(combo_out, True, True, 0)
        inner.pack_start(out_row, False, False, 0)

        chk_keep = Gtk.CheckButton(label="文字没变化时不改剪贴板")
        chk_keep.set_tooltip_text("文字没有变化时既不写剪贴板也不粘贴，保护原内容（默认开启）")
        chk_keep.set_active(state["keep"])
        inner.pack_start(chk_keep, False, False, 0)

        # ---- 添加处理：4 个高频快捷 + 分组下拉 ----
        add_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        quick_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        quick_btns = {}
        for key in textproc.QUICK_KEYS:
            btn = Gtk.Button(label=textproc.PRESETS[key]["name"])
            btn.get_style_context().add_class("tp-chip")
            btn.set_tooltip_text(textproc.PRESETS[key].get("desc", "")
                                 + "（点一下加入配方，再点一下移除）")
            btn.connect("clicked", lambda _b, k=key: on_quick(k))
            quick_btns[key] = btn
            quick_row.pack_start(btn, False, False, 0)
        add_box.pack_start(quick_row, False, False, 0)

        pick_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        lbl_pick = Gtk.Label(label="更多处理")
        lbl_pick.get_style_context().add_class("tp-note")
        pick_row.pack_start(lbl_pick, False, False, 0)
        mb_pick = Gtk.MenuButton(label="＋ 添加处理…")
        mb_pick.set_tooltip_text("按用途分组列出全部预设、自定义规则与 P1 新增（模板 / 对照表 / 分支），选中即加入配方")
        mb_pick.set_popover(build_add_popover(
            lambda k: add_preset(k), lambda t: add_custom(t), allow_if=True))
        pick_row.pack_start(mb_pick, False, False, 0)
        add_box.pack_start(pick_row, False, False, 0)
        inner.pack_start(add_box, False, False, 0)

        # ---- 我的配方 ----
        rf = Gtk.Frame(label="我的配方（按顺序从上到下执行；每步右侧可点「总是」设条件，取消勾选可临时停用）")
        rf.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        rinner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        rinner.set_border_width(6)
        rf.add(rinner)
        recipe_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        rinner.pack_start(recipe_box, False, False, 0)
        inner.pack_start(rf, False, False, 0)

        # ---- 试运行预览 ----
        pf = Gtk.Frame(label="试运行预览（不影响你的剪贴板或选区）")
        pf.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        pinner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        pinner.set_border_width(8)
        pf.add(pinner)

        ptop = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_read = Gtk.Button(label="读取当前选区 / 剪贴板")
        btn_read.set_tooltip_text("把当前选中的文字（没有则读剪贴板）读到这里作为试运行原文")
        ptop.pack_start(btn_read, False, False, 0)
        l_stats = Gtk.Label(label="")
        l_stats.set_halign(Gtk.Align.START)
        l_stats.set_hexpand(True)
        l_stats.get_style_context().add_class("tp-note")
        ptop.pack_start(l_stats, True, True, 0)
        btn_copy = Gtk.Button(label="复制结果到剪贴板")
        btn_copy.set_tooltip_text("把右侧结果写入剪贴板，方便直接粘贴验证")
        ptop.pack_start(btn_copy, False, False, 0)
        pinner.pack_start(ptop, False, False, 0)

        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cols.set_homogeneous(True)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        left_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        l_src = Gtk.Label(label="原文（可编辑，或读取当前选区）")
        l_src.set_halign(Gtk.Align.START)
        l_src.get_style_context().add_class("tp-note")
        left_head.pack_start(l_src, False, False, 0)
        left_head.pack_start(Gtk.Box(), True, True, 0)
        combo_sample = Gtk.ComboBoxText()
        combo_sample.append("", "填入示例…")
        for si, (sname, _stext) in enumerate(textproc.SAMPLES):
            combo_sample.append(str(si), sname)
        combo_sample.set_active_id("")
        combo_sample.set_tooltip_text("把示例原文填进左侧原文框，方便试条件、模板与分支")

        def on_sample_changed(cb):
            sid = cb.get_active_id()
            if not sid:
                return
            text = textproc.SAMPLES[int(sid)][1]
            state["building"] = True
            buf_src.set_text(text)
            state["building"] = False
            state["src"] = text
            cb.set_active_id("")
            update_preview()

        combo_sample.connect("changed", on_sample_changed)
        left_head.pack_start(combo_sample, False, False, 0)
        left.pack_start(left_head, False, False, 0)
        sv_src = Gtk.ScrolledWindow()
        sv_src.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sv_src.set_min_content_height(68)
        sv_src.set_max_content_height(88)
        tv_src = Gtk.TextView()
        tv_src.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv_src.set_monospace(True)
        tv_src.get_style_context().add_class("tp-preview")
        buf_src = tv_src.get_buffer()
        sv_src.add(tv_src)
        left.pack_start(sv_src, True, True, 0)
        cols.pack_start(left, True, True, 0)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        l_out = Gtk.Label(label="结果（实时预览）")
        l_out.set_halign(Gtk.Align.START)
        l_out.get_style_context().add_class("tp-note")
        right.pack_start(l_out, False, False, 0)
        sv_out = Gtk.ScrolledWindow()
        sv_out.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sv_out.set_min_content_height(68)
        sv_out.set_max_content_height(88)
        tv_out = Gtk.TextView()
        tv_out.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv_out.set_monospace(True)
        tv_out.set_editable(False)
        tv_out.set_cursor_visible(False)
        tv_out.get_style_context().add_class("tp-preview")
        buf_out = tv_out.get_buffer()
        sv_out.add(tv_out)
        right.pack_start(sv_out, True, True, 0)
        cols.pack_start(right, True, True, 0)
        pinner.pack_start(cols, False, False, 0)

        l_err = Gtk.Label(label="")
        l_err.set_halign(Gtk.Align.START)
        l_err.set_line_wrap(True)
        l_err.set_max_width_chars(64)
        l_err.set_no_show_all(True)
        l_err.set_visible(False)
        l_err.get_style_context().add_class("tp-err")
        pinner.pack_start(l_err, False, False, 0)
        inner.pack_start(pf, False, False, 0)

        SEP_IDS = [("\n", "nl", "换行分隔"), (" ", "space", "空格分隔"),
                   ("，", "comma", "逗号分隔"), ("", "none", "直接相连")]
        sep_to_id = {v: i for v, i, _l in SEP_IDS}
        id_to_sep = {i: v for v, i, _l in SEP_IDS}

        def note_label(text):
            l = Gtk.Label(label=text)
            l.set_halign(Gtk.Align.START)
            l.get_style_context().add_class("tp-note")
            return l

        def stat_text(t):
            lines = 0 if t == "" else len(re.split(r"\r?\n", t))
            return f"{len(t)} 字符 · {lines} 行"

        BADGE_STYLES = ("tp-st-run", "tp-st-skip", "tp-st-off", "tp-st-err",
                        "tp-st-then", "tp-st-else", "tp-st-untaken")
        TRACE_BADGES = {
            "run": ("执行", "tp-st-run", "条件成立，这一步执行了"),
            "skip": ("条件不满足", "tp-st-skip", "执行条件不成立，这一步被跳过"),
            "off": ("已停用", "tp-st-off", "这一步被取消勾选"),
            "error": ("出错", "tp-st-err", "这一步执行出错"),
            "then": ("走「然后」", "tp-st-then", "如果条件成立，走「然后」分支"),
            "else": ("走「否则」", "tp-st-else", "如果条件不成立，走「否则」分支"),
            "untaken": ("未走", "tp-st-untaken", "本次没有走这个分支"),
        }

        def set_badge(rule, status):
            lbl = state["badges"].get(id(rule))
            if lbl is None:
                return
            ctx = lbl.get_style_context()
            for cls in BADGE_STYLES:
                ctx.remove_class(cls)
            info = TRACE_BADGES.get(status)
            if info:
                lbl.set_label(info[0])
                ctx.add_class(info[1])
                lbl.set_tooltip_text(info[2])
                lbl.set_visible(True)
            else:
                lbl.set_label("")
                lbl.set_tooltip_text(None)
                lbl.set_visible(False)

        def update_badges(rules, trace):
            for i, rule in enumerate(rules):
                entry = trace[i] if i < len(trace) else None
                status = entry.get("status") if isinstance(entry, dict) else None
                set_badge(rule, status)
                if rule.get("t") == "if":
                    for bk in ("then", "else"):
                        subs = rule.get(bk) or []
                        if status in ("then", "else"):
                            if bk == status:
                                update_badges(subs, entry.get(bk + "_trace") or [])
                            else:
                                for sub in subs:
                                    set_badge(sub, "untaken")
                        else:
                            for sub in subs:
                                set_badge(sub, None)

        def exec_count(rules, trace):
            done = 0
            for i in range(min(len(rules), len(trace))):
                e = trace[i]
                if isinstance(e, dict) and e.get("status") in ("run", "then", "else"):
                    done += 1
            return done, len(rules)

        def update_preview():
            src = state["src"]
            res = textproc.apply_pipeline(src, state["rules"])
            err = res.get("error")
            out = res.get("text", "")
            trace = res.get("trace") or []
            state["last_result"] = (out, err)
            update_badges(state["rules"], trace)
            buf_out.set_text("" if err else out)
            if err:
                l_out.set_label("结果（实时预览）")
                l_stats.set_label("原文 " + stat_text(src))
                l_err.set_label("⚠ " + err)
                l_err.set_visible(True)
                btn_copy.set_sensitive(False)
            else:
                note = " · 无变化" if out == src else ""
                done, total = exec_count(state["rules"], trace)
                l_out.set_label("结果（实时预览）" + (f" · 执行 {done}/{total} 步" if total else ""))
                l_stats.set_label(f"原文 {stat_text(src)} → 结果 {stat_text(out)}{note}")
                l_err.set_label("")
                l_err.set_visible(False)
                btn_copy.set_sensitive(True)

        def preview_tick():
            state["preview_timer"] = None
            update_preview()
            return False

        def schedule_preview(*_args):
            if state["preview_timer"]:
                try:
                    GLib.source_remove(state["preview_timer"])
                except Exception:
                    pass
            state["preview_timer"] = GLib.timeout_add(140, preview_tick)

        def refresh_quicks():
            for key, btn in quick_btns.items():
                active = any(isinstance(r.get("key"), str) and r.get("key") == key
                             for r in state["rules"])
                btn.set_label(("✓ " if active else "") + textproc.PRESETS[key]["name"])
                ctx = btn.get_style_context()
                if active:
                    ctx.add_class("tp-chip-on")
                else:
                    ctx.remove_class("tp-chip-on")

        def make_entry(text, placeholder, on_change, track=None):
            e = Gtk.Entry(text=str(text or ""))
            e.set_placeholder_text(placeholder)
            e.connect("changed", lambda w: on_change(w.get_text()))
            if track is not None:
                track.append(e)
            return e

        def make_check(label, active, on_toggle):
            c = Gtk.CheckButton(label=label)
            c.set_active(bool(active))
            c.connect("toggled", lambda w: on_toggle(w.get_active()))
            return c

        def build_cond_editor(rule, is_if, track=None):
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl = Gtk.Label(label="如果" if is_if else "执行条件")
            lbl.get_style_context().add_class("tp-note")
            box.pack_start(lbl, False, False, 0)
            cb = Gtk.ComboBoxText()
            types = textproc.IF_COND_TYPES if is_if else textproc.COND_TYPES
            for cid, cname in types:
                cb.append(cid, cname)
            cur = rule.get("cond")
            cur_type = cur.get("type") if isinstance(cur, dict) else None
            if is_if:
                if cur_type not in dict(textproc.IF_COND_TYPES):
                    cur_type = "contains"
                    rule["cond"] = {"type": "contains", "arg": ""}
            else:
                if not cur_type:
                    cur_type = "always"
            cb.set_active_id(cur_type)

            def on_type(w, r=rule):
                nt = w.get_active_id()
                if not nt:
                    return
                if nt == "always":
                    r.pop("cond", None)
                    state["cond_open"].discard(id(r))
                    rebuild_recipe()
                    schedule_preview()
                    return
                old = r.get("cond") if isinstance(r.get("cond"), dict) else {}
                arg = str(old.get("arg", "") or "")
                if nt in ("longer", "linesOver") and not arg.strip().isdigit():
                    arg = "100"
                elif nt not in textproc.COND_ARG:
                    arg = ""
                r["cond"] = {"type": nt, "arg": arg}
                rebuild_recipe()
                schedule_preview()

            cb.connect("changed", on_type)
            box.pack_start(cb, False, False, 0)
            cond = rule.get("cond") if isinstance(rule.get("cond"), dict) else {"type": cur_type, "arg": ""}
            if cond.get("type") in textproc.COND_ARG:
                e_arg = Gtk.Entry(text=str(cond.get("arg", "") or ""))
                e_arg.set_placeholder_text(textproc.COND_PH.get(cond.get("type"), ""))
                e_arg.set_hexpand(True)

                def on_arg(w, r=rule):
                    c = r.get("cond")
                    if isinstance(c, dict):
                        c["arg"] = w.get_text()
                        chip = state["cond_chips"].get(id(r))
                        if chip is not None:
                            chip.set_label(textproc.cond_label(c))
                    schedule_preview()

                e_arg.connect("changed", on_arg)
                box.pack_start(e_arg, True, True, 0)
                if track is not None:
                    track.append(e_arg)
            elif track is not None:
                track.append(cb)
            if not is_if:
                b_clr = Gtk.Button(label="设为总是")
                b_clr.set_tooltip_text("取消条件，这一步总是执行")

                def on_clear(_b, r=rule):
                    r.pop("cond", None)
                    state["cond_open"].discard(id(r))
                    rebuild_recipe()
                    schedule_preview()

                b_clr.connect("clicked", on_clear)
                box.pack_start(b_clr, False, False, 0)
            return box

        def add_table_row(rule):
            if not isinstance(rule.get("rows"), list):
                rule["rows"] = []
            rule["rows"].append({"find": "", "repl": ""})
            rebuild_recipe()
            schedule_preview()

        def del_table_row(rule, row):
            rows = rule.get("rows")
            if isinstance(rows, list):
                try:
                    rows.remove(row)
                except ValueError:
                    pass
                if not rows:
                    rows.append({"find": "", "repl": ""})
            rebuild_recipe()
            schedule_preview()

        def build_custom_fields(rule, track, margin=0):
            fb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            fb.set_margin_start(margin)
            t = rule.get("t", "replace")

            if t == "replace":
                row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
                e_find = make_entry(rule.get("find", ""),
                                    "查找内容；勾选「用正则」后写正则，如：\\s+",
                                    lambda v: (rule.__setitem__("find", v), schedule_preview()),
                                    track)
                e_repl = make_entry(rule.get("repl", ""), "替换为（留空＝删除）",
                                    lambda v: (rule.__setitem__("repl", v), schedule_preview()),
                                    track)
                row1.pack_start(e_find, True, True, 0)
                arr = Gtk.Label(label="→")
                row1.pack_start(arr, False, False, 0)
                row1.pack_start(e_repl, True, True, 0)
                fb.pack_start(row1, False, False, 0)
                row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                for field, label in (("rx", "用正则"), ("ci", "忽略大小写"), ("all", "替换全部")):
                    c = make_check(label, rule.get(field, field != "rx"),
                                   lambda v, f=field: (rule.__setitem__(f, v), schedule_preview()))
                    row2.pack_start(c, False, False, 0)
                tip = Gtk.Label(label="正则里 $1 表示第 1 个括号的内容")
                tip.get_style_context().add_class("tp-note")
                row2.pack_start(tip, False, False, 0)
                fb.pack_start(row2, False, False, 0)

            elif t == "extract":
                row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
                e_find = make_entry(rule.get("find", ""),
                                    "正则，如：https?://\\S+ 或 [\\w.-]+@[\\w.-]+",
                                    lambda v: (rule.__setitem__("find", v), schedule_preview()),
                                    track)
                row1.pack_start(e_find, True, True, 0)
                fb.pack_start(row1, False, False, 0)
                row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                row2.pack_start(Gtk.Label(label="取第"), False, False, 0)
                adj = Gtk.Adjustment(value=int(rule.get("group", 0)), lower=0, upper=9,
                                     step_increment=1, page_increment=1, page_size=0)
                spin = Gtk.SpinButton(adjustment=adj, climb_rate=1, digits=0)
                spin.set_width_chars(2)
                spin.set_tooltip_text("0＝整个匹配；1＝第 1 个括号，依次类推")
                spin.connect("value-changed", lambda w: (
                    rule.__setitem__("group", int(w.get_value())), schedule_preview()))
                row2.pack_start(spin, False, False, 0)
                row2.pack_start(Gtk.Label(label="个分组"), False, False, 0)
                cb_mode = Gtk.ComboBoxText()
                cb_mode.append("all", "提取全部匹配")
                cb_mode.append("first", "只取第一个匹配")
                cb_mode.set_active_id("first" if rule.get("mode") == "first" else "all")
                cb_mode.connect("changed", lambda w: (
                    rule.__setitem__("mode", w.get_active_id() or "all"), schedule_preview()))
                row2.pack_start(cb_mode, False, False, 0)
                cb_sep = Gtk.ComboBoxText()
                for _v, sid, sname in SEP_IDS:
                    cb_sep.append(sid, sname)
                cb_sep.set_active_id(sep_to_id.get(rule.get("sep", "\n"), "nl"))
                cb_sep.set_tooltip_text("多个提取结果之间的分隔方式")
                cb_sep.connect("changed", lambda w: (
                    rule.__setitem__("sep", id_to_sep.get(w.get_active_id(), "\n")),
                    schedule_preview()))
                row2.pack_start(cb_sep, False, False, 0)
                c = make_check("去重", rule.get("dedupe", False),
                               lambda v: (rule.__setitem__("dedupe", v), schedule_preview()))
                row2.pack_start(c, False, False, 0)
                fb.pack_start(row2, False, False, 0)

            elif t == "lines":
                row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                cb_op = Gtk.ComboBoxText()
                for op, (oname, _need) in textproc.LINE_OPS.items():
                    cb_op.append(op, oname)
                op = rule.get("op", "dropEmpty")
                if op not in textproc.LINE_OPS:
                    op = "dropEmpty"
                cb_op.set_active_id(op)
                row1.pack_start(cb_op, False, False, 0)
                e_arg = Gtk.Entry(text=str(rule.get("arg", "") or ""))
                e_arg.set_no_show_all(True)
                e_arg.connect("changed", lambda w: (
                    rule.__setitem__("arg", w.get_text()), schedule_preview()))
                row1.pack_start(e_arg, True, True, 0)
                tip = Gtk.Label(label="行＝按换行切开逐行处理，再拼回去")
                tip.get_style_context().add_class("tp-note")
                row1.pack_start(tip, False, False, 0)
                fb.pack_start(row1, False, False, 0)
                track.append(e_arg)

                def apply_op_ui():
                    cur_op = rule.get("op", "dropEmpty")
                    need = textproc.LINE_OPS.get(cur_op, ("", False))[1]
                    e_arg.set_placeholder_text(textproc.ARG_PH.get(cur_op, ""))
                    e_arg.set_visible(need)

                def on_op_changed(w):
                    nop = w.get_active_id() or "dropEmpty"
                    rule["op"] = nop
                    if nop in ("first", "last") and not str(rule.get("arg", "")).strip():
                        rule["arg"] = "5"
                        e_arg.set_text("5")
                    apply_op_ui()
                    schedule_preview()

                cb_op.connect("changed", on_op_changed)
                apply_op_ui()

            elif t == "template":
                fb.pack_start(note_label("模板内容（支持多行；点下方占位符插入到光标处，{{ }} 输出字面花括号）"),
                              False, False, 0)
                sw = Gtk.ScrolledWindow()
                sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
                sw.set_min_content_height(54)
                sw.set_max_content_height(86)
                tv = Gtk.TextView()
                tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
                tv.set_monospace(True)
                tv.get_style_context().add_class("tp-preview")
                buf = tv.get_buffer()
                buf.set_text(rule.get("tpl", "") or "")

                def on_tpl(b, r=rule):
                    r["tpl"] = b.get_text(b.get_start_iter(), b.get_end_iter(), False)
                    schedule_preview()

                buf.connect("changed", on_tpl)
                sw.add(tv)
                fb.pack_start(sw, False, False, 0)
                track.append(tv)
                chip_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
                for token, desc in textproc.PLACEHOLDERS:
                    b = Gtk.Button(label=token)
                    b.set_relief(Gtk.ReliefStyle.NONE)
                    b.get_style_context().add_class("tp-chip")
                    b.set_tooltip_text(desc + "（点一下插入到模板光标处）")

                    def on_ph(_b, tok=token, tb=buf):
                        tb.insert_at_cursor(tok)

                    b.connect("clicked", on_ph)
                    chip_row.pack_start(b, False, False, 0)
                fb.pack_start(chip_row, False, False, 0)

            elif t == "table":
                rows = rule.setdefault("rows", [{"find": "", "repl": ""}])
                if not rows:
                    rows.append({"find": "", "repl": ""})
                for ri, rw in enumerate(rows):
                    if not isinstance(rw, dict):
                        rw = {"find": "", "repl": ""}
                        rows[ri] = rw
                    rb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
                    tr_list = track if ri == 0 else None
                    e_find = make_entry(rw.get("find", ""), "查找（按字面）",
                                        lambda v, r=rw: (r.__setitem__("find", v), schedule_preview()),
                                        tr_list)
                    e_repl = make_entry(rw.get("repl", ""), "替换为（留空＝删除）",
                                        lambda v, r=rw: (r.__setitem__("repl", v), schedule_preview()))
                    rb.pack_start(e_find, True, True, 0)
                    arr = Gtk.Label(label="→")
                    rb.pack_start(arr, False, False, 0)
                    rb.pack_start(e_repl, True, True, 0)
                    b_del = Gtk.Button(label="✕")
                    b_del.set_relief(Gtk.ReliefStyle.NONE)
                    b_del.set_tooltip_text("删除这一行")
                    b_del.connect("clicked", lambda _b, r=rule, rw=rw: del_table_row(r, rw))
                    rb.pack_start(b_del, False, False, 0)
                    fb.pack_start(rb, False, False, 0)
                ctl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                b_add = Gtk.Button(label="＋ 添加一行")
                b_add.set_tooltip_text("添加一对「查找 → 替换」")
                b_add.connect("clicked", lambda _b, r=rule: add_table_row(r))
                ctl.pack_start(b_add, False, False, 0)
                c = make_check("忽略大小写", rule.get("ci", True),
                               lambda v, r=rule: (r.__setitem__("ci", v), schedule_preview()))
                ctl.pack_start(c, False, False, 0)
                ctl.pack_start(note_label("从上到下逐条替换（字面，不是正则）；查找留空的行自动跳过"),
                               False, False, 0)
                fb.pack_start(ctl, False, False, 0)

            else:  # preset
                row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                cb_op = Gtk.ComboBoxText()
                for op, oname in textproc.PRESET_OPS.items():
                    cb_op.append(op, oname)
                op = rule.get("op", "squeeze")
                if op not in textproc.PRESET_OPS:
                    op = "squeeze"
                cb_op.set_active_id(op)
                cb_op.connect("changed", lambda w: (
                    rule.__setitem__("op", w.get_active_id() or "squeeze"), schedule_preview()))
                row1.pack_start(cb_op, False, False, 0)
                fb.pack_start(row1, False, False, 0)
            return fb

        def branch_add_preset(rule, bk, key):
            if not isinstance(rule.get(bk), list):
                rule[bk] = []
            r = textproc.preset_rule(key)
            rule[bk].append(r)
            state["focus_id"] = id(r)
            rebuild_recipe()
            refresh_quicks()
            schedule_preview()

        def branch_add_custom(rule, bk, tid):
            if tid == "if":
                return
            if not isinstance(rule.get(bk), list):
                rule[bk] = []
            r = textproc.new_rule(tid)
            rule[bk].append(r)
            state["focus_id"] = id(r)
            rebuild_recipe()
            refresh_quicks()
            schedule_preview()

        def build_if_fields(rule, track, margin=0):
            fb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            fb.set_margin_start(margin)
            if not isinstance(rule.get("cond"), dict):
                rule["cond"] = {"type": "contains", "arg": ""}
            for bk in ("then", "else"):
                if not isinstance(rule.get(bk), list):
                    rule[bk] = []
            if rule["cond"].get("type") not in dict(textproc.IF_COND_TYPES):
                rule["cond"] = {"type": "contains", "arg": ""}
            fb.pack_start(build_cond_editor(rule, True, track), False, False, 0)
            for bk, title in (("then", "然后 · 条件成立时执行"),
                              ("else", "否则 · 条件不成立时执行（可留空）")):
                branch = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                branch.get_style_context().add_class("tp-branch")
                bh = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                tl = Gtk.Label(label=title)
                tl.get_style_context().add_class("tp-branch-title")
                bh.pack_start(tl, False, False, 0)
                bh.pack_start(Gtk.Box(), True, True, 0)
                mb = Gtk.MenuButton(label="＋ 添加步骤…")
                mb.set_tooltip_text("向这个分支添加一个步骤（不能加「如果 / 否则」）")
                mb.set_popover(build_add_popover(
                    lambda k, r=rule, b=bk: branch_add_preset(r, b, k),
                    lambda t, r=rule, b=bk: branch_add_custom(r, b, t),
                    allow_if=False))
                bh.pack_start(mb, False, False, 0)
                branch.pack_start(bh, False, False, 0)
                subs = rule[bk]
                if not subs:
                    branch.pack_start(note_label("（这里还没有步骤）"), False, False, 0)
                for j, sub in enumerate(subs):
                    branch.pack_start(build_rule_widget(sub, subs, j, depth=1), False, False, 0)
                fb.pack_start(branch, False, False, 0)
            return fb

        def move_in(lst, idx, delta):
            j = idx + delta
            if 0 <= idx < len(lst) and 0 <= j < len(lst):
                lst[idx], lst[j] = lst[j], lst[idx]
                rebuild_recipe()
                schedule_preview()

        def delete_from(lst, idx):
            if 0 <= idx < len(lst):
                removed = lst.pop(idx)
                state["cond_open"].discard(id(removed))
                rebuild_recipe()
                refresh_quicks()
                schedule_preview()

        def toggle_cond(rule):
            rid = id(rule)
            if rid in state["cond_open"]:
                state["cond_open"].discard(rid)
            else:
                state["cond_open"].add(rid)
            rebuild_recipe()

        def build_rule_widget(rule, parent_list, idx, depth=0):
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            if rule.get("on", True) is False:
                row.get_style_context().add_class("tp-rule-off")
            head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)

            chk = Gtk.CheckButton()
            chk.set_active(bool(rule.get("on", True)))
            chk.set_tooltip_text("启用这一步")

            def on_toggle(c, r=rule, box=row):
                r["on"] = c.get_active()
                ctx = box.get_style_context()
                if r["on"]:
                    ctx.remove_class("tp-rule-off")
                else:
                    ctx.add_class("tp-rule-off")
                schedule_preview()

            chk.connect("toggled", on_toggle)
            head.pack_start(chk, False, False, 0)
            num = Gtk.Label(label=f"{idx + 1}.")
            num.get_style_context().add_class("seq-num")
            head.pack_start(num, False, False, 0)

            key = rule.get("key")
            is_preset = isinstance(key, str) and key in textproc.PRESETS
            if is_preset:
                p = textproc.PRESETS[key]
                title = Gtk.Label(label=p["name"])
                title.get_style_context().add_class("tp-title")
                head.pack_start(title, False, False, 0)
                if p.get("desc") and depth == 0:
                    desc = Gtk.Label(label=p["desc"])
                    desc.get_style_context().add_class("tp-desc")
                    desc.set_ellipsize(Pango.EllipsizeMode.END)
                    desc.set_max_width_chars(12)
                    head.pack_start(desc, False, False, 0)
            elif rule.get("t") == "if":
                title = Gtk.Label(label="如果 / 否则")
                title.get_style_context().add_class("tp-title")
                head.pack_start(title, False, False, 0)
                if depth == 0:
                    d = Gtk.Label(label="一层分支")
                    d.get_style_context().add_class("tp-desc")
                    head.pack_start(d, False, False, 0)
            else:
                cb_t = Gtk.ComboBoxText()
                for tid, tname in textproc.CUSTOM_TYPES:
                    cb_t.append(tid, tname)
                cur_t = rule.get("t", "replace")
                if cur_t not in dict(textproc.CUSTOM_TYPES):
                    cur_t = "replace"
                cb_t.set_active_id(cur_t)
                cb_t.set_tooltip_text("自定义规则的类型，可切换")

                def on_type(cb, r=rule, lst=parent_list, i=idx):
                    nt = cb.get_active_id()
                    if not nt or nt == r.get("t"):
                        return
                    nr = textproc.new_rule(nt)
                    nr["on"] = r.get("on", True)
                    if isinstance(r.get("cond"), dict):
                        nr["cond"] = dict(r["cond"])
                    lst[i] = nr
                    state["focus_id"] = id(nr)
                    rebuild_recipe()
                    schedule_preview()

                cb_t.connect("changed", on_type)
                head.pack_start(cb_t, False, False, 0)
                if depth == 0:
                    d = Gtk.Label(label="自定义")
                    d.get_style_context().add_class("tp-desc")
                    head.pack_start(d, False, False, 0)

            head.pack_start(Gtk.Box(), True, True, 0)

            badge = Gtk.Label(label="")
            badge.get_style_context().add_class("tp-badge")
            badge.set_no_show_all(True)
            state["badges"][id(rule)] = badge
            head.pack_start(badge, False, False, 0)

            if rule.get("t") != "if":
                active_cond = (isinstance(rule.get("cond"), dict)
                               and rule["cond"].get("type") not in (None, "", "always"))
                b_cond = Gtk.Button(label=textproc.cond_label(rule.get("cond") if active_cond else None))
                b_cond.get_style_context().add_class("tp-cond")
                if active_cond:
                    b_cond.get_style_context().add_class("tp-cond-on")
                b_cond.set_tooltip_text("设置这一步在什么条件下才执行（点开编辑）")
                b_cond.connect("clicked", lambda _b, r=rule: toggle_cond(r))
                state["cond_chips"][id(rule)] = b_cond
                head.pack_start(b_cond, False, False, 0)

            b_up = Gtk.Button(label="↑")
            b_up.set_relief(Gtk.ReliefStyle.NONE)
            b_up.set_tooltip_text("上移")
            b_up.set_sensitive(idx > 0)
            b_up.connect("clicked", lambda _b, lst=parent_list, i=idx: move_in(lst, i, -1))
            head.pack_start(b_up, False, False, 0)
            b_dn = Gtk.Button(label="↓")
            b_dn.set_relief(Gtk.ReliefStyle.NONE)
            b_dn.set_tooltip_text("下移")
            b_dn.set_sensitive(idx < len(parent_list) - 1)
            b_dn.connect("clicked", lambda _b, lst=parent_list, i=idx: move_in(lst, i, 1))
            head.pack_start(b_dn, False, False, 0)
            b_del = Gtk.Button(label="✕")
            b_del.set_relief(Gtk.ReliefStyle.NONE)
            b_del.set_tooltip_text("移除这一步")
            b_del.connect("clicked", lambda _b, lst=parent_list, i=idx: delete_from(lst, i))
            head.pack_start(b_del, False, False, 0)

            track = []
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            body.set_margin_start(26 if depth == 0 else 14)
            if rule.get("t") != "if" and id(rule) in state["cond_open"]:
                body.pack_start(build_cond_editor(rule, False, track), False, False, 0)
            if rule.get("t") == "if":
                body.pack_start(build_if_fields(rule, track, margin=0), False, False, 0)
            elif is_preset:
                p = textproc.PRESETS[key]
                if p.get("argPh"):
                    prm = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    e_arg = make_entry(rule.get("arg", ""), p["argPh"],
                                       lambda v, r=rule: (r.__setitem__("arg", v), schedule_preview()),
                                       track)
                    prm.pack_start(e_arg, True, True, 0)
                    body.pack_start(prm, False, False, 0)
            else:
                body.pack_start(build_custom_fields(rule, track, margin=0), False, False, 0)

            row.pack_start(head, False, False, 0)
            row.pack_start(body, False, False, 0)
            row.show_all()
            badge.set_visible(False)
            if track:
                state["row_first"][id(rule)] = track[0]
            return row

        def rebuild_recipe():
            for ch in list(recipe_box.get_children()):
                recipe_box.remove(ch)
            state["badges"] = {}
            state["cond_chips"] = {}
            state["row_first"] = {}
            if not state["rules"]:
                empty = Gtk.Label(label="配方还是空的：点上面 4 个常用处理，或从「＋ 添加处理…」里选一个")
                empty.set_halign(Gtk.Align.START)
                empty.get_style_context().add_class("tp-note")
                recipe_box.pack_start(empty, False, False, 0)
                empty.show()
                return
            for idx, rule in enumerate(state["rules"]):
                row = build_rule_widget(rule, state["rules"], idx, depth=0)
                recipe_box.pack_start(row, False, False, 0)
                row.show()
            fid = state.get("focus_id")
            if fid is not None:
                state["focus_id"] = None
                entry = state["row_first"].get(fid)
                if entry is not None:
                    GLib.idle_add(lambda e=entry: (e.grab_focus(), False)[1])

        def add_preset(key):
            r = textproc.preset_rule(key)
            state["rules"].append(r)
            state["focus_id"] = id(r)
            rebuild_recipe()
            refresh_quicks()
            schedule_preview()

        def add_custom(tid):
            r = textproc.new_rule(tid)
            state["rules"].append(r)
            state["focus_id"] = id(r)
            rebuild_recipe()
            refresh_quicks()
            schedule_preview()

        def on_quick(key):
            if any(isinstance(r.get("key"), str) and r.get("key") == key
                   for r in state["rules"]):
                removed = [r for r in state["rules"] if r.get("key") == key]
                state["rules"] = [r for r in state["rules"] if r.get("key") != key]
                for r in removed:
                    state["cond_open"].discard(id(r))
            else:
                r = textproc.preset_rule(key)
                state["rules"].append(r)
                state["focus_id"] = id(r)
            rebuild_recipe()
            refresh_quicks()
            schedule_preview()

        def on_src_changed(_buf):
            if state["building"]:
                return
            state["src"] = buf_src.get_text(buf_src.get_start_iter(),
                                            buf_src.get_end_iter(), False)
            schedule_preview()

        def on_read(_b):
            btn_read.set_sensitive(False)
            l_err.set_label("正在读取当前选区 / 剪贴板…")
            l_err.set_visible(True)
            q = queue.Queue()
            threading.Thread(target=lambda: q.put(read_selection_or_clipboard_raw()),
                             daemon=True).start()

            def poll():
                try:
                    txt = q.get_nowait()
                except queue.Empty:
                    return True
                btn_read.set_sensitive(True)
                if txt:
                    state["building"] = True
                    buf_src.set_text(txt)
                    state["building"] = False
                    state["src"] = txt
                    l_err.set_label("")
                    l_err.set_visible(False)
                    update_preview()
                else:
                    l_err.set_label("没有读到文字：请先在别的程序里选中文字或复制内容，再点读取")
                    l_err.set_visible(True)
                return False

            GLib.timeout_add(80, poll)

        def on_copy_result(_b):
            out, err = state.get("last_result", ("", None))
            if err:
                return
            if set_clipboard_text(out):
                l_err.set_label("")
                l_err.set_visible(False)
                l_stats.set_label(f"已把结果写入剪贴板 · {stat_text(out)}")
            else:
                l_err.set_label("写入剪贴板失败：请确认已安装 xclip")
                l_err.set_visible(True)

        buf_src.connect("changed", on_src_changed)
        btn_read.connect("clicked", on_read)
        btn_copy.connect("clicked", on_copy_result)

        state["building"] = True
        buf_src.set_text(textproc.SAMPLE_TEXT)
        state["building"] = False
        rebuild_recipe()
        refresh_quicks()
        update_preview()

        def get_state():
            rules = []
            for r in state["rules"]:
                try:
                    rules.append(textproc.normalize_rule(r))
                except ValueError:
                    continue
            return {
                "rules": rules,
                "output": combo_out.get_active_id() or "paste",
                "keep": bool(chk_keep.get_active()),
            }

        return frame, get_state

    def _tile_dialog(self, tile, slot=None):
        dlg = Gtk.Dialog(title="编辑块" if tile else "添加块", transient_for=self, modal=True)
        dlg.set_default_size(480, 560)
        content = dlg.get_content_area()
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_max_content_height(520)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_border_width(12)
        scroller.add(box)
        content.pack_start(scroller, True, True, 0)

        def entry_row(label, text):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.pack_start(Gtk.Label(label=label, width_chars=6), False, False, 0)
            e = Gtk.Entry(text=text or "")
            row.pack_start(e, True, True, 0)
            box.pack_start(row, False, False, 0)
            return e

        e_name = entry_row("名称", tile.get("name") if tile else "")
        row_name = e_name.get_parent()

        # 图标直接跟在名称后面做成可点图标按钮：新建时自动随机分配，
        # 点它就地弹出图库浮层点选；图标值仍由隐藏 Entry 承载，沿用原有图库回填与保存逻辑
        initial_icon = (tile.get("icon") if tile else "") or random_default_icon()
        e_icon = Gtk.Entry(text=initial_icon)
        btn_icon = Gtk.Button()
        btn_icon.set_tooltip_text("点击选择图标（单色 Font Awesome / 彩色 Emoji，也可自定义输入）")
        btn_icon.get_style_context().add_class("icon-trigger")
        btn_icon.set_size_request(34, 34)
        row_name.pack_start(btn_icon, False, False, 0)

        def sync_icon_button():
            for c in btn_icon.get_children():
                btn_icon.remove(c)
            spec = e_icon.get_text().strip()
            child = icon_widget(spec, 20)
            ctx = child.get_style_context()
            ctx.add_class("icon-trigger-glyph")
            if isinstance(child, Gtk.Label):
                _glyph, cls = resolve_icon(spec)
                if cls == "tile-icon-fa":
                    ctx.add_class("fa-glyph")
                elif cls == "tile-icon-emoji":
                    ctx.add_class("emoji-glyph")
            btn_icon.add(child)
            child.show()
        e_icon.connect("changed", lambda _e: sync_icon_button())
        sync_icon_button()

        # 按键序列编辑器展开时才调高对话框；图标图库改为非模态浮层，不撑高对话框
        expanded = {"keys": False, "type": "command"}
        def sync_dialog_size():
            if expanded["type"] == "textproc":
                dlg.resize(680, 820)
                scroller.set_max_content_height(800)
            elif expanded["keys"]:
                dlg.resize(540, 880)
                scroller.set_max_content_height(1100)
            else:
                dlg.resize(480, 560)
                scroller.set_max_content_height(520)

        # 图标选择器放进挂在图标按钮下的 Popover 浮层（非模态，避免嵌套模态引发桌面重置）
        # 两个标签页：单色 Font Awesome / 彩色 Emoji（本机 Noto Color Emoji 离线渲染）
        icon_chooser = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        icon_chooser.set_border_width(6)
        top_ic = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        e_isearch = Gtk.Entry()
        e_isearch.set_placeholder_text("搜索图标，或直接输入自定义图标/表情后按回车")
        top_ic.pack_start(e_isearch, True, True, 0)
        btn_custom = Gtk.Button(label="用输入作图标")
        btn_custom.set_tooltip_text("把搜索框里输入的内容直接作为图标（支持 emoji / 字符 / fa:名称，输入法可输入）")
        btn_custom.set_sensitive(False)
        top_ic.pack_start(btn_custom, False, False, 0)
        icon_chooser.pack_start(top_ic, False, False, 0)

        notebook_ic = Gtk.Notebook()
        icon_chooser.pack_start(notebook_ic, True, True, 0)

        def make_tab(categories):
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            combo = Gtk.ComboBoxText()
            for cat in categories:
                combo.append_text(cat)
            combo.set_active(0)
            page.pack_start(combo, False, False, 0)
            sc = Gtk.ScrolledWindow()
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc.set_min_content_height(180)
            sc.set_max_content_height(280)
            sc.set_min_content_width(340)
            flow = Gtk.FlowBox()
            flow.set_selection_mode(Gtk.SelectionMode.NONE)
            flow.set_valign(Gtk.Align.START)  # 结果少时贴合顶部，不填满滚动区高度
            flow.set_min_children_per_line(6)
            flow.set_max_children_per_line(8)
            flow.set_row_spacing(4)
            flow.set_column_spacing(4)
            sc.add(flow)
            page.pack_start(sc, True, True, 0)
            return page, combo, flow

        page_fa, combo_fa, flow_fa = make_tab(FA_CATEGORIES)
        page_color, combo_color, flow_color = make_tab(COLOR_CATEGORIES)
        notebook_ic.append_page(page_fa, Gtk.Label(label="单色 · Font Awesome"))
        notebook_ic.append_page(page_color, Gtk.Label(label="彩色 · Emoji"))

        # 浮层挂在名称后的图标按钮下：点图标即弹出，选中自动回填并收起
        popover = Gtk.Popover()
        popover.set_relative_to(btn_icon)
        popover.set_position(Gtk.PositionType.BOTTOM)
        popover.add(icon_chooser)

        def use_custom_icon():
            txt = e_isearch.get_text().strip()
            if txt:
                e_icon.set_text(txt)
                popover.popdown()

        def rebuild_icons(page=None):
            query = e_isearch.get_text()
            btn_custom.set_sensitive(bool(query.strip()))
            is_color_tab = (notebook_ic.get_current_page() if page is None else page) == 1
            flow = flow_color if is_color_tab else flow_fa
            combo = combo_color if is_color_tab else combo_fa
            for c in list(flow.get_children()):
                flow.remove(c)
            if is_color_tab:
                items = filter_color_icons(query, combo.get_active_text())
                for char, label, _cat in items:
                    b = Gtk.Button()
                    b.set_tooltip_text(f"{char}（{label}）")
                    b.set_valign(Gtk.Align.START)
                    vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
                    g = Gtk.Label(label=char)
                    g.get_style_context().add_class("color-pick-glyph")
                    t = Gtk.Label(label=label)
                    t.get_style_context().add_class("fa-pick-label")
                    t.set_ellipsize(3)
                    vb.pack_start(g, False, False, 0)
                    vb.pack_start(t, False, False, 0)
                    b.add(vb)
                    b.connect("clicked", lambda _b, ch=char: (
                        e_icon.set_text(ch), popover.popdown()))
                    flow.add(b)
                    child = b.get_parent()  # Gtk.FlowBoxChild
                    if child:
                        child.set_valign(Gtk.Align.START)
            else:
                for name, label, _cat in filter_icons(query, combo.get_active_text()):
                    b = Gtk.Button()
                    b.set_tooltip_text(f"fa:{name}（{label}）")
                    b.set_valign(Gtk.Align.START)
                    vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
                    g = Gtk.Label(label=fa_char(name) or "★")
                    g.get_style_context().add_class("fa-pick-glyph")
                    t = Gtk.Label(label=label)
                    t.get_style_context().add_class("fa-pick-label")
                    t.set_ellipsize(3)
                    vb.pack_start(g, False, False, 0)
                    vb.pack_start(t, False, False, 0)
                    b.add(vb)
                    b.connect("clicked", lambda _b, n=name: (
                        e_icon.set_text("fa:" + n), popover.popdown()))
                    flow.add(b)
                    child = b.get_parent()  # Gtk.FlowBoxChild
                    if child:
                        child.set_valign(Gtk.Align.START)
            icon_chooser.show_all()
            btn_custom.set_sensitive(bool(query.strip()))

        e_isearch.connect("changed", lambda _e: rebuild_icons())
        e_isearch.connect("activate", lambda _e: use_custom_icon())
        btn_custom.connect("clicked", lambda _b: use_custom_icon())
        combo_fa.connect("changed", lambda _c: rebuild_icons())
        combo_color.connect("changed", lambda _c: rebuild_icons())
        notebook_ic.connect("switch-page", lambda _n, _p, idx: rebuild_icons(page=idx))
        btn_icon.connect("clicked", lambda _b: (rebuild_icons(), popover.popup()))

        e_hint = entry_row("说明", tile.get("hint") if tile else "")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.pack_start(Gtk.Label(label="类型", width_chars=6), False, False, 0)
        combo = Gtk.ComboBoxText()
        for key, desc in [("command", "启动软件 / 运行命令"),
                          ("keys", "模拟按键序列"),
                          ("url", "打开网址"),
                          ("textproc", "文本处理（规则流水线）")]:
            combo.append(key, desc)
        combo.set_active_id((tile or {}).get("type", "command"))
        row.pack_start(combo, True, True, 0)
        box.pack_start(row, False, False, 0)

        e_value = entry_row("内容", tile.get("value") if tile else "")
        value_row = e_value.get_parent()

        btn_browse = Gtk.Button(label="浏览程序…")
        btn_browse.set_tooltip_text("像文件管理器一样选择本机可执行程序，填入上方内容框")
        value_row.pack_start(btn_browse, False, False, 0)

        btn_pick = Gtk.Button(label="拾取窗口…")
        btn_pick.set_tooltip_text("点击桌面上已打开的程序窗口，自动填入它的完整启动命令（点 OneTap 面板取消）")
        value_row.pack_start(btn_pick, False, False, 0)

        def on_browse_program(_b):
            # 用独立进程的系统文件选择器，而非在模态编辑窗内再弹第二个 Gtk.Dialog：
            # 嵌套模态会与窗口管理器抢焦点、导致 Cinnamon 桌面重置。
            zenity = shutil.which("zenity")
            if not zenity:
                self.notify("缺少 zenity，无法弹出文件选择器")
                return
            old_middle = self.middle_click_enabled
            self.middle_click_enabled = False
            dlg.set_modal(False)
            dlg.hide()
            btn_browse.set_label("选择中…")
            start_dir = next((c for c in ("/usr/bin", "/usr/local/bin",
                                          os.path.expanduser("~/.local/bin"))
                              if os.path.isdir(c)), os.path.expanduser("~"))
            q = queue.Queue()

            def run_chooser():
                try:
                    p = subprocess.run(
                        [zenity, "--file-selection", "--title=选择本机程序",
                         f"--filename={start_dir}/"],
                        capture_output=True, text=True, timeout=90)
                    q.put(("ok", p.stdout.strip()) if p.returncode == 0 and p.stdout.strip()
                          else ("cancel",))
                except Exception as e:
                    q.put(("none", f"文件选择器启动失败：{e}"))

            threading.Thread(target=run_chooser, daemon=True).start()

            def poll_browse():
                try:
                    result = q.get_nowait()
                except queue.Empty:
                    return True
                self.middle_click_enabled = old_middle
                btn_browse.set_label("浏览程序…")
                dlg.show()
                dlg.set_modal(True)
                dlg.present()
                if result[0] == "ok":
                    path = result[1]
                    e_value.set_text(shlex.quote(path) if any(
                        ch in path for ch in " \t'\"\\$`;&|()<>!*?[]") else path)
                elif result[0] == "none" and quiet_notify:
                    quiet_notify(result[1], 2200,
                                 style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll_browse)

        pick_state = {"stop": None}

        def on_pick_window(_b):
            if pick_state.get("stop"):
                return
            old_middle = self.middle_click_enabled
            self.middle_click_enabled = False  # 拾取期间禁用中键呼出，避免打断
            dlg.set_modal(False)
            dlg.hide()
            btn_pick.set_label("拾取中…（点面板取消）")
            if quiet_notify:
                quiet_notify("请点一下桌面上已打开的程序窗口，自动填入启动命令（点 OneTap 面板取消）",
                             3200, style=self.cfg.get("notify_style", DEFAULT_STYLE))
            q = queue.Queue()
            stop = threading.Event()
            pick_state["stop"] = stop
            exclude = []
            for w in (self.get_window(), dlg.get_window()):
                if w:
                    exclude.append(w.get_xid())
            threading.Thread(target=pick_window_command,
                             args=(q, stop, tuple(exclude)), daemon=True).start()

            def poll_pick():
                if stop.is_set():
                    self.middle_click_enabled = old_middle
                    btn_pick.set_label("拾取窗口…")
                    dlg.show()
                    dlg.set_modal(True)
                    dlg.present()
                    return False
                try:
                    result = q.get_nowait()
                except queue.Empty:
                    return True
                pick_state["stop"] = None
                self.middle_click_enabled = old_middle
                btn_pick.set_label("拾取窗口…")
                dlg.show()
                dlg.set_modal(True)
                dlg.present()
                if result[0] == "ok":
                    e_value.set_text(result[1])
                elif result[0] == "none" and result[1] != "拾取超时，已取消" and quiet_notify:
                    quiet_notify(result[1], 2200,
                                 style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll_pick)

        btn_browse.connect("clicked", on_browse_program)
        btn_pick.connect("clicked", on_pick_window)

        # ---- 打开网址专用：网址 + …（选本地 .html）+ 获取网站图标 + 浏览器 ----
        url_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        e_url = Gtk.Entry(text=((tile or {}).get("value", "")
                                if (tile or {}).get("type") == "url" else ""))
        e_url.set_placeholder_text("https://")
        url_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        url_row.pack_start(Gtk.Label(label="网址", width_chars=6), False, False, 0)
        url_row.pack_start(e_url, True, True, 0)
        btn_html = Gtk.Button(label="…")
        btn_html.set_tooltip_text("选择本机 .html / .htm 网页文件，自动填入 file:// 网址")
        url_row.pack_start(btn_html, False, False, 0)
        url_box.pack_start(url_row, False, False, 0)

        fav_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        fav_row.pack_start(Gtk.Label(label="", width_chars=6), False, False, 0)
        btn_favicon = Gtk.Button(label="获取网站图标")
        btn_favicon.set_tooltip_text("联网下载该网站的 favicon 并设为块的图标")
        fav_row.pack_start(btn_favicon, False, False, 0)
        l_fav_status = Gtk.Label(label="")
        l_fav_status.set_halign(Gtk.Align.START)
        l_fav_status.get_style_context().add_class("seq-note")
        fav_row.pack_start(l_fav_status, True, True, 0)
        url_box.pack_start(fav_row, False, False, 0)

        brow_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        brow_row.pack_start(Gtk.Label(label="浏览器", width_chars=6), False, False, 0)
        combo_browser = Gtk.ComboBoxText()
        combo_browser.append("default", "(系统默认浏览器)")
        for cmd, name in installed_browsers():
            combo_browser.append(cmd, name)
        saved_browser = (tile or {}).get("browser") or "default"
        combo_browser.set_active_id(saved_browser)
        if combo_browser.get_active() < 0:
            combo_browser.set_active(0)
        brow_row.pack_start(combo_browser, True, True, 0)
        url_box.pack_start(brow_row, False, False, 0)

        win_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        win_row.pack_start(Gtk.Label(label="打开方式", width_chars=6), False, False, 0)
        combo_win = Gtk.ComboBoxText()
        combo_win.append("normal", "普通窗口（标签页）")
        combo_win.append("app", "APP 窗口（无地址栏，像独立应用）")
        combo_win.set_active_id((tile or {}).get("window_mode") or "normal")
        if combo_win.get_active() < 0:
            combo_win.set_active(0)
        win_row.pack_start(combo_win, True, True, 0)
        url_box.pack_start(win_row, False, False, 0)

        sel_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sel_row.pack_start(Gtk.Label(label="选中文字", width_chars=6), False, False, 0)
        combo_sel = Gtk.ComboBoxText()
        combo_sel.append("none", "不使用")
        combo_sel.append("append", "追加到网址末尾")
        combo_sel.append("template", "替换网址中的 {selection}")
        combo_sel.set_active_id((tile or {}).get("sel_mode") or "none")
        if combo_sel.get_active() < 0:
            combo_sel.set_active(0)
        sel_row.pack_start(combo_sel, True, True, 0)
        url_box.pack_start(sel_row, False, False, 0)

        url_note = Gtk.Label(
            label="说明：选中文字可先在其他程序选中（或复制），再点此块；如网址填 "
                  "https://www.bing.com/search?q= 并选「追加到网址末尾」，"
                  "或填 https://www.bing.com/search?q={selection} 并选「替换占位符」。"
                  "APP 窗口需 Chromium 系浏览器（如 Edge）。")
        url_note.set_halign(Gtk.Align.START)
        url_note.set_line_wrap(True)
        url_note.get_style_context().add_class("seq-note")
        url_box.pack_start(url_note, False, False, 0)
        box.pack_start(url_box, False, False, 0)

        def on_browse_html(_b):
            zenity = shutil.which("zenity")
            if not zenity:
                self.notify("缺少 zenity，无法弹出文件选择器")
                return
            old_middle = self.middle_click_enabled
            self.middle_click_enabled = False
            dlg.set_modal(False)
            dlg.hide()
            btn_html.set_label("选择中…")
            q_res = queue.Queue()

            def run_chooser():
                try:
                    p = subprocess.run(
                        [zenity, "--file-selection", "--title=选择本地网页文件",
                         "--file-filter=HTML 网页 | *.html *.htm",
                         f"--filename={os.path.expanduser('~')}/"],
                        capture_output=True, text=True, timeout=90)
                    q_res.put(("ok", p.stdout.strip()) if p.returncode == 0 and p.stdout.strip()
                              else ("cancel",))
                except Exception as e:
                    q_res.put(("none", f"文件选择器启动失败：{e}"))

            threading.Thread(target=run_chooser, daemon=True).start()

            def poll_html():
                try:
                    result = q_res.get_nowait()
                except queue.Empty:
                    return True
                self.middle_click_enabled = old_middle
                btn_html.set_label("…")
                dlg.show()
                dlg.set_modal(True)
                dlg.present()
                if result[0] == "ok":
                    e_url.set_text("file://" + urllib.parse.quote(
                        os.path.abspath(result[1]), safe="/"))
                elif result[0] == "none" and quiet_notify:
                    quiet_notify(result[1], 2200,
                                 style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll_html)

        def on_get_favicon(_b):
            url = normalize_url(e_url.get_text().replace("{selection}", "").replace("{q}", ""))
            if not url:
                l_fav_status.set_label("请先填写网址")
                return
            btn_favicon.set_sensitive(False)
            btn_favicon.set_label("获取中…")
            l_fav_status.set_label("正在下载网站图标…")
            q_res = queue.Queue()

            def worker():
                q_res.put(fetch_favicon(url))

            threading.Thread(target=worker, daemon=True).start()

            def poll_fav():
                try:
                    ok, payload = q_res.get_nowait()
                except queue.Empty:
                    return True
                btn_favicon.set_sensitive(True)
                btn_favicon.set_label("获取网站图标")
                if ok:
                    e_icon.set_text("img:" + payload)
                    l_fav_status.set_label("已获取网站图标")
                else:
                    l_fav_status.set_label(payload)
                    if quiet_notify:
                        quiet_notify(payload, 2200,
                                     style=self.cfg.get("notify_style", DEFAULT_STYLE))
                return False

            GLib.timeout_add(80, poll_fav)

        btn_html.connect("clicked", on_browse_html)
        btn_favicon.connect("clicked", on_get_favicon)

        tp_frame, get_tp_state = self._textproc_editor(box, tile)
        box.pack_start(tp_frame, False, False, 0)

        keys_frame, get_keys_value = self._keys_editor(
            dlg, box, (tile or {}).get("value", ""),
            on_toggle=lambda is_open: (expanded.__setitem__("keys", is_open), sync_dialog_size()))

        def sync_type():
            cur = combo.get_active_id()
            expanded["type"] = cur or "command"
            is_keys = cur == "keys"
            is_url = cur == "url"
            is_tp = cur == "textproc"
            value_row.set_visible(not is_keys and not is_url and not is_tp)
            keys_frame.set_visible(is_keys)
            url_box.set_visible(is_url)
            tp_frame.set_visible(is_tp)
            if is_keys:
                # 切到按键类型时显式展开所有子控件，避免隐藏后重新显示时内容不出现
                keys_frame.show_all()
            if is_url and tile is None and e_icon.get_text().strip() == initial_icon:
                e_icon.set_text("fa:link")  # 新建网址块，图标按钮即时预览链接图标
            if is_tp and tile is None and e_icon.get_text().strip() == initial_icon:
                e_icon.set_text("fa:broom")  # 新建文本处理块，默认用清理图标
            sync_dialog_size()

        combo.connect("changed", lambda _c: sync_type())

        e_shortcut = self._shortcut_row(dlg, box, "快捷键",
                                        (tile or {}).get("shortcut", ""),
                                        "留空=不绑定，如 Ctrl+Alt+Z")

        chk_notify = Gtk.CheckButton(label="执行此块后显示静音提示（默认关闭，按需开启）")
        chk_notify.set_active(bool((tile or {}).get("notify", False)))
        box.pack_start(chk_notify, False, False, 0)

        get_actions = self._actions_editor(
            box, (tile or {}).get("actions", []), parent=dlg,
            pause_palette=lambda busy: setattr(self, "middle_click_enabled", not busy),
            primary_tile=tile)

        def collect_tile():
            """把当前表单内容收集成块 dict（保存与导出共用）。"""
            kind = combo.get_active_id() or "command"
            if kind == "keys":
                value = get_keys_value()
            elif kind == "url":
                value = normalize_url(e_url.get_text())
            elif kind == "textproc":
                value = ""
            else:
                value = e_value.get_text().strip()
            icon_val = e_icon.get_text().strip()
            if kind == "url" and icon_val == initial_icon:
                icon_val = "fa:link"  # 打开网址默认用链接图标，除非用户已自选
            t = {
                "name": e_name.get_text().strip() or "未命名",
                "icon": icon_val or random_default_icon(),
                "type": kind,
                "value": value,
                "hint": e_hint.get_text().strip(),
                "shortcut": e_shortcut.get_text().strip(),
                "notify": chk_notify.get_active(),
            }
            if kind == "url":
                t["browser"] = combo_browser.get_active_id() or "default"
                t["window_mode"] = combo_win.get_active_id() or "normal"
                t["sel_mode"] = combo_sel.get_active_id() or "none"
            if kind == "textproc":
                tp_state = get_tp_state()
                t["rules"] = tp_state.get("rules", [])
                t["output"] = tp_state.get("output", "paste")
                t["keep"] = bool(tp_state.get("keep", True))
            acts = get_actions()
            if acts:
                t["actions"] = acts
            return t

        def on_export_clicked(_b):
            # 导出当前表单内容（含未保存的修改）：先隐藏模态编辑窗，选完路径后再恢复
            tmp_tile = collect_tile()
            old_middle = self.middle_click_enabled
            self.middle_click_enabled = False
            dlg.set_modal(False)
            dlg.hide()

            def restore():
                self.middle_click_enabled = old_middle
                dlg.show()
                dlg.set_modal(True)
                dlg.present()

            self.export_tile_file(tmp_tile, restore=restore)

        # 自定义底部按钮栏：编辑已有块时，「导出此块…」真正位于左下角
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.set_margin_start(12)
        footer.set_margin_end(12)
        footer.set_margin_top(4)
        footer.set_margin_bottom(10)
        if tile is not None:
            btn_export = Gtk.Button(label="导出此块…")
            btn_export.set_tooltip_text("把当前功能块导出为 .onetap.json 文件（备份或分享）")
            btn_export.set_valign(Gtk.Align.CENTER)
            btn_export.connect("clicked", on_export_clicked)
            footer.pack_start(btn_export, False, False, 0)
        btn_cancel = Gtk.Button(label="取消")
        btn_cancel.connect("clicked", lambda _b: dlg.response(Gtk.ResponseType.CANCEL))
        btn_save = Gtk.Button(label="保存")
        btn_save.set_can_default(True)
        btn_save.connect("clicked", lambda _b: dlg.response(Gtk.ResponseType.OK))
        footer.pack_end(btn_save, False, False, 0)
        footer.pack_end(btn_cancel, False, False, 0)
        content.pack_start(footer, False, False, 0)
        dlg.set_default_response(Gtk.ResponseType.OK)

        dlg.show_all()
        popover.popdown()
        sync_type()

        # 不能用 dlg.run()：hide() 会被它当作 unmap 立即结束循环并返回 -1，
        # 导致下面的 destroy() 提前执行，之后 zenity/拾取回填再 show() 只剩空黑窗。
        # 自建主循环，仅由「保存 / 取消 / 关闭」退出，hide/show 可安全反复进行。
        loop = GLib.MainLoop()
        answer = {"resp": None}

        def on_dlg_response(_d, rid):
            answer["resp"] = rid
            loop.quit()

        def on_dlg_delete(_d, _e):
            answer["resp"] = Gtk.ResponseType.DELETE_EVENT
            loop.quit()
            return True

        def on_dlg_key(_d, event):
            if event.keyval == Gdk.KEY_Escape and not popover.get_visible():
                dlg.response(Gtk.ResponseType.CANCEL)
                return True
            return False

        dlg.connect("response", on_dlg_response)
        dlg.connect("delete-event", on_dlg_delete)
        dlg.connect("key-press-event", on_dlg_key)
        dlg.present()
        loop.run()
        resp = answer["resp"]
        if resp == Gtk.ResponseType.OK:
            new_tile = collect_tile()
            if isinstance(tile, dict) and isinstance(tile.get("magnet"), dict):
                new_tile["magnet"] = dict(tile["magnet"])  # 编辑块时保留桌面悬浮磁块
            if isinstance(tile, dict) and isinstance(tile.get("slot"), int):
                new_tile["slot"] = tile["slot"]  # 编辑块时保持它在网格里的位置
            if tile is not None:
                for group in self.cfg["groups"]:
                    if tile in group.get("tiles", []):
                        idx = group["tiles"].index(tile)
                        group["tiles"][idx] = new_tile  # 原位替换，保持分组结构
                        break
            else:
                if not self.cfg.get("groups"):
                    self.cfg["groups"] = [{"name": "默认", "tiles": []}]
                slots = self._tile_slot_map()
                target = None
                if isinstance(slot, int) and slot >= 0 and slot not in slots:
                    target = slot  # 点击的空白格
                if target is None:
                    target = (max(slots) + 1) if slots else 0  # 默认跟在最后一个块之后
                new_tile["slot"] = target
                self.cfg["groups"][-1].setdefault("tiles", []).append(new_tile)
            save_config(self.cfg)
            self.render()
            self.reload_hotkeys()
        dlg.destroy()

    # ---------------- 设置窗口 ----------------

    def open_settings(self):
        dlg = Gtk.Dialog(title="OneTap 设置", transient_for=self, modal=True)
        dlg.add_buttons("关闭", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(470, 340)
        box = dlg.get_content_area()
        box.set_border_width(14)
        box.set_spacing(10)

        lbl = Gtk.Label(label="快捷键、开机自启与通知样式")
        lbl.get_style_context().add_class("panel-title")
        lbl.set_halign(Gtk.Align.START)
        box.pack_start(lbl, False, False, 0)

        e_hotkey = self._shortcut_row(dlg, box, "呼出键",
                                      self.cfg.get("panel_hotkey", "Ctrl+Alt+Space"),
                                      "例如 Ctrl+Alt+Space")

        # 通知样式选择（无声音静音卡片的 8 款外观）
        style_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        style_row.pack_start(Gtk.Label(label="通知样式", width_chars=6), False, False, 0)
        style_combo = Gtk.ComboBoxText()
        for sid, spec in STYLE_SPECS.items():
            style_combo.append(sid, spec["label"])
        style_combo.set_active_id(self.cfg.get("notify_style", DEFAULT_STYLE))
        style_row.pack_start(style_combo, True, True, 0)
        box.pack_start(style_row, False, False, 0)

        chk_middle = Gtk.CheckButton(label="启用鼠标中键呼出（点击面板外自动隐藏）")
        chk_middle.set_active(bool(self.cfg.get("middle_click", True)))
        box.pack_start(chk_middle, False, False, 0)

        chk_follow = Gtk.CheckButton(label="面板跟随鼠标弹出（鼠标在哪里按就在哪里显示）")
        chk_follow.set_active(bool(self.cfg.get("follow_mouse", True)))
        box.pack_start(chk_follow, False, False, 0)

        chk_auto = Gtk.CheckButton(label="开机自启动（登录后后台常驻，随时用中键/快捷键呼出）")
        chk_auto.set_active(os.path.isfile(AUTOSTART_FILE))
        box.pack_start(chk_auto, False, False, 0)

        tip = Gtk.Label(label="呼出键与各功能块的快捷键均为全局生效（无需先打开面板）。\n"
                              "设置会立即保存并生效；选择通知样式后点「关闭」，下次提示即按新样式显示。")
        tip.set_line_wrap(True)
        tip.set_halign(Gtk.Align.START)
        box.pack_start(tip, False, False, 4)

        dlg.show_all()
        dlg.run()

        self.cfg["panel_hotkey"] = e_hotkey.get_text().strip()
        self.cfg["notify_style"] = style_combo.get_active_id() or DEFAULT_STYLE
        self.cfg["middle_click"] = chk_middle.get_active()
        self.cfg["follow_mouse"] = chk_follow.get_active()
        save_config(self.cfg)
        self.middle_click_enabled = chk_middle.get_active()

        # 开机自启开关：写/删 autostart 文件
        want_autostart = chk_auto.get_active()
        if want_autostart:
            os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
            content = (
                "[Desktop Entry]\nType=Application\nName=OneTap 面板\n"
                "Comment=自定义按钮面板与系统托盘\n"
                f'Exec="{SELF_PATH}" --start-hidden\n'
                "Icon=onetap-panel-icon\nTerminal=false\nCategories=Utility;\n"
                "StartupNotify=false\n"
            )
            with open(AUTOSTART_FILE, "w", encoding="utf-8") as f:
                f.write(content)
        elif os.path.isfile(AUTOSTART_FILE):
            try:
                os.remove(AUTOSTART_FILE)
            except OSError:
                pass

        self.reload_hotkeys()
        self.notify("面板设置已保存")
        dlg.destroy()

    def open_config_file(self):
        subprocess.Popen(["xdg-open", CONFIG_FILE],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def update_pin_ui(self):
        """同步固定按钮的高亮状态与提示文字。"""
        ctx = self.pin_btn.get_style_context()
        if self.pinned:
            ctx.add_class("head-btn-pinned")
            self.pin_btn.set_tooltip_text("已固定 · 点此取消固定")
        else:
            ctx.remove_class("head-btn-pinned")
            self.pin_btn.set_tooltip_text("固定面板（不自动消失）")
        if getattr(self, "tray_pin_item", None):
            self._syncing_pin = True
            try:
                self.tray_pin_item.set_active(self.pinned)
            finally:
                self._syncing_pin = False

    def toggle_pin(self):
        """切换固定状态：固定后点击面板外/执行按键块都不再自动隐藏。"""
        if getattr(self, "_syncing_pin", False):
            return
        self.pinned = not self.pinned
        self.cfg["pinned"] = self.pinned
        save_config(self.cfg)
        self.update_pin_ui()

    def toggle(self):
        if self.is_visible():
            if not self.pinned:
                self.hide()
        else:
            self.show_panel()

    def show_panel(self, *args):
        """呼出并置顶面板：默认跟随鼠标位置弹出，可在设置里关闭改用固定位置。

        中键呼出会传入 (root_x, root_y) 物理坐标；快捷键/托盘/命令行呼出则现查鼠标位置。
        """
        pos = None
        if len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], int):
            pos = (args[0], args[1])
        if self.cfg.get("follow_mouse", True):
            self._move_follow_mouse(pos[0] if pos else None, pos[1] if pos else None)
        else:
            self._restore_position()
        self.present()
        self.set_keep_above(True)

    def _notify_started(self):
        """静音告知用户程序已在后台启动，不弹出面板打扰。"""
        self.notify("OneTap 已启动，可以开始使用")
        return False

    def quit(self):
        self.stop_event.set()
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        Gtk.main_quit()


def signal_running(sig, must_have=None, must_not_have=None):
    if os.path.isfile(PID_FILE):
        try:
            with open(PID_FILE) as f:
                pid = int(f.read().strip())
            # 确认该 PID 确实是本面板进程，避免 PID 复用后误伤其他程序
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().decode("utf-8", errors="replace")
            if "onetap_panel.py" not in cmdline:
                os.remove(PID_FILE)
                return False
            if must_have and must_have not in cmdline:
                return False
            if must_not_have and must_not_have in cmdline:
                os.remove(PID_FILE)
                return False
            os.kill(pid, sig)
            return True
        except Exception:
            pass
    return False


def main():
    p = argparse.ArgumentParser(description="OneTap —— Cinnamon 自定义面板与系统托盘")
    p.add_argument("--toggle", action="store_true", help="显示/隐藏已运行的面板；未运行时则启动")
    p.add_argument("--show", action="store_true", help="呼出并显示已运行的面板；未运行时则启动")
    p.add_argument("--quit", action="store_true", help="彻底退出已运行的面板")
    p.add_argument("--start-hidden", action="store_true", help="启动后隐藏到后台常驻（配合鼠标中键呼出）")
    p.add_argument("--no-middle-click", action="store_true", help="关闭鼠标中键监听")
    p.add_argument("--reset-config", action="store_true", help="恢复默认配置")
    p.add_argument("--print-config", action="store_true", help="打印配置文件路径")
    args = p.parse_args()

    if args.print_config:
        print(CONFIG_FILE)
        return 0
    if args.reset_config:
        save_config(DEFAULT_CONFIG)
        print("已恢复默认配置：", CONFIG_FILE)
        return 0
    if args.quit:
        if signal_running(signal.SIGUSR2):
            return 0
        print("面板当前未运行。")
        return 0
    # 已常驻时再次从桌面图标启动：只弹静音提示，不显示面板
    if args.start_hidden:
        # 若后台仍是旧版（用 --toggle 启动、未注册 SIGRTMIN+1），先让它干净退出再重启新版
        signal_running(signal.SIGUSR2, must_not_have="--start-hidden")
        time.sleep(0.25)
        if signal_running(signal.SIGRTMIN + 1, must_have="--start-hidden"):
            return 0
    if args.show and signal_running(signal.SIGRTMIN):
        return 0
    if args.toggle and signal_running(signal.SIGUSR1):
        return 0

    for dep in ("xdotool", "xclip"):
        if not shutil.which(dep):
            sys.exit(f"缺少依赖：sudo apt install {dep} python3-gi gir1.2-gtk-3.0")

    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    panel = OneTapPanel(start_hidden=args.start_hidden, middle_click=not args.no_middle_click)
    signal.signal(signal.SIGUSR1, lambda _s, _f: GLib.idle_add(panel.toggle))
    signal.signal(signal.SIGUSR2, lambda _s, _f: GLib.idle_add(panel.quit))
    signal.signal(signal.SIGRTMIN, lambda _s, _f: GLib.idle_add(panel.show_panel))
    signal.signal(signal.SIGRTMIN + 1, lambda _s, _f: GLib.idle_add(panel._notify_started))
    if args.start_hidden:
        GLib.idle_add(panel._notify_started)
    try:
        Gtk.main()
    except KeyboardInterrupt:
        panel.quit()


if __name__ == "__main__":
    main()
