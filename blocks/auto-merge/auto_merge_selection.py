#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
选中文本、松开鼠标左键即自动整理（删除空格与换行）—— Linux 版。

实现步骤：
  单实例：再次运行则停止旧监视
  启动 / 停止提示：「开始监视选中文字」 / 「已停止监视选中文字」
  X11 RECORD 扩展监听鼠标左键按下与松开，记录按下坐标
  坐标未变化（纯点击）则跳过
  读取 X11 PRIMARY selection
  删除 " " / \t / \n / \r -> basic_strip()
  写回 CLIPBOARD + xdotool Ctrl+V 原地替换

无需按任何快捷键：选中一段文本，松开鼠标左键即自动整理。
仅支持 X11 会话（Linux Mint Cinnamon 默认即 X11）。
"""

import argparse
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

try:
    from Xlib import X, display
    from Xlib.ext import record
    from Xlib.protocol import rq
except ImportError:
    sys.exit("缺少 python3-xlib，请执行：sudo apt install python3-xlib xclip xdotool")

try:
    from reflow_txt import basic_strip, extended_strip, reflow_text
except ImportError:
    def basic_strip(t):
        return t.translate(str.maketrans("", "", " \t\n\r"))

    def extended_strip(t):
        import re
        return re.sub(r"[\s\u00a0\u3000\u200b\u200c\u200d\u2060\ufeff]+", "", t)

    def reflow_text(t, sep="\n\n"):
        return basic_strip(t)

try:
    from quiet_notify import notify as quiet_notify
except ImportError:
    quiet_notify = None

STATE_DIR = os.path.expanduser("~/.local/share/auto-merge-selection")
PID_FILE = os.path.join(STATE_DIR, "pid")

# 默认只在这些文本编辑器中生效，避免在 PDF 阅读器/浏览器里误粘贴
DEFAULT_ALLOWED_CLASSES = [
    "xed", "gedit", "gnome-text-editor", "mousepad", "pluma", "leafpad",
    "geany", "kate", "kwrite", "code", "sublime_text", "libreoffice",
    "soffice", "pycharm", "idea", "eclipse", "kdevelop",
    "nextpad", "notepadqq", "notepad", "vim", "nano", "emacs",
]


def notify(msg, enabled=True):
    """无声弹窗提示，不调用带声音的系统通知。"""
    if enabled and quiet_notify is not None:
        quiet_notify(msg, 1800)


def get_pid():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def is_alive(pid):
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def remove_pid_file():
    try:
        if get_pid() == os.getpid():
            os.remove(PID_FILE)
    except OSError:
        pass


def active_window_class():
    """读取当前活动窗口的 WM_CLASS（xdotool 无 getwindowclassname，须用 xprop）。"""
    try:
        wid = subprocess.run(
            ["xdotool", "getactivewindow"], capture_output=True, text=True,
        )
        if wid.returncode != 0 or not wid.stdout.strip():
            return ""
        r = subprocess.run(
            ["xprop", "-id", wid.stdout.strip(), "WM_CLASS"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return ""
        # WM_CLASS(STRING) = "Nextpad++", "Nextpad++" -> "nextpad++, nextpad++"
        return " ".join(re.findall(r'"([^"]*)"', r.stdout)).lower()
    except OSError:
        return ""


def get_selection(selection_name):
    r = subprocess.run(
        ["xclip", "-selection", selection_name, "-o", "-t", "UTF8_STRING"],
        capture_output=True,
    )
    return r.stdout.decode("utf-8", errors="replace") if r.returncode == 0 else ""


def set_clipboard(text):
    p = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    p.communicate(text.encode("utf-8"))


def xdotool_key(key):
    subprocess.run(
        ["xdotool", "key", "--clearmodifiers", "--delay", "12", key],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


class StopRequested(Exception):
    """收到 SIGTERM，主动结束监视循环以优雅释放 RECORD 上下文。"""


class AutoMerger:
    def __init__(self, args):
        self.args = args
        self.allowed = [c.lower() for c in DEFAULT_ALLOWED_CLASSES] + [c.lower() for c in args.allow]
        self.dpy = display.Display()
        self.record_dpy = display.Display()
        self.events = queue.Queue()
        self.press_pos = None
        self.press_time = 0
        self.ctx = None
        self.started = False
        self.stopped_by_signal = False

    def _on_sigterm(self, _signum, _frame):
        self.stopped_by_signal = True
        raise StopRequested()

    def _callback(self, reply):
        if reply.category != record.FromServer or reply.client_swapped:
            return
        if not len(reply.data) or reply.data[0] < 2:
            return
        data = reply.data
        while len(data):
            event, data = rq.EventField(None).parse_binary_value(
                data, self.record_dpy.display, None, None
            )
            if event.type in (X.ButtonPress, X.ButtonRelease) and event.detail == 1:
                self.events.put((event.type, event.root_x, event.root_y, event.time))

    def _start_recorder(self):
        if not self.record_dpy.has_extension("RECORD"):
            sys.exit("X11 服务器未启用 RECORD 扩展，无法监听鼠标事件")
        self.ctx = self.record_dpy.record_create_context(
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
        t = threading.Thread(
            target=lambda: self.record_dpy.record_enable_context(self.ctx, self._callback),
            daemon=True,
        )
        t.start()

    def _clean(self, text):
        if self.args.reflow:
            return reflow_text(text)
        if self.args.extended:
            return extended_strip(text)
        return basic_strip(text)

    def _handle_release(self, rx, ry):
        if self.press_pos is None:
            return
        px, py = self.press_pos
        self.press_pos = None
        # 等价于 mouseLocation == newLocation：纯点击不处理
        if abs(rx - px) <= self.args.threshold and abs(ry - py) <= self.args.threshold:
            return
        if not self.args.any_window:
            cls = active_window_class()
            if cls and not any(allowed in cls for allowed in self.allowed):
                return
            if not cls:
                return
        # 等选区所有权稳定后读取 PRIMARY selection
        time.sleep(0.10)
        text = get_selection("primary")
        if not text or text.isspace():
            return
        result = self._clean(text)
        if result == text or not result:
            return
        if self.args.dry_run:
            print("--- 将替换 ---\n" + result + "\n-------------", flush=True)
            return
        old_clipboard = get_selection("clipboard")
        set_clipboard(result)
        time.sleep(0.06)
        xdotool_key("ctrl+v")
        if not self.args.keep_clipboard:
            time.sleep(0.25)
            set_clipboard(old_clipboard)

    def run(self):
        # SIGTERM 时主动抛出 StopRequested，确保释放 RECORD 上下文、不留僵尸监听
        prev_handler = signal.signal(signal.SIGTERM, self._on_sigterm)
        try:
            self._start_recorder()
            self.started = True
            print("开始监视选中文字（松开鼠标左键即自动整理；再次运行本命令可停止）", flush=True)
            notify("开始监视选中文字", self.args.notify)
            while True:
                try:
                    ev_type, x, y, _ = self.events.get(timeout=0.2)
                except queue.Empty:
                    continue
                if ev_type == X.ButtonPress:
                    self.press_pos = (x, y)
                    self.press_time = time.time()
                elif ev_type == X.ButtonRelease:
                    self._handle_release(x, y)
        except (KeyboardInterrupt, StopRequested):
            pass
        finally:
            signal.signal(signal.SIGTERM, prev_handler)
            if self.ctx is not None:
                self.record_dpy.record_disable_context(self.ctx)
                self.record_dpy.record_free_context(self.ctx)
            # PID 文件与「已停止」通知统一由 main() 处理，避免一次开关发两条通知


def main():
    p = argparse.ArgumentParser(description="选中文本、松开鼠标即自动删除空格与换行（OneTap 文本动作）")
    p.add_argument("--toggle", action="store_true", default=True, help="再次运行时停止旧实例（默认）")
    p.add_argument("--daemon", action="store_true", help="仅启动；若已在运行则直接退出（适合开机自启）")
    p.add_argument("--any-window", action="store_true", help="在所有程序中生效（默认仅文本编辑器，避免误粘贴）")
    p.add_argument("--allow", action="append", default=[], help="追加允许生效的窗口 WM_CLASS，可多次使用")
    p.add_argument("--extended", action="store_true", help="额外删除全角空格、NBSP、零宽字符")
    p.add_argument("--reflow", action="store_true", help="智能还原自然段落，保留真正的段落分隔")
    p.add_argument("--dry-run", action="store_true", help="只打印整理结果，不实际替换")
    p.add_argument("--keep-clipboard", action="store_true", help="粘贴后保留清理后的文本在剪贴板中")
    p.add_argument("--no-notify", action="store_true", help="不显示桌面通知")
    p.add_argument("--threshold", type=int, default=6, help="判定为拖选的最小鼠标位移像素，默认 6")
    args = p.parse_args()
    args.notify = not args.no_notify

    if os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        sys.exit("本工具依赖 X11 RECORD 扩展；请注销后在登录界面选择 Cinnamon (X11) 会话。")
    for cmd in ("xclip", "xdotool", "xprop"):
        if not shutil.which(cmd):
            sys.exit(f"缺少依赖 {cmd}，请执行：sudo apt install xclip xdotool x11-utils python3-xlib")

    old = get_pid()
    if is_alive(old):
        if args.daemon:
            return 0
        # 真正的「开关」：已在监视时只停止，不再启动新实例
        os.kill(old, signal.SIGTERM)
        for _ in range(20):  # 等旧实例释放 RECORD 上下文，通常只需几毫秒
            if not is_alive(old):
                break
            time.sleep(0.02)
        try:  # 清理旧实例的 PID 文件（此时当前进程不是文件里的 PID）
            if get_pid() == old:
                os.remove(PID_FILE)
        except OSError:
            pass
        notify("已停止监视选中文字", args.notify)
        return 0

    os.makedirs(STATE_DIR, exist_ok=True)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    merger = AutoMerger(args)
    try:
        merger.run()
    finally:
        remove_pid_file()
        # 被下一次点击 SIGTERM 停止时，通知由发起停止的进程发送，避免重复弹窗
        if merger.started and not merger.stopped_by_signal:
            notify("已停止监视选中文字", args.notify)
    return 0


if __name__ == "__main__":
    sys.exit(main())
