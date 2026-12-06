"""Native Windows tray icon (Shell_NotifyIcon) with Open / Quit, no extra
dependencies.

The Linux tray lives in Qt's QSystemTrayIcon, which isn't there when the
window runs on WebView2. This runs its own hidden message window on a thread,
so it works whichever pywebview backend drew the window.
"""

from __future__ import annotations

import ctypes
import logging
import struct
import tempfile
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("vice.win_tray")

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_USER = 0x0400
WM_TRAY = WM_USER + 20
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x2, 0x100
IMAGE_ICON = 1
LR_LOADFROMFILE, LR_DEFAULTSIZE = 0x10, 0x40
IDI_APPLICATION = 32512
CMD_OPEN, CMD_QUIT = 1, 2

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HICON),
    ]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_user32.DefWindowProcW.restype = LRESULT
_user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID)
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
_user32.LoadImageW.argtypes = (wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int,
                               ctypes.c_int, wintypes.UINT)
_user32.LoadImageW.restype = wintypes.HANDLE
_user32.LoadIconW.argtypes = (wintypes.HINSTANCE, wintypes.LPVOID)
_user32.LoadIconW.restype = wintypes.HICON
_user32.CreatePopupMenu.restype = wintypes.HMENU
_user32.AppendMenuW.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR)
_user32.TrackPopupMenu.argtypes = (wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.HWND, wintypes.LPVOID)
_user32.DestroyMenu.argtypes = (wintypes.HMENU,)
_user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
_user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
_user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_user32.DestroyWindow.argtypes = (wintypes.HWND,)
_user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
_user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
_user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
_shell32.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
_kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def png_to_ico(png: Path, dest: Path) -> Path:
    """Wrap a PNG in a one-image .ico, which Windows Vista+ loads as is."""
    data = png.read_bytes()
    width, height = struct.unpack(">II", data[16:24])
    w = 0 if width >= 256 else width
    h = 0 if height >= 256 else height
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(data), 6 + 16)
    dest.write_bytes(header + entry + data)
    return dest


class WindowsTray:
    def __init__(
        self,
        icon_png: Optional[Path],
        on_open: Callable[[], None],
        on_quit: Callable[[], None],
        tooltip: str = "Vice",
    ) -> None:
        self._icon_png = icon_png
        self._on_open = on_open
        self._on_quit = on_quit
        self._tooltip = tooltip
        self.open_label = "Open Vice"
        self.quit_label = "Quit Vice"
        self._hwnd = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)  # kept alive for the window's life
        self._nid: Optional[NOTIFYICONDATAW] = None

    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, name="vice-tray", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self._hwnd is not None

    def stop(self) -> None:
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def _load_icon(self):
        if self._icon_png and self._icon_png.exists():
            try:
                ico = png_to_ico(self._icon_png, Path(tempfile.gettempdir()) / "vice-tray.ico")
                h = _user32.LoadImageW(None, str(ico), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
                if h:
                    return h
            except Exception as exc:
                log.debug("Could not load tray icon from %s: %s", self._icon_png, exc)
        return _user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    def _run(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)
        cls = WNDCLASSW()
        cls.lpfnWndProc = self._proc
        cls.hInstance = hinst
        cls.lpszClassName = "ViceTrayWindow"
        _user32.RegisterClassW(ctypes.byref(cls))  # fails harmlessly if already registered
        hwnd = _user32.CreateWindowExW(0, cls.lpszClassName, "Vice tray", 0, 0, 0, 0, 0,
                                       None, None, hinst, None)
        if not hwnd:
            log.warning("Could not create the tray window (error %s)", ctypes.get_last_error())
            self._ready.set()
            return
        self._hwnd = hwnd
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._load_icon()
        nid.szTip = self._tooltip
        if not _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            log.warning("Shell_NotifyIcon failed; no tray icon")
        self._nid = nid
        self._ready.set()
        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

    def _show_menu(self, hwnd) -> None:
        menu = _user32.CreatePopupMenu()
        _user32.AppendMenuW(menu, MF_STRING, CMD_OPEN, self.open_label)
        _user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        _user32.AppendMenuW(menu, MF_STRING, CMD_QUIT, self.quit_label)
        pt = wintypes.POINT()
        _user32.GetCursorPos(ctypes.byref(pt))
        # Without this the menu doesn't close when clicking elsewhere.
        _user32.SetForegroundWindow(hwnd)
        cmd = _user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None)
        _user32.DestroyMenu(menu)
        self._dispatch(cmd)

    def _dispatch(self, cmd: int) -> None:
        try:
            if cmd == CMD_OPEN:
                self._on_open()
            elif cmd == CMD_QUIT:
                self._on_quit()
        except Exception:
            log.exception("Tray action failed")

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            event = lparam & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._dispatch(CMD_OPEN)
            elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_menu(hwnd)
            return 0
        if msg == WM_CLOSE:
            if self._nid is not None:
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                self._nid = None
            _user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
