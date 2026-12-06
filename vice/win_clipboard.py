"""Clipboard on Windows: text, a picture, or a file (for pasting into Discord).

Text goes through the Win32 clipboard directly. Pictures and files go
through PowerShell, which builds the CF_DIB / CF_HDROP formats Windows apps
expect; doing that by hand in ctypes would be a lot of code for one click.
"""

from __future__ import annotations

import ctypes
import logging
import subprocess
from ctypes import wintypes
from pathlib import Path

log = logging.getLogger("vice.win_clipboard")

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.OpenClipboard.argtypes = (wintypes.HWND,)
_user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
_user32.SetClipboardData.restype = wintypes.HANDLE
_kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
_kernel32.GlobalLock.restype = wintypes.LPVOID
_kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
_kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)


def copy_text(text: str) -> bool:
    data = (text or "").encode("utf-16-le") + b"\0\0"
    for _ in range(10):  # another app may hold the clipboard for a moment
        if _user32.OpenClipboard(None):
            break
        _kernel32.Sleep(20)
    else:
        log.warning("Clipboard is busy")
        return False
    try:
        _user32.EmptyClipboard()
        handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        ptr = _kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        _kernel32.GlobalUnlock(handle)
        if not _user32.SetClipboardData(CF_UNICODETEXT, handle):
            _kernel32.GlobalFree(handle)
            return False
        return True
    finally:
        _user32.CloseClipboard()


def _ps_quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _powershell(script: str) -> tuple[bool, str]:
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
            capture_output=True, text=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return res.returncode == 0, (res.stderr or "").strip()


def copy_image(path: Path) -> tuple[bool, str]:
    ok, err = _powershell(
        "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
        f"$img = [System.Drawing.Image]::FromFile({_ps_quote(path)}); "
        "[System.Windows.Forms.Clipboard]::SetImage($img); $img.Dispose()"
    )
    if not ok:
        log.warning("Copying %s to the clipboard failed: %s", path.name, err)
        return False, "Could not reach the clipboard."
    return True, ""


def copy_file(path: Path) -> tuple[bool, str]:
    ok, err = _powershell(f"Set-Clipboard -LiteralPath {_ps_quote(path)}")
    if not ok:
        log.warning("Copying %s to the clipboard failed: %s", path.name, err)
        return False, "Could not reach the clipboard."
    return True, ""
