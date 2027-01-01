#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X11 全局快捷键引擎（供 onetap_panel.py 使用）。

支持把任意组合键绑定到动作，例如：
    Ctrl+Alt+Space   呼出/收起面板
    Ctrl+Alt+Z       执行「繁简标点整理」块
兼容 xdotool 风格（Ctrl+Alt+Z、Alt+F2、Super+E）与
Cinnamon/dconf 风格（<Primary><Alt>space）。

实现：独立后台线程 + 独立 Xlib Display 连接，root.grab_key() 主动抓取，
事件经队列交给 GTK 主线程处理（避免跨线程调用 GTK）。支持动态重载绑定。
"""

import queue
import re
import threading

try:
    from Xlib import X, XK, display
except ImportError:
    X = XK = display = None

# 忽略 NumLock / CapsLock 这类不影响组合含义的修饰位
IGNORE_MASKS = getattr(X, "Mod2Mask", 0) | getattr(X, "LockMask", 0) if X else 0

MOD_MAP = {
    "ctrl": "Control", "control": "Control", "primary": "Control",
    "alt": "Mod1", "mod1": "Mod1", "meta": "Mod1",
    "shift": "Shift",
    "super": "Mod4", "mod4": "Mod4", "win": "Mod4", "cmd": "Mod4",
}

MOD_LABEL = {"Control": "Ctrl", "Mod1": "Alt", "Shift": "Shift", "Mod4": "Super"}
MOD_XMASK = {
    "Control": lambda: X.ControlMask,
    "Mod1": lambda: X.Mod1Mask,
    "Shift": lambda: X.ShiftMask,
    "Mod4": lambda: X.Mod4Mask,
}

# 常见键的同义名
KEY_ALIAS = {
    "esc": "Escape", "return": "Return", "enter": "Return",
    "space": "space", "tab": "Tab", "backspace": "BackSpace",
    "del": "Delete", "ins": "Insert", "pgup": "Prior", "pgdn": "Next",
    "pageup": "Prior", "pagedown": "Next", "home": "Home", "end": "End",
}


def parse_hotkey(spec, dpy=None):
    """解析快捷键字符串 -> (canonical_str, mask, keycode)。

    无法解析或 X11 无此键码时抛出 ValueError。
    """
    if not spec or not isinstance(spec, str):
        raise ValueError("快捷键为空")
    if display is None:
        raise ValueError("缺少 python3-xlib，无法使用全局快捷键")

    # 统一拆出修饰键与主键：兼容 <Primary><Alt>space 与 Ctrl+Alt+Z
    tokens = re.findall(r"<([^>]+)>|([^+<>\s]+)", spec.strip())
    mods, key_token = [], None
    for angle, plain in tokens:
        tok = (angle or plain).strip()
        if not tok:
            continue
        low = tok.lower()
        if low in MOD_MAP:
            m = MOD_MAP[low]
            if m not in mods:
                mods.append(m)
        else:
            key_token = tok

    if not key_token:
        raise ValueError(f"快捷键缺少主键：{spec}")
    key_name = KEY_ALIAS.get(key_token.lower(), key_token)
    if len(key_name) == 1 and key_name.isalpha():
        key_name = key_name.lower()  # 字母统一用小写 keysym，由 Shift 修饰位区分

    keysym = XK.string_to_keysym(key_name)
    if keysym == 0 and len(key_name) == 1:
        keysym = XK.string_to_keysym(key_name.upper())
    if keysym == 0:
        raise ValueError(f"无法识别的键名：{key_token}")

    dpy = dpy or display.Display()
    keycode = dpy.keysym_to_keycode(keysym)
    if not keycode:
        raise ValueError(f"当前键盘布局无此键码：{key_token}")

    mask = 0
    for m in mods:
        mask |= MOD_XMASK[m]()
    canonical = "+".join([MOD_LABEL[m] for m in ("Control", "Mod1", "Shift", "Mod4") if m in mods] + [key_name])
    return canonical, mask, keycode


def format_keyval_name(key_name):
    """把 Gdk.keyval_name 的结果转成规范的显示名（用于录制快捷键）。"""
    if not key_name:
        return ""
    if len(key_name) == 1 and key_name.isalpha():
        return key_name.upper()
    return KEY_ALIAS.get(key_name.lower(), key_name)


class HotkeyManager:
    """管理一组全局快捷键。bindings: {canonical_or_spec: callback}。"""

    def __init__(self, on_error=None):
        self._lock = threading.Lock()
        self._bindings = {}          # (mask, keycode) -> callback
        self._display = None
        self._stop = threading.Event()
        self._events = queue.Queue()
        self._thread = None
        self.on_error = on_error

    def _effective_masks(self, mask):
        """NumLock/CapsLock 开关也应触发同一快捷键，故同时抓取掩码组合。"""
        base = mask & ~IGNORE_MASKS
        masks = [base]
        if IGNORE_MASKS:
            for extra in (X.Mod2Mask, X.LockMask, X.Mod2Mask | X.LockMask):
                v = base | extra
                if v not in masks:
                    masks.append(v)
        return masks

    def _ungrab_all(self):
        if not self._display:
            return
        root = self._display.screen().root
        for mask, keycode in list(self._bindings.keys()):
            for m in self._effective_masks(mask):
                try:
                    root.ungrab_key(keycode, m)
                except Exception:
                    pass

    def _grab_all(self):
        if not self._display:
            return
        root = self._display.screen().root
        failed = []
        for (mask, keycode), cb in self._bindings.items():
            ok = False
            for m in self._effective_masks(mask):
                try:
                    root.grab_key(keycode, m, True, X.GrabModeAsync, X.GrabModeAsync)
                    ok = True
                except Exception:
                    pass
            if not ok:
                failed.append((mask, keycode))
        try:
            self._display.sync()
        except Exception:
            pass
        for mask, keycode in failed:
            cb = self._bindings.get((mask, keycode))
            with self._lock:
                self._bindings.pop((mask, keycode), None)
            if self.on_error:
                key_name = self._display.keycode_to_keysym(keycode, 0)
                self.on_error(f"快捷键被其他程序占用，未能注册：{key_name}（掩码 {mask}）")

    def reload(self, bindings):
        """重新设置绑定字典 {hotkey_spec: callback}。"""
        if display is None:
            return False
        with self._lock:
            if self._display is None:
                try:
                    self._display = display.Display()
                except Exception as e:
                    if self.on_error:
                        self.on_error(f"无法连接 X11：{e}")
                    return False
            self._ungrab_all()
            new_map = {}
            for spec, cb in bindings.items():
                if not spec:
                    continue
                try:
                    canonical, mask, keycode = parse_hotkey(spec, self._display)
                    new_map[(mask, keycode)] = cb
                except ValueError as e:
                    if self.on_error:
                        self.on_error(str(e))
            self._bindings = new_map
            self._grab_all()
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return True

    def _loop(self):
        try:
            d = self._display
            while not self._stop.is_set():
                if d.pending_events():
                    e = d.next_event()
                    if e.type == X.KeyPress:
                        state = e.state & ~IGNORE_MASKS
                        with self._lock:
                            cb = self._bindings.get((state, e.detail))
                        if cb:
                            self._events.put(cb)
                else:
                    self._stop.wait(0.05)
        except Exception as e:
            if self.on_error:
                self.on_error(f"快捷键监听中断：{e}")

    def drain(self):
        """在 GTK 主线程中定期调用，消费已触发的回调。"""
        while True:
            try:
                cb = self._events.get_nowait()
            except queue.Empty:
                break
            try:
                cb()
            except Exception as e:
                if self.on_error:
                    self.on_error(f"快捷键动作执行失败：{e}")

    def stop(self):
        with self._lock:
            self._ungrab_all()
        self._stop.set()
