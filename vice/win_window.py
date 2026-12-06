"""Active-window detection on Windows (user32 + psutil).

Returns the same dict shape as the Linux adapters in active_window:
{"process": "cs2.exe", "class": "cs2", "pid": 1234, "window_id": "0x1a2b",
 "title": "Counter-Strike 2"}. games.json already lists Windows executable
names for most games (Proton runs the same .exe), so matching works as is.
"""

from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes
from typing import Optional

log = logging.getLogger("vice.win_window")

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
_user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_user32.IsWindowVisible.argtypes = (wintypes.HWND,)
_user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
_user32.MonitorFromPoint.argtypes = (wintypes.POINT, wintypes.DWORD)
_user32.MonitorFromPoint.restype = wintypes.HMONITOR
_EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_MonitorEnumProc = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)


def process_name(pid: int) -> str:
    try:
        import psutil
        return psutil.Process(int(pid)).name()
    except Exception:
        return ""


def _title(hwnd) -> str:
    n = _user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    _user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _describe(hwnd) -> Optional[dict]:
    if not hwnd:
        return None
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    proc = process_name(pid.value)
    if not proc:
        return None
    stem = proc[:-4] if proc.lower().endswith(".exe") else proc
    return {
        "process": proc,
        "class": stem,
        "pid": int(pid.value),
        "window_id": hex(int(hwnd)),
        "title": _title(hwnd),
    }


def get_active_window() -> Optional[dict]:
    return _describe(_user32.GetForegroundWindow())


def window_size(hwnd: Optional[int] = None) -> Optional[tuple[int, int]]:
    h = hwnd if hwnd is not None else _user32.GetForegroundWindow()
    rect = wintypes.RECT()
    if not h or not _user32.GetWindowRect(h, ctypes.byref(rect)):
        return None
    return rect.right - rect.left, rect.bottom - rect.top


def list_candidate_windows(cap: int = 40) -> list[dict]:
    """Visible top-level windows that have a title, foreground first."""
    found: list[dict] = []
    seen: set[int] = set()

    def visit(hwnd, _lparam):
        if len(found) >= cap:
            return False
        if _user32.IsWindowVisible(hwnd) and _user32.GetWindowTextLengthW(hwnd) > 0:
            info = _describe(hwnd)
            if info and info["pid"] not in seen:
                seen.add(info["pid"])
                found.append(info)
        return True

    _user32.EnumWindows(_EnumWindowsProc(visit), 0)
    return found


def _monitor_handles() -> list[int]:
    """Monitors in enumeration order, which matches DXGI output order on
    single-GPU systems, i.e. ddagrab's output_idx."""
    handles: list[int] = []

    def visit(hmon, _hdc, _rect, _lparam):
        handles.append(int(hmon))
        return True

    _user32.EnumDisplayMonitors(None, None, _MonitorEnumProc(visit), 0)
    return handles


def pointer_display() -> Optional[str]:
    """Index (as a string) of the monitor under the mouse pointer."""
    pt = wintypes.POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return None
    hmon = _user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
    try:
        return str(_monitor_handles().index(int(hmon)))
    except ValueError:
        return None


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


_user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW))


def list_monitors() -> list[dict]:
    """Monitors as the settings UI lists displays: id is ddagrab's
    output_idx, as a string."""
    out = []
    for idx, hmon in enumerate(_monitor_handles()):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            continue
        r = info.rcMonitor
        primary = bool(info.dwFlags & 1)
        label = f"Display {idx + 1} ({r.right - r.left}x{r.bottom - r.top}{', primary' if primary else ''})"
        out.append({"id": str(idx), "label": label})
    return out
