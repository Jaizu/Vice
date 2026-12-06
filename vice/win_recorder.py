"""Windows recording backend: GPU capture and GPU encoding through ffmpeg.

On Linux Vice hands capture to gpu-screen-recorder. Its Windows equivalent is
ffmpeg's ddagrab source (Desktop Duplication API) feeding a hardware encoder:
frames are captured into D3D11 textures and handed straight to AMF (AMD),
NVENC (NVIDIA) or Quick Sync (Intel) without ever being copied to system
memory. That is the same path ShadowPlay and ReLive use, so the game pays
almost nothing for it.

The replay buffer is one long-lived ffmpeg writing short MPEG-TS segments in a
ring (segment_wrap). Saving a clip joins the newest segments, the one still
being written included, without re-encoding, and trims the result to the
requested length. Keyframes every second keep that trim close to exact.

Desktop audio comes from WASAPI loopback (win_audio.LoopbackPump) through
ffmpeg's stdin; a microphone, when enabled, is read by ffmpeg itself through
DirectShow and mixed in.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import math
import re
import shutil
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Optional

from .config import Config, resolve_path
from .recorder import (
    Recorder,
    _apply_watermark,
    _next_clip_path,
    _next_session_path,
    _trim_to_last_n_seconds,
)
from .win_audio import RATE, LoopbackPump, loopback_available
from .winplat import RUNTIME_DIR, ensure_ffmpeg_on_path, no_window_kwargs

log = logging.getLogger("vice.win_recorder")

SEGMENT_SECONDS = 2
# Hardware encoders in order of preference per codec family. The first one
# this ffmpeg build has and the GPU can open wins.
_HW_ENCODERS = {
    "h264": ("h264_amf", "h264_nvenc", "h264_qsv"),
    "hevc": ("hevc_amf", "hevc_nvenc", "hevc_qsv"),
    "av1":  ("av1_amf", "av1_nvenc", "av1_qsv"),
}


def ffmpeg_path() -> Optional[str]:
    return shutil.which("ffmpeg") or (ensure_ffmpeg_on_path() and shutil.which("ffmpeg"))


def _ffmpeg_text(*args: str, timeout: float = 10.0) -> str:
    exe = ffmpeg_path()
    if not exe:
        return ""
    try:
        res = subprocess.run(
            [exe, "-hide_banner", *args],
            capture_output=True, text=True, timeout=timeout,
            errors="replace", **no_window_kwargs(),
        )
        return (res.stdout or "") + (res.stderr or "")
    except Exception as exc:
        log.debug("ffmpeg %s failed: %s", " ".join(args), exc)
        return ""


_encoders_cache: Optional[set[str]] = None


def available_encoders() -> set[str]:
    global _encoders_cache
    if _encoders_cache is None:
        names = set()
        for line in _ffmpeg_text("-encoders").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].startswith("V"):
                names.add(parts[1])
        _encoders_cache = names
    return _encoders_cache


def has_ddagrab() -> bool:
    return "ddagrab" in _ffmpeg_text("-filters")


def _encoder_opens(encoder: str) -> bool:
    """Whether the GPU can actually open this encoder; listing it only means
    this ffmpeg was built with it."""
    out = _ffmpeg_text(
        "-loglevel", "error",
        "-f", "lavfi", "-i", "color=black:s=256x256:r=30:d=0.2",
        "-frames:v", "3", "-c:v", encoder, "-f", "null", "-",
        timeout=20,
    )
    return not out.strip()


def choose_windows_encoder(preferred: str) -> str:
    """Resolve recording.encoder to an ffmpeg encoder this machine can use.

    "auto" (and the Linux-only names old configs carry) mean the GPU's H.264
    encoder: it plays everywhere, Discord's inline player included. A config
    can ask for "hevc" or "av1" for smaller files, or name an encoder outright.
    """
    pref = (preferred or "auto").strip().lower()
    have = available_encoders()
    if pref in have and pref not in ("h264_vaapi", "hevc_vaapi"):
        return pref
    family = pref if pref in _HW_ENCODERS else "h264"
    for enc in _HW_ENCODERS[family]:
        if enc in have and _encoder_opens(enc):
            return enc
    if family != "h264":
        for enc in _HW_ENCODERS["h264"]:
            if enc in have and _encoder_opens(enc):
                return enc
    return "libx264"


def _quality_qp(crf: int) -> int:
    """recording.crf, read as a constant-QP target for the GPU encoders."""
    return max(10, min(40, int(crf) - 1))


def _encoder_args(encoder: str, crf: int, fps: int) -> list[str]:
    qp = _quality_qp(crf)
    # One keyframe a second: segments can only be cut on one, and clip
    # trims snap to them.
    gop = ["-g", str(max(1, fps)), "-bf", "0",
           "-force_key_frames", "expr:gte(t,n_forced*1)"]
    if encoder.endswith("_amf"):
        # Low-latency usage ignores -g; forced_idr makes the forced key
        # frames real IDRs, which the segment muxer needs to cut.
        return ["-c:v", encoder, "-usage", "lowlatency", "-quality", "speed",
                "-rc", "cqp", "-qp_i", str(qp), "-qp_p", str(qp + 2),
                "-forced_idr", "1", *gop]
    if encoder.endswith("_nvenc"):
        return ["-c:v", encoder, "-preset", "p4", "-tune", "ll",
                "-rc", "constqp", "-qp", str(qp), *gop]
    if encoder.endswith("_qsv"):
        return ["-c:v", encoder, "-preset", "veryfast",
                "-global_quality", str(qp), *gop]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-pix_fmt", "yuv420p", *gop]


def _display_index(value: Optional[str]) -> int:
    """recording.display as a Desktop Duplication output index (0 = main)."""
    if value is None:
        return 0
    m = re.search(r"\d+", str(value))
    return int(m.group()) if m else 0


def list_dshow_audio_devices() -> list[str]:
    out = _ffmpeg_text("-list_devices", "true", "-f", "dshow", "-i", "dummy")
    names = []
    for line in out.splitlines():
        m = re.search(r'"([^"]+)"\s*\(audio\)', line)
        if m:
            names.append(m.group(1))
    return names


def _microphone_device(source: str) -> Optional[str]:
    devices = list_dshow_audio_devices()
    if not devices:
        return None
    if source and source.startswith("device:"):
        source = source.split(":", 1)[1]
    if source and source not in ("default", "default_input"):
        for name in devices:
            if source.lower() in name.lower():
                return name
    return devices[0]


class WindowsRecorder(Recorder):
    """Replay buffer on Desktop Duplication + a hardware encoder."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self._out_dir = resolve_path(cfg.output.directory)
        self._seg_dir = RUNTIME_DIR / "segs"
        self._list_file = self._seg_dir / "segments.csv"
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._watch_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._stderr_tail: deque[str] = deque(maxlen=12)
        self._pump: Optional[LoopbackPump] = None
        self._sink_id: Optional[int] = None
        self._session_sink: Optional[int] = None
        self._encoder = ""
        self._wrap = 0
        self._started_at = 0.0
        self._save_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return f"ffmpeg-ddagrab ({self._encoder or 'gpu'})"

    def is_healthy(self) -> bool:
        return self._running and self._proc is not None and self._proc.returncode is None

    def last_output(self) -> str:
        return "\n".join(self._stderr_tail)

    # ── command ─────────────────────────────────────────────────────────────

    def _wants_desktop_audio(self) -> bool:
        return bool(self.cfg.recording.capture_audio) and self._pump is not None

    def _capture_cmd(self, outputs: list[str]) -> list[str]:
        """ffmpeg arguments up to (not including) the muxer, then `outputs`."""
        rc = self.cfg.recording
        fps = max(1, int(rc.fps))
        idx = _display_index(self.display_override or rc.display)
        cmd = [ffmpeg_path() or "ffmpeg", "-hide_banner", "-loglevel", "warning",
               "-nostats"]

        inputs = 0
        audio_labels: list[str] = []
        filters: list[str] = []
        if self._wants_desktop_audio():
            cmd += ["-f", "s16le", "-ar", str(self._pump.rate),
                    "-ac", str(self._pump.channels), "-i", "pipe:0"]
            vol = float(getattr(rc, "desktop_volume", 1.0) or 1.0)
            filters.append(
                f"[{inputs}:a]aresample={RATE},aformat=channel_layouts=stereo,volume={vol:.3f}[desk]"
            )
            audio_labels.append("[desk]")
            inputs += 1
        mic = None
        if rc.capture_microphone:
            mic = _microphone_device(getattr(rc, "microphone_source", "default_input"))
            if mic:
                cmd += ["-f", "dshow",
                        "-audio_buffer_size", "50", "-i", f"audio={mic}"]
                vol = float(getattr(rc, "microphone_volume", 1.0) or 1.0)
                mono = ",pan=mono|c0=c0" if getattr(rc, "microphone_mono", False) else ""
                filters.append(
                    f"[{inputs}:a]aresample=async=1{mono},aformat=channel_layouts=stereo,"
                    f"volume={vol:.3f}[mic]"
                )
                audio_labels.append("[mic]")
                inputs += 1
            else:
                log.warning("Microphone capture is on but no DirectShow microphone was found")

        grab = f"ddagrab=output_idx={idx}:framerate={fps}:draw_mouse=1:dup_frames=1"
        if self._encoder.endswith("_amf"):
            # AMF refuses ddagrab's BGRA textures (SubmitInput error 18);
            # AMF's own converter turns them into NV12 without leaving the GPU.
            grab += ",vpp_amf=format=nv12"
        elif self._encoder == "libx264":
            grab += ",hwdownload,format=bgra"
        filters.insert(0, f"{grab}[v]")
        if len(audio_labels) == 2:
            filters.append("[desk][mic]amix=inputs=2:duration=first:normalize=0[a]")
            audio_out = "[a]"
        elif audio_labels:
            audio_out = audio_labels[0]
        else:
            audio_out = None

        cmd += ["-filter_complex", ";".join(filters), "-map", "[v]"]
        if audio_out:
            # -shortest: closing the PCM pipe is how a recording is ended
            # cleanly, since stdin then can't take ffmpeg's "q".
            cmd += ["-shortest"] if self._wants_desktop_audio() else []
            cmd += ["-map", audio_out, "-c:a", "aac", "-b:a", "192k", "-ar", str(RATE)]
        cmd += _encoder_args(self._encoder, rc.crf, fps)
        return cmd + outputs

    def _replay_cmd(self) -> list[str]:
        return self._capture_cmd([
            "-f", "segment",
            "-segment_time", str(SEGMENT_SECONDS),
            "-segment_format", "mpegts",
            "-segment_wrap", str(self._wrap),
            "-segment_list", str(self._list_file),
            "-segment_list_type", "csv",
            "-segment_list_size", str(self._wrap),
            "-reset_timestamps", "1",
            str(self._seg_dir / "seg%04d.ts"),
        ])

    # ── lifecycle ───────────────────────────────────────────────────────────

    async def start(self) -> None:
        if not ffmpeg_path():
            raise RuntimeError("ffmpeg was not found on PATH. Install it (winget install Gyan.FFmpeg).")
        if not await asyncio.to_thread(has_ddagrab):
            raise RuntimeError("This ffmpeg has no ddagrab capture source; it needs ffmpeg 6.1 or newer.")
        if not self._encoder:
            self._encoder = await asyncio.to_thread(choose_windows_encoder, self.cfg.recording.encoder)
            if self._encoder == "libx264":
                log.warning("No hardware encoder could be opened; falling back to CPU encoding (libx264)")
        rc = self.cfg.recording
        self._wrap = math.ceil(max(rc.buffer_duration, rc.clip_duration) / SEGMENT_SECONDS) + 3

        self._out_dir.mkdir(parents=True, exist_ok=True)
        self._seg_dir.mkdir(parents=True, exist_ok=True)
        for old in self._seg_dir.glob("seg*.ts"):
            old.unlink(missing_ok=True)
        self._list_file.unlink(missing_ok=True)

        if rc.capture_audio and self._pump is None:
            ok, why = loopback_available()
            if ok:
                pump = LoopbackPump()
                try:
                    await asyncio.to_thread(pump.start)
                    self._pump = pump
                except Exception as exc:
                    log.error("Desktop audio is unavailable: %s", exc)
            else:
                log.error("Desktop audio is unavailable: %s", why)

        cmd = self._replay_cmd()
        log.info("Starting replay buffer: %s", subprocess.list2cmdline(cmd))
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **no_window_kwargs(),
        )
        self._started_at = time.monotonic()
        self._stderr_tail.clear()
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
        if self._wants_desktop_audio():
            self._sink_id = self._pump.add_sink(self._stdin_writer(self._proc))

        try:
            await asyncio.wait_for(self._proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            self._running = True
            self._watch_task = asyncio.create_task(self._watch())
            log.info("Replay buffer running (encoder=%s, %d s)", self._encoder, rc.buffer_duration)
            return
        await asyncio.sleep(0.1)
        detail = self.last_output() or f"exit code {self._proc.returncode}"
        await self.stop()
        raise RuntimeError(f"ffmpeg replay buffer failed to start: {detail}")

    async def stop(self) -> None:
        self._running = False
        if self._watch_task:
            self._watch_task.cancel()
            self._watch_task = None
        if self._pump and self._sink_id is not None:
            self._pump.remove_sink(self._sink_id)
            self._sink_id = None
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            await _stop_ffmpeg(proc, pcm=self._wants_desktop_audio())
        if self._pump and not self._session_active:
            await asyncio.to_thread(self._pump.stop)
            self._pump = None

    async def _watch(self) -> None:
        proc = self._proc
        if not proc:
            return
        try:
            await proc.wait()
        except asyncio.CancelledError:
            return
        if self._running:
            log.error("ffmpeg replay buffer exited (%s): %s", proc.returncode, self.last_output())
            self._running = False

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            text = line.decode(errors="replace").rstrip()
            if text:
                self._stderr_tail.append(text)
                log.debug("ffmpeg: %s", text)

    @staticmethod
    def _stdin_writer(proc: asyncio.subprocess.Process):
        """A thread-safe write into ffmpeg's stdin, for the audio pump.

        StreamWriter isn't thread-safe, so each chunk is handed to the event
        loop. A write after ffmpeg is gone raises in the pump, which then
        drops this sink."""
        loop = asyncio.get_running_loop()
        stdin = proc.stdin
        assert stdin is not None

        def _write(data: bytes) -> None:
            if not stdin.is_closing():
                stdin.write(data)

        def write(data: bytes) -> None:
            if stdin.is_closing() or proc.returncode is not None:
                raise BrokenPipeError
            loop.call_soon_threadsafe(_write, data)
        return write

    # ── clips ───────────────────────────────────────────────────────────────

    def _finished_segments(self) -> list[tuple[Path, float, float]]:
        if not self._list_file.exists():
            return []
        rows = []
        try:
            with self._list_file.open(newline="", encoding="utf-8") as fh:
                for row in csv.reader(fh):
                    if len(row) >= 3:
                        rows.append((self._seg_dir / row[0], float(row[1]), float(row[2])))
        except (OSError, ValueError) as exc:
            log.warning("Could not read the segment list: %s", exc)
        return rows

    def _current_segment(self, finished: list[tuple[Path, float, float]]) -> Optional[Path]:
        if finished:
            m = re.search(r"(\d+)", finished[-1][0].stem)
            nxt = (int(m.group(1)) + 1) % self._wrap if m else 0
        else:
            nxt = 0
        path = self._seg_dir / f"seg{nxt:04d}.ts"
        return path if path.exists() else None

    async def save_clip(self, duration: Optional[int] = None) -> Optional[Path]:
        self.last_save_signal_at = time.monotonic()
        seconds = int(duration or self.cfg.recording.clip_duration)
        if not self.is_healthy():
            self.last_clip_error = "The recorder is not running."
            log.error("Clip requested but the replay buffer is not running")
            return None
        async with self._save_lock:
            finished = self._finished_segments()
            current = self._current_segment(finished)
            wanted = math.ceil(seconds / SEGMENT_SECONDS) + 1
            parts = [p for p, _, _ in finished[-wanted:] if p.exists()]
            if current:
                parts.append(current)
            if not parts:
                self.last_clip_error = "Nothing has been recorded yet."
                log.error("No segments to clip from yet")
                return None

            out_path = _next_clip_path(
                self._out_dir, tag=await self._clip_tag(), template=self._clip_name_template(),
            )
            ok = await self._join(parts, out_path)
            if not ok:
                return None
            await _trim_to_last_n_seconds(out_path, seconds)

        if self.cfg.recording.apply_watermark:
            await _apply_watermark(out_path)
        log.info("Clip saved: %s", out_path)
        self._emit(out_path)
        return out_path

    async def _join(self, parts: list[Path], out_path: Path) -> bool:
        listing = self._seg_dir / "concat.txt"
        listing.write_text(
            "".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8"
        )
        # Copy the segments to stable files first: the ring keeps writing,
        # and the oldest one could be overwritten mid-join.
        cmd = [
            ffmpeg_path() or "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(listing),
            "-map", "0:v?", "-map", "0:a?", "-c", "copy",
            "-movflags", "+faststart", "-y", str(out_path),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            **no_window_kwargs(),
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            self.last_clip_error = "Joining the recording timed out."
            return False
        if proc.returncode != 0 or not out_path.exists():
            detail = err.decode(errors="replace").strip()
            self.last_clip_error = f"ffmpeg could not join the recording: {detail[-300:]}"
            log.error("Clip join failed: %s", detail)
            out_path.unlink(missing_ok=True)
            return False
        return True

    # ── sessions ────────────────────────────────────────────────────────────

    async def start_session(self, tag: Optional[str] = None) -> Optional[Path]:
        if self._session_active:
            log.warning("Session already active")
            return None
        self._out_dir.mkdir(parents=True, exist_ok=True)
        out_path = _next_session_path(self._out_dir, "mp4", tag)
        # Fragmented mp4: a session that dies mid-match still plays.
        cmd = self._capture_cmd(["-movflags", "+frag_keyframe+empty_moov",
                                 "-y", str(out_path)])
        log.info("Starting session recording: %s", subprocess.list2cmdline(cmd))
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **no_window_kwargs(),
            )
        except Exception as exc:
            log.error("Failed to start session recording: %s", exc)
            return None
        if self._wants_desktop_audio():
            self._session_sink = self._pump.add_sink(self._stdin_writer(proc))
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            self._session_proc = proc
            self._session_path = out_path
            self._session_start = time.time()
            self._session_active = True
            self._session_program = "ffmpeg"
            return out_path
        err = (await proc.stderr.read()).decode(errors="replace") if proc.stderr else ""
        log.error("Session recorder failed to start: %s", err.strip()[-500:])
        if self._pump and self._session_sink is not None:
            self._pump.remove_sink(self._session_sink)
            self._session_sink = None
        return None

    async def stop_session(self) -> Optional[Path]:
        if not self._session_active or not self._session_proc:
            log.warning("No active session to stop")
            return None
        proc, path = self._session_proc, self._session_path
        self._session_active = False
        self._session_proc = None
        self._session_path = None
        if self._pump and self._session_sink is not None:
            self._pump.remove_sink(self._session_sink)
            self._session_sink = None
        await _stop_ffmpeg(proc, pcm=self._wants_desktop_audio())
        if not path or not path.exists():
            log.error("Session file not found after stop: %s", path)
            return None
        if self.cfg.recording.apply_watermark:
            await _apply_watermark(path)
        log.info("Session clip saved: %s", path)
        self._emit(path)
        return path


async def _stop_ffmpeg(proc: asyncio.subprocess.Process, pcm: bool, timeout: float = 5.0) -> None:
    """Ask ffmpeg to finish its file, and kill it only if it doesn't.

    With desktop audio, stdin is the PCM feed: closing it ends the audio
    input and -shortest ends the file. Without, stdin takes ffmpeg's "q"."""
    try:
        if proc.stdin and not proc.stdin.is_closing():
            if not pcm:
                try:
                    proc.stdin.write(b"q")
                except Exception:
                    pass
            proc.stdin.close()
    except Exception:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
        return
    except asyncio.TimeoutError:
        pass
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=3)
    except (asyncio.TimeoutError, ProcessLookupError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def capture_screenshot_windows(out_path: Path, rc, override: Optional[str] = None,
                                     timeout: float = 20.0) -> Path:
    """One still of the captured monitor, through the same Desktop
    Duplication source as the replay buffer. A second duplication session
    alongside the recording one is fine; Windows allows several."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    idx = _display_index(override or rc.display)
    cmd = [ffmpeg_path() or "ffmpeg", "-hide_banner", "-loglevel", "error",
           "-filter_complex", f"ddagrab=output_idx={idx}:framerate=10,hwdownload,format=bgra[v]",
           "-map", "[v]", "-frames:v", "1", "-y", str(out_path)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, **no_window_kwargs(),
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("ffmpeg did not return a screenshot in time.")
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        detail = err.decode(errors="replace").strip()[-300:]
        raise RuntimeError(f"ffmpeg could not take a screenshot: {detail or 'no image written'}")
    return out_path
