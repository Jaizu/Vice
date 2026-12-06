"""Global keyboard input on Windows, reported with Linux evdev key names.

Vice's config, UI and keyboard overlay all name keys the evdev way
("KEY_F9", "KEY_LEFTALT"). On Windows the keys come from a low-level keyboard
hook (WH_KEYBOARD_LL) instead of /dev/input, and this module translates each
virtual-key code to that same name, so nothing above it needs to know.

A low-level hook sees keys whichever window has focus, including games using
raw input, and never swallows them. One limit Windows imposes: while an
elevated (Run as administrator) window has focus, a hook in a normal process
gets nothing. Games that run elevated need Vice elevated too.
"""

from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes
from typing import Callable, Optional

log = logging.getLogger("vice.win_hotkey")

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
WM_QUIT = 0x0012
LLKHF_EXTENDED = 0x01
LLKHF_INJECTED = 0x10

# Virtual-key code → evdev name.
VK_TO_EVDEV: dict[int, str] = {
    0x08: "KEY_BACKSPACE", 0x09: "KEY_TAB", 0x0D: "KEY_ENTER", 0x13: "KEY_PAUSE",
    0x14: "KEY_CAPSLOCK", 0x1B: "KEY_ESC", 0x20: "KEY_SPACE",
    0x21: "KEY_PAGEUP", 0x22: "KEY_PAGEDOWN", 0x23: "KEY_END", 0x24: "KEY_HOME",
    0x25: "KEY_LEFT", 0x26: "KEY_UP", 0x27: "KEY_RIGHT", 0x28: "KEY_DOWN",
    0x2C: "KEY_SYSRQ", 0x2D: "KEY_INSERT", 0x2E: "KEY_DELETE",
    0x5B: "KEY_LEFTMETA", 0x5C: "KEY_RIGHTMETA", 0x5D: "KEY_COMPOSE",
    0x60: "KEY_KP0", 0x61: "KEY_KP1", 0x62: "KEY_KP2", 0x63: "KEY_KP3", 0x64: "KEY_KP4",
    0x65: "KEY_KP5", 0x66: "KEY_KP6", 0x67: "KEY_KP7", 0x68: "KEY_KP8", 0x69: "KEY_KP9",
    0x6A: "KEY_KPASTERISK", 0x6B: "KEY_KPPLUS", 0x6D: "KEY_KPMINUS",
    0x6E: "KEY_KPDOT", 0x6F: "KEY_KPSLASH",
    0x90: "KEY_NUMLOCK", 0x91: "KEY_SCROLLLOCK",
    0xA0: "KEY_LEFTSHIFT", 0xA1: "KEY_RIGHTSHIFT",
    0xA2: "KEY_LEFTCTRL", 0xA3: "KEY_RIGHTCTRL",
    0xA4: "KEY_LEFTALT", 0xA5: "KEY_RIGHTALT",
    0xAD: "KEY_MUTE", 0xAE: "KEY_VOLUMEDOWN", 0xAF: "KEY_VOLUMEUP",
    0xB0: "KEY_NEXTSONG", 0xB1: "KEY_PREVIOUSSONG", 0xB2: "KEY_STOPCD", 0xB3: "KEY_PLAYPAUSE",
    # US-layout punctuation; other layouts report the same physical keys.
    0xBA: "KEY_SEMICOLON", 0xBB: "KEY_EQUAL", 0xBC: "KEY_COMMA", 0xBD: "KEY_MINUS",
    0xBE: "KEY_DOT", 0xBF: "KEY_SLASH", 0xC0: "KEY_GRAVE",
    0xDB: "KEY_LEFTBRACE", 0xDC: "KEY_BACKSLASH", 0xDD: "KEY_RIGHTBRACE",
    0xDE: "KEY_APOSTROPHE", 0xE2: "KEY_102ND",
}
for _i in range(10):
    VK_TO_EVDEV[0x30 + _i] = f"KEY_{_i}"
for _i in range(26):
    VK_TO_EVDEV[0x41 + _i] = f"KEY_{chr(0x41 + _i)}"
for _i in range(24):
    VK_TO_EVDEV[0x70 + _i] = f"KEY_F{_i + 1}"


def evdev_name(vk: int, extended: bool) -> Optional[str]:
    if vk == 0x0D and extended:
        return "KEY_KPENTER"
    return VK_TO_EVDEV.get(vk)


def all_key_names() -> list[str]:
    return sorted(set(VK_TO_EVDEV.values()) | {"KEY_KPENTER"})


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
_user32.CallNextHookEx.restype = LRESULT
_user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
_user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
_user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class KeyboardHook:
    """Run a WH_KEYBOARD_LL hook on its own thread.

    `callback(name, down, repeat)` is called on the hook thread for every key
    Vice has a name for; keep it short (hand off to the event loop), since
    Windows drops a hook that takes too long.
    """

    def __init__(self, callback: Callable[[str, bool, bool], None]) -> None:
        self._callback = callback
        self._thread: Optional[threading.Thread] = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._error: Optional[str] = None
        self._down: set[int] = set()
        self._proc = HOOKPROC(self._hook_proc)  # kept alive for the hook's life

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="vice-keyboard-hook", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        if self._error:
            raise OSError(self._error)

    def stop(self) -> None:
        if self._thread and self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            self._thread.join(timeout=2)
        self._thread = None

    def _hook_proc(self, n_code: int, w_param: int, l_param: int) -> int:
        if n_code == 0:
            try:
                info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                name = evdev_name(info.vkCode, bool(info.flags & LLKHF_EXTENDED))
                if name:
                    down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    repeat = down and info.vkCode in self._down
                    if down:
                        self._down.add(info.vkCode)
                    else:
                        self._down.discard(info.vkCode)
                    self._callback(name, down, repeat)
            except Exception:
                log.exception("Keyboard hook callback raised")
        return _user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _run(self) -> None:
        self._thread_id = _kernel32.GetCurrentThreadId()
        hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, _kernel32.GetModuleHandleW(None), 0)
        if not hook:
            self._error = f"SetWindowsHookExW failed (error {ctypes.get_last_error()})"
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        try:
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            _user32.UnhookWindowsHookEx(hook)
