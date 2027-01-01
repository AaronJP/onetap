#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OneTap 静音提示卡片：替代系统通知，无声音、不进通知中心、自动淡出。

支持多种通知样式，可在「系统托盘 → 设置 → 通知样式」中切换，
或由环境变量 ONETAP_NOTIFY_STYLE / 配置文件 panel.json 的 notify_style 指定。

用法：
    from quiet_notify import notify
    notify("块合并完成")
    notify("块合并完成", style="apple")

    python3 quiet_notify.py "内容" [毫秒] [样式]

环境变量 ONETAP_QUIET=1 时完全静默（由块级「通知」开关控制）。
"""

import argparse
import json
import os
import subprocess
import sys

PID_FILE = os.path.expanduser("~/.cache/onetap-panel/toast.pid")
CONFIG_FILE = os.path.expanduser("~/.config/onetap-panel/panel.json")
DEFAULT_DURATION = 2200
MARGIN = 18  # 给卡片阴影留出的透明边距
DEFAULT_STYLE = "apple"

# 消息排版：短消息尽量单行展示，不折行、不撑高卡片；
# 只有超过阈值（按显示宽度计，中文/全角算 2，英文算 1，约 20 个汉字或 40 个英文字符）
# 或显式包含换行符时，才开启换行并限制每行字数。
SINGLE_LINE_MAX_COLUMNS = 40
WRAP_MAX_CHARS = 24


def _display_width(text):
    """按终端列宽估算字符串视觉宽度：中日韩/全角算 2，其余算 1。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text)


# 6 款可选通知样式：id -> 配置，配色统一沿用 OneTap 雾蓝灰气质
STYLE_SPECS = {
    "apple": {
        "label": "Apple 毛玻璃", "dark": False, "radius": 18,
        "bg": (0.98, 0.99, 1.00, 0.94), "border": (1.00, 1.00, 1.00, 0.95),
        "shadow": 0.13, "top_gloss": False, "top_bar": False,
        "icon": False, "badge": False, "title": "OneTap",
        "title_color": "#8798b0", "body_color": "#20324e", "body_bold": True,
        "close": True, "close_color": "#aab6c8", "check": False, "dot": False,
    },
    "ios": {
        "label": "iOS 横幅", "dark": False, "radius": 22,
        "bg": (1.00, 1.00, 1.00, 0.99), "border": (0.90, 0.93, 0.97, 0.90),
        "shadow": 0.11, "top_gloss": False, "top_bar": False,
        "icon": False, "badge": False, "title": "OneTap",
        "title_color": "#8c9cb6", "body_color": "#1e2c44", "body_bold": True,
        "close": True, "close_color": "#b0bccf", "check": False, "dot": False,
    },
    "outline": {
        "label": "极简描边轻语", "dark": False, "radius": 14,
        "bg": (1.00, 1.00, 1.00, 0.99), "border": (0.85, 0.89, 0.94, 1.00),
        "shadow": 0.07, "top_gloss": False, "top_bar": False,
        "icon": False, "badge": False, "title": None,
        "title_color": None, "body_color": "#344560", "body_bold": False,
        "close": False, "close_color": None, "check": True, "dot": False,
    },
    "fluent": {
        "label": "Fluent 轻卡", "dark": False, "radius": 10,
        "bg": (1.00, 1.00, 1.00, 1.00), "border": (0.87, 0.90, 0.95, 1.00),
        "shadow": 0.12, "top_gloss": False, "top_bar": True,
        "icon": False, "badge": False, "title": "OneTap",
        "title_color": "#7d90ac", "body_color": "#22324e", "body_bold": True,
        "close": True, "close_color": "#aab6c8", "check": False, "dot": False,
    },
    "cloud": {
        "label": "云白磨砂", "dark": False, "radius": 18,
        "bg": (1.00, 1.00, 1.00, 0.99), "border": (0.88, 0.91, 0.95, 1.00),
        "shadow": 0.12, "top_gloss": False, "top_bar": False,
        "icon": True, "badge": True, "title": "OneTap",
        "title_color": "#788ca8", "body_color": "#243652", "body_bold": True,
        "close": True, "close_color": "#aab6c8", "check": False, "dot": False,
    },
    "night": {
        "label": "深夜玻璃", "dark": True, "radius": 18,
        "bg": (0.13, 0.18, 0.25, 0.97), "border": (1.00, 1.00, 1.00, 0.16),
        "shadow": 0.20, "top_gloss": True, "top_bar": False,
        "icon": True, "badge": False, "title": "OneTap",
        "title_color": "#96b6e6", "body_color": "#f8fbff", "body_bold": True,
        "close": True, "close_color": "#9bacbf", "check": False, "dot": False,
    },
}


def _style_from_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            s = json.load(f).get("notify_style")
        if s in STYLE_SPECS:
            return s
    except (OSError, ValueError, AttributeError):
        pass
    return DEFAULT_STYLE


def resolve_style(style=None):
    """优先级：显式参数 > 环境变量 > 配置文件 > 默认。"""
    s = style or os.environ.get("ONETAP_NOTIFY_STYLE") or _style_from_config()
    return s if s in STYLE_SPECS else DEFAULT_STYLE


def _is_toast(pid):
    """确认目标进程确实是本提示弹窗，避免误杀复用 PID 的其他程序。"""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return b"quiet_notify.py" in f.read()
    except OSError:
        return False


def _stop_previous():
    """同一时刻只保留一条提示，新提示替换旧提示。"""
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            old = int(f.read().strip())
        if old > 0 and old != os.getpid() and _is_toast(old):
            os.kill(old, 15)
    except (OSError, ValueError):
        pass


def notify(msg, duration=DEFAULT_DURATION, enabled=True, style=None):
    """异步弹出一条无声提示；enabled=False 或 ONETAP_QUIET=1 时不弹。"""
    if not enabled or not msg or os.environ.get("ONETAP_QUIET") == "1":
        return
    _stop_previous()
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--show",
             str(msg), str(duration), resolve_style(style)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _rounded_rect(cr, x, y, w, h, r):
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -1.5707963, 0)
    cr.arc(x + w - r, y + h - r, r, 0, 1.5707963)
    cr.arc(x + r, y + h - r, r, 1.5707963, 3.1415926)
    cr.arc(x + r, y + r, r, 3.1415926, 4.7123889)
    cr.close_path()


def show(msg, duration=DEFAULT_DURATION, style=None):
    """子进程入口：在屏幕右下角绘制所选样式的提示卡片，淡入后自动淡出退出。"""
    import cairo
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Pango", "1.0")
    from gi.repository import Gdk, GLib, Gtk, Pango

    spec = STYLE_SPECS[resolve_style(style)]
    dark = spec["dark"]

    os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    win = Gtk.Window(type=Gtk.WindowType.POPUP)
    win.set_decorated(False)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_keep_above(True)
    win.set_type_hint(Gdk.WindowTypeHint.TOOLTIP)
    win.set_app_paintable(True)
    visual = win.get_screen().get_rgba_visual()
    if visual:
        win.set_visual(visual)

    outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
    outer.set_border_width(MARGIN)
    win.add(outer)

    pad_x = 13 if spec["title"] else (12 if spec["icon"] else 16)
    pad_y = 9 if spec["title"] else 8
    content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
    inner.set_margin_left(pad_x)
    inner.set_margin_right(pad_x)
    inner.set_margin_top(pad_y)
    inner.set_margin_bottom(pad_y)
    inner.pack_start(content, True, True, 0)
    card = Gtk.EventBox()
    card.add(inner)
    outer.pack_start(card, True, True, 0)

    def color(c):
        return Gdk.Color.parse(c)[1]

    if spec["icon"]:
        if spec["badge"]:
            # 图标底圆与图标本身绑定：固定 26×26、垂直居中，按短边画严格正圆，
            # 不随卡片/文字行高拉伸（旧版用 CSS border-radius 会被整行高度拉成长椭圆）。
            badge = Gtk.EventBox()
            badge.set_size_request(26, 26)
            badge.set_valign(Gtk.Align.CENTER)

            def _badge_draw(_w, cr):
                bw, bh = _w.get_allocated_width(), _w.get_allocated_height()
                r = max(0.0, min(bw, bh) / 2.0 - 0.5)
                cr.set_source_rgb(0.929, 0.949, 0.976)  # #edf2f9
                cr.arc(bw / 2.0, bh / 2.0, r, 0, 2 * 3.1415926535)
                cr.fill()
                return False

            badge.connect("draw", _badge_draw)
            bimg = Gtk.Image.new_from_icon_name("onetap-panel-icon", Gtk.IconSize.BUTTON)
            bimg.set_pixel_size(16)
            bimg.set_valign(Gtk.Align.CENTER)
            badge.add(bimg)
            content.pack_start(badge, False, False, 0)
        else:
            img = Gtk.Image.new_from_icon_name("onetap-panel-icon", Gtk.IconSize.BUTTON)
            img.set_pixel_size(20)
            img.set_valign(Gtk.Align.CENTER)
            content.pack_start(img, False, False, 0)

    text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
    if spec["title"]:
        title = Gtk.Label(label=spec["title"])
        title.set_halign(Gtk.Align.START)
        title.modify_fg(Gtk.StateType.NORMAL, color(spec["title_color"]))
        title.modify_font(Pango.FontDescription("Sans 8"))
        text_box.pack_start(title, False, False, 0)

    body = Gtk.Label(label=msg)
    body.set_halign(Gtk.Align.START)
    # 短消息关闭换行、按内容自然宽度单行展示；仅超长或含显式换行时才折行
    if "\n" in msg or _display_width(msg) > SINGLE_LINE_MAX_COLUMNS:
        body.set_line_wrap(True)
        body.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body.set_max_width_chars(WRAP_MAX_CHARS)
    else:
        body.set_line_wrap(False)
    body.modify_fg(Gtk.StateType.NORMAL, color(spec["body_color"]))
    body.modify_font(Pango.FontDescription("Sans 11" if spec["body_bold"] else "Sans 10.5"))
    text_box.pack_start(body, False, False, 0)
    content.pack_start(text_box, True, True, 0)

    if spec["check"]:
        chk = Gtk.Label(label="✓")
        chk.modify_fg(Gtk.StateType.NORMAL, color("#8ec48e" if dark else "#6e92c4"))
        chk.modify_font(Pango.FontDescription("Sans Bold 11"))
        chk.set_margin_left(4)
        content.pack_start(chk, False, False, 0)
    elif spec["dot"]:
        dot = Gtk.Label(label="●")
        dot.modify_fg(Gtk.StateType.NORMAL, color("#7e9ac0"))
        dot.modify_font(Pango.FontDescription("Sans 6"))
        dot.set_margin_left(4)
        content.pack_start(dot, False, False, 0)

    def on_draw(_widget, cr):
        w, h = win.get_allocated_width(), win.get_allocated_height()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        x, y = MARGIN, MARGIN
        cw, ch = w - 2 * MARGIN, h - 2 * MARGIN
        r = spec["radius"]
        sh = spec["shadow"]
        for dy, k in ((7, 0.55), (4, 0.75), (2, 1.0)):
            _rounded_rect(cr, x, y + dy, cw, ch, r)
            cr.set_source_rgba(0.04, 0.07, 0.14, sh * k)
            cr.fill()
        _rounded_rect(cr, x, y, cw, ch, r)
        cr.set_source_rgba(*spec["bg"])
        cr.fill_preserve()
        cr.set_source_rgba(*spec["border"])
        cr.set_line_width(1)
        cr.stroke()
        if spec["top_gloss"]:
            cr.save()
            _rounded_rect(cr, x, y, cw, ch, r)
            cr.clip()
            cr.set_source_rgba(1, 1, 1, 0.16)
            cr.set_line_width(1)
            cr.move_to(x + 18, y + 1)
            cr.line_to(x + cw - 18, y + 1)
            cr.stroke()
            cr.restore()
        if spec["top_bar"]:
            cr.save()
            _rounded_rect(cr, x, y, cw, ch, r)
            cr.clip()
            cr.set_source_rgba(0.43, 0.57, 0.77, 1.00)
            cr.rectangle(x, y, 44, 3)
            cr.fill()
            cr.restore()
        return False

    win.connect("draw", on_draw)
    win.show_all()
    # 某些 WM 会把 TOOLTIP 窗口拉高，按内容自然尺寸锁定，避免卡片下方大片空白
    nat = win.get_preferred_size()[1]
    if nat.width > 0 and nat.height > 0:
        win.set_size_request(nat.width, nat.height)
        win.resize(nat.width, nat.height)

    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() or display.get_monitor(0)
    geo = monitor.get_geometry()
    w, h = win.get_size()
    win.move(geo.x + geo.width - w - 20, geo.y + geo.height - h - 76)

    step = [0.0]

    def fade_in():
        step[0] = min(1.0, step[0] + 0.2)
        win.set_opacity(step[0])
        return step[0] < 1.0

    GLib.timeout_add(30, fade_in)
    GLib.timeout_add(max(600, duration), Gtk.main_quit)
    Gtk.main()
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            if f.read().strip() == str(os.getpid()):
                os.remove(PID_FILE)
    except OSError:
        pass


def main():
    p = argparse.ArgumentParser(description="OneTap 静音提示卡片")
    p.add_argument("--show", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("message", nargs="?")
    p.add_argument("duration", nargs="?", type=int, default=DEFAULT_DURATION)
    p.add_argument("style", nargs="?", default=None)
    args = p.parse_args()
    if args.show:
        show(args.message or "", args.duration, args.style)
    else:
        notify(args.message or "", args.duration, style=args.style)
    return 0


if __name__ == "__main__":
    sys.exit(main())
