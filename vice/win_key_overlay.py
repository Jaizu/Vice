"""The keyboard overlay on Windows: a layered, click-through, always-on-top
window drawn with the same cairo code as the Linux one.

Speaks the same protocol as key_overlay (JSON lines on stdin, events on
stdout), so overlay_host runs it unchanged. Each frame is drawn by
key_overlay.draw into a cairo ARGB32 surface, whose premultiplied BGRA bytes
are exactly what UpdateLayeredWindow wants, so edges stay anti-aliased over
whatever is behind them.

The window is an ordinary topmost one: Desktop Duplication captures it like
anything else on screen, which is the point for streams and clips. Over an
exclusive-fullscreen game nothing can be drawn; borderless works.
"""

from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
import time
import traceback
from ctypes import wintypes

from .key_overlay import EDGE, PRESETS, PRESS_MS, RELEASE_MS, draw, panel_size, ramp_for
from .keys import DEFAULT_KEY_LAYOUT, normalize_key_layout

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
GWL_EXSTYLE = -20
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x2, 0x1, 0x10
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_TIMER = 0x0113
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_MOUSEMOVE = 0x0200
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_APP_MESSAGE = 0x8000 + 1
ULW_ALPHA = 0x2
AC_SRC_OVER, AC_SRC_ALPHA = 0x0, 0x1
TIMER_ID = 1
SPI_GETWORKAREA = 0x0030

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID)
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
user32.UpdateLayeredWindow.argtypes = (
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE),
    wintypes.HDC, ctypes.POINTER(wintypes.POINT), wintypes.COLORREF, ctypes.POINTER(BLENDFUNCTION),
    wintypes.DWORD)
user32.GetDC.argtypes = (wintypes.HWND,)
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID)
user32.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
user32.GetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT)
user32.SetCapture.argtypes = (wintypes.HWND,)
user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
user32.SystemParametersInfoW.argtypes = (wintypes.UINT, wintypes.UINT, wintypes.LPVOID, wintypes.UINT)
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.DestroyWindow.argtypes = (wintypes.HWND,)
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
gdi32.CreateCompatibleDC.argtypes = (wintypes.HDC,)
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateDIBSection.argtypes = (wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD)
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
gdi32.DeleteDC.argtypes = (wintypes.HDC,)
kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def emit(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def _work_area() -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


class WinOverlay:
    def __init__(self) -> None:
        import cairo
        self.cairo = cairo
        self.scheme = ramp_for("")
        self.scale = 1.0
        self.position = "bottom-left"
        self.custom = (EDGE, EDGE)
        self.layout = DEFAULT_KEY_LAYOUT
        self.hidden: frozenset[str] = frozenset()
        self.moving = False
        self.down: dict[str, bool] = {}
        self.progress: dict[str, float] = {}
        self.animating = False
        self.last_tick = 0.0
        self.drag_from: tuple[int, int] | None = None
        self.inbox: queue.Queue = queue.Queue()
        self._proc = WNDPROC(self._wndproc)

        hinst = kernel32.GetModuleHandleW(None)
        cls = WNDCLASSW()
        cls.lpfnWndProc = self._proc
        cls.hInstance = hinst
        cls.lpszClassName = "ViceKeyOverlay"
        user32.RegisterClassW(ctypes.byref(cls))
        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        width, height = panel_size(self.scale)
        self.hwnd = user32.CreateWindowExW(ex, cls.lpszClassName, "Vice keys", WS_POPUP,
                                           0, 0, width, height, None, None, hinst, None)
        if not self.hwnd:
            raise OSError(f"CreateWindowEx failed ({ctypes.get_last_error()})")
        self.render()
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        threading.Thread(target=self._read_stdin, name="overlay-stdin", daemon=True).start()
        emit({"t": "ready"})

    # ── stdin ─────────────────────────────────────────────────────────────

    def _read_stdin(self) -> None:
        stream = sys.stdin.buffer
        while True:
            line = stream.readline()
            if not line:
                user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
                return
            try:
                self.inbox.put(json.loads(line))
            except ValueError:
                continue
            user32.PostMessageW(self.hwnd, WM_APP_MESSAGE, 0, 0)

    def _drain(self) -> None:
        while True:
            try:
                message = self.inbox.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle(message)
            except Exception:
                traceback.print_exc()

    def _handle(self, message: dict) -> None:
        kind = message.get("t")
        if kind == "key":
            self.down[str(message.get("k"))] = bool(message.get("d"))
            self._animate()
        elif kind == "style":
            self.scheme = ramp_for(str(message.get("accent", "")))
            self.render()
        elif kind == "place":
            self.scale = max(0.5, min(float(message.get("scale", 1.0) or 1.0), 3.0))
            position = str(message.get("position", "bottom-left"))
            self.position = position if position in PRESETS or position == "custom" else "bottom-left"
            self.custom = (int(message.get("x", EDGE) or 0), int(message.get("y", EDGE) or 0))
            self.render()
        elif kind == "layout":
            self.layout = normalize_key_layout(message.get("name"))
            self.render()
        elif kind == "hide":
            self.hidden = frozenset(str(k) for k in message.get("keys", ()))
            self.render()
        elif kind == "move":
            self.moving = bool(message.get("on"))
            self._apply_click_through()
            self.render()

    # ── geometry ──────────────────────────────────────────────────────────

    def _xy(self) -> tuple[int, int]:
        """Screen position of the panel's top-left corner."""
        left, top, w, h = _work_area()
        width, height = panel_size(self.scale)
        if self.position == "custom":
            x, y = self.custom
        else:
            x = EDGE if "left" in self.position else w - width - EDGE
            if self.position == "bottom-center":
                x = (w - width) // 2
            y = EDGE if self.position.startswith("top") else h - height - EDGE
        return left + x, top + y

    def _apply_click_through(self) -> None:
        style = user32.GetWindowLongPtrW(self.hwnd, GWL_EXSTYLE)
        if self.moving:
            style &= ~WS_EX_TRANSPARENT
        else:
            style |= WS_EX_TRANSPARENT
        user32.SetWindowLongPtrW(self.hwnd, GWL_EXSTYLE, style)

    # ── drawing ───────────────────────────────────────────────────────────

    def render(self) -> None:
        cairo = self.cairo
        width, height = panel_size(self.scale)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        eased = {k: 1 - (1 - v) ** 3 for k, v in self.progress.items() if v > 0}
        draw(cairo.Context(surface), self.scheme, self.scale, eased, self.moving, self.hidden, self.layout)
        surface.flush()
        stride = surface.get_stride()
        data = surface.get_data()

        screen = user32.GetDC(None)
        mem = gdi32.CreateCompatibleDC(screen)
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = stride // 4
        bmi.biHeight = -height  # top-down, like cairo
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bits = ctypes.c_void_p()
        dib = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        try:
            ctypes.memmove(bits, bytes(data), stride * height)
            old = gdi32.SelectObject(mem, dib)
            x, y = self._xy()
            pos = wintypes.POINT(x, y)
            size = wintypes.SIZE(width, height)
            src = wintypes.POINT(0, 0)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            user32.UpdateLayeredWindow(self.hwnd, screen, ctypes.byref(pos), ctypes.byref(size), mem,
                                       ctypes.byref(src), 0, ctypes.byref(blend), ULW_ALPHA)
            gdi32.SelectObject(mem, old)
        finally:
            gdi32.DeleteObject(dib)
            gdi32.DeleteDC(mem)
            user32.ReleaseDC(None, screen)
        # Games that go topmost themselves can cover us; reassert.
        user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    def _animate(self) -> None:
        if not self.animating:
            self.animating = True
            self.last_tick = time.monotonic()
            user32.SetTimer(self.hwnd, TIMER_ID, 16, None)

    def _tick(self) -> None:
        now = time.monotonic()
        elapsed = (now - self.last_tick) * 1000
        self.last_tick = now
        busy = False
        for key in set(self.down) | set(self.progress):
            target = 1.0 if self.down.get(key) else 0.0
            current = self.progress.get(key, 0.0)
            step = elapsed / (PRESS_MS if target > current else RELEASE_MS)
            nxt = min(target, current + step) if target > current else max(target, current - step)
            self.progress[key] = nxt
            busy = busy or nxt != target
        self.render()
        if not busy:
            self.animating = False
            user32.KillTimer(self.hwnd, TIMER_ID)

    # ── window procedure ──────────────────────────────────────────────────

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_APP_MESSAGE:
                self._drain()
                return 0
            if msg == WM_TIMER and wparam == TIMER_ID:
                self._tick()
                return 0
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_LBUTTONDOWN and self.moving:
                if self.position != "custom":
                    left, top, _, _ = _work_area()
                    x, y = self._xy()
                    self.custom = (x - left, y - top)
                    self.position = "custom"
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                self.drag_from = (pt.x, pt.y)
                user32.SetCapture(hwnd)
                return 0
            if msg == WM_MOUSEMOVE and self.moving and self.drag_from:
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                dx, dy = pt.x - self.drag_from[0], pt.y - self.drag_from[1]
                self.drag_from = (pt.x, pt.y)
                _, _, w, h = _work_area()
                width, height = panel_size(self.scale)
                x = int(max(0, min(self.custom[0] + dx, w - width)))
                y = int(max(0, min(self.custom[1] + dy, h - height)))
                if (x, y) != self.custom:
                    self.custom = (x, y)
                    self.render()
                return 0
            if msg == WM_LBUTTONUP and self.drag_from:
                self.drag_from = None
                user32.ReleaseCapture()
                emit({"t": "moved", "x": self.custom[0], "y": self.custom[1]})
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            traceback.print_exc()
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self) -> None:
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))


def main() -> int:
    try:
        import cairo  # noqa: F401
    except ImportError:
        emit({"t": "error", "reason": "no-cairo"})
        return 1
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
    except Exception:
        pass
    WinOverlay().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
