"""Windows platform shims.

Vice was written for Linux: it talks to its daemon over a Unix socket, takes
locks with fcntl, opens things with xdg-open and keeps its runtime files in
/tmp/vice. This module gives each of those a Windows equivalent behind one
small API, so the rest of the code asks "where is the runtime dir?" or "open
this" instead of hard-coding the Linux answer.

Everything here is safe to import on Linux, where it keeps the old behaviour.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Awaitable, Callable, Optional

IS_WINDOWS = sys.platform == "win32"


def runtime_dir() -> Path:
    """Where Vice keeps its pid, socket and scratch files.

    /tmp/vice on Linux, as before. On Windows, %TEMP%\\vice, which is per user,
    so two accounts on one machine never share a daemon.
    """
    if IS_WINDOWS:
        return Path(tempfile.gettempdir()) / "vice"
    return Path("/tmp/vice")


RUNTIME_DIR = runtime_dir()


# ── File locks ──────────────────────────────────────────────────────────────

def try_lock(handle) -> bool:
    """Take an exclusive, non-blocking lock on an open file.

    Returns False when another process holds it. The lock lasts as long as the
    handle stays open, on both platforms.
    """
    if IS_WINDOWS:
        import msvcrt
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


# ── Processes ───────────────────────────────────────────────────────────────

def pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists.

    Never os.kill(pid, 0) on Windows: there it is TerminateProcess, and it
    would kill the very process it was meant to look at.
    """
    if pid <= 0:
        return False
    if IS_WINDOWS:
        import psutil
        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_cmdline(pid: int) -> Optional[list[str]]:
    """A process's argv, or None when it is gone or unreadable."""
    try:
        import psutil
        return psutil.Process(pid).cmdline()
    except Exception:
        return None


def detached_popen_kwargs() -> dict:
    """Popen keywords that start a child outside our console / process group."""
    if IS_WINDOWS:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        return {"creationflags": flags}
    return {"start_new_session": True}


def no_window_kwargs() -> dict:
    """Popen keywords that stop a console window flashing up for a helper."""
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


# ── Opening files and links ─────────────────────────────────────────────────

def open_with_system(target: str) -> bool:
    """Open a path or URL with the user's default handler."""
    try:
        if IS_WINDOWS:
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(
                ["xdg-open", target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return True
    except Exception:
        return False


# ── Daemon IPC ──────────────────────────────────────────────────────────────
#
# Linux uses a Unix socket at /tmp/vice/vice.sock. Windows' asyncio has no
# Unix-socket server, so there the daemon listens on a loopback TCP port and
# writes that port into the same file. Clients read the file either way, so
# "does the socket file exist" keeps meaning "is a daemon up".

IpcHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def start_ipc_server(handler: IpcHandler, path: Path) -> asyncio.AbstractServer:
    if not IS_WINDOWS:
        return await asyncio.start_unix_server(handler, path=str(path))
    server = await asyncio.start_server(handler, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(port), encoding="ascii")
    return server


async def open_ipc_connection(path: Path):
    if not IS_WINDOWS:
        return await asyncio.open_unix_connection(str(path))
    port = int(path.read_text(encoding="ascii").strip())
    return await asyncio.open_connection("127.0.0.1", port)


def add_signal_handlers(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> None:
    """Stop on SIGTERM/SIGINT. Windows' loop cannot do that, so Ctrl+C falls
    back to signal.signal there, and `vice stop` goes through the IPC."""
    import signal
    if not IS_WINDOWS:
        loop.add_signal_handler(signal.SIGTERM, callback)
        loop.add_signal_handler(signal.SIGINT, callback)
        return
    signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(callback))
    try:
        signal.signal(signal.SIGBREAK, lambda *_: loop.call_soon_threadsafe(callback))
    except (AttributeError, ValueError):
        pass


# ── Console windows ─────────────────────────────────────────────────────────

_no_console_installed = False


def hide_child_consoles() -> None:
    """Stop every console program Vice starts from opening a window.

    The daemon and the app window run without a console of their own, and
    Windows then gives each console child (ffmpeg, ffprobe, ffplay,
    PowerShell) a fresh, visible one: a black window flashing up on every
    clip. asyncio's subprocesses are subprocess.Popen underneath, so one
    default covers them all. A caller that passes creationflags keeps them.
    """
    global _no_console_installed
    if not IS_WINDOWS or _no_console_installed:
        return
    _no_console_installed = True
    ensure_ffmpeg_on_path()
    original_init = subprocess.Popen.__init__

    def __init__(self, *args, **kwargs):
        flags = kwargs.get("creationflags", 0) or 0
        if not flags & (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS):
            kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        original_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = __init__  # type: ignore[method-assign]


# ── ffmpeg discovery ────────────────────────────────────────────────────────

def ensure_ffmpeg_on_path() -> Optional[str]:
    """Make sure `ffmpeg` resolves for every subprocess Vice starts.

    winget adds ffmpeg to the user's PATH, but only processes started after a
    fresh login see it, and a daemon launched at startup from the Run key
    can come up before that. Look in the usual install places and put the
    first hit on this process's PATH. Returns ffmpeg's folder, or None.
    """
    import shutil

    found = shutil.which("ffmpeg")
    if found or not IS_WINDOWS:
        return str(Path(found).parent) if found else None
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = []
    for pattern in ("Microsoft/WinGet/Packages/Gyan.FFmpeg*/*/bin",
                    "Microsoft/WinGet/Packages/BtbN.FFmpeg*/*/bin",
                    "Microsoft/WinGet/Links"):
        candidates += sorted(local.glob(pattern), reverse=True)
    candidates += [Path(r"C:\ffmpeg\bin"), Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ffmpeg" / "bin",
                   Path(os.environ.get("ChocolateyInstall", r"C:\ProgramData\chocolatey")) / "bin"]
    for folder in candidates:
        if (folder / "ffmpeg.exe").exists():
            os.environ["PATH"] = str(folder) + os.pathsep + os.environ.get("PATH", "")
            return str(folder)
    return None
