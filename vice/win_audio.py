"""Desktop audio for the Windows recorder: WASAPI loopback piped into ffmpeg.

ffmpeg on Windows has no way to record "what the speakers are playing" on its
own (dshow only sees capture devices), so Vice records the default output
device's loopback here and writes raw PCM into ffmpeg's stdin.

WASAPI loopback delivers nothing while nothing is playing. ffmpeg times raw
PCM by counting samples, so a silent stretch would pull the audio ahead of
the video by exactly that long. The pump writes on a wall-clock schedule
instead: whatever the device delivered, and silence for the rest, so one
second of wall time is always one second of audio.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from typing import Callable, Optional

log = logging.getLogger("vice.win_audio")

RATE = 48000                           # what clips end up with
SAMPLE_BYTES = 2                       # s16le
# Writes trail the wall clock by this much, so audio that arrives a little
# late is used instead of being replaced by silence.
LATENCY = 0.12
# More than this queued means the device runs ahead of the wall clock; the
# oldest audio is dropped so the drift can't build up.
MAX_QUEUED = 0.4
TICK = 0.01


def loopback_available() -> tuple[bool, str]:
    """Whether desktop audio can be recorded, and why not when it can't."""
    try:
        import pyaudiowpatch  # noqa: F401
    except ImportError:
        return False, "PyAudioWPatch is not installed (pip install PyAudioWPatch)"
    return True, ""


class LoopbackPump:
    """Record the default speakers and feed s16le PCM to sinks.

    The PCM keeps the device's own rate and channel count (`rate`,
    `channels`); ffmpeg resamples it, which costs far less than doing it here
    (Windows mixers commonly run at 96 or 192 kHz).

    A sink is any callable taking bytes, typically an ffmpeg stdin's write.
    Sinks can come and go while the pump runs (a session recording joins the
    replay buffer's pump for its duration).
    """

    def __init__(self) -> None:
        self._sinks: dict[int, Callable[[bytes], None]] = {}
        self._next_id = 0
        self._lock = threading.Lock()
        self._queue: collections.deque[bytes] = collections.deque()
        self._queued_bytes = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pa = None
        self._stream = None
        self.rate = RATE
        self.channels = 2
        self.device_name = ""

    # ── sinks ───────────────────────────────────────────────────────────────

    def add_sink(self, write: Callable[[bytes], None]) -> int:
        with self._lock:
            sink_id = self._next_id
            self._next_id += 1
            self._sinks[sink_id] = write
            return sink_id

    def remove_sink(self, sink_id: int) -> None:
        with self._lock:
            self._sinks.pop(sink_id, None)

    # ── lifecycle ───────────────────────────────────────────────────────────

    def start(self) -> None:
        import pyaudiowpatch as pyaudio

        self._pa = pyaudio.PyAudio()
        try:
            wasapi = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            speakers = self._pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            device = speakers
            if not speakers.get("isLoopbackDevice"):
                for candidate in self._pa.get_loopback_device_info_generator():
                    if speakers["name"] in candidate["name"]:
                        device = candidate
                        break
                else:
                    raise RuntimeError(f"no loopback device for {speakers['name']}")
            self.device_name = device["name"]
            self.rate = int(device["defaultSampleRate"])
            self.channels = max(1, int(device["maxInputChannels"]))
            self._stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=self.channels,
                rate=self.rate,
                input=True,
                input_device_index=device["index"],
                frames_per_buffer=int(self.rate * 0.01),
                stream_callback=self._on_audio,
            )
        except Exception:
            self._pa.terminate()
            self._pa = None
            raise
        log.info("Desktop audio: loopback of %s (%d Hz, %d ch)",
                 self.device_name, self.rate, self.channels)
        self._stop.clear()
        self._thread = threading.Thread(target=self._pace, name="vice-loopback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
        try:
            if self._stream:
                self._stream.stop_stream()
                self._stream.close()
        except Exception:
            pass
        self._stream = None
        if self._pa:
            self._pa.terminate()
            self._pa = None

    # ── internals ───────────────────────────────────────────────────────────

    def _on_audio(self, in_data, frame_count, time_info, status):
        import pyaudiowpatch as pyaudio

        data = bytes(in_data)
        with self._lock:
            self._queue.append(data)
            self._queued_bytes += len(data)
            limit = int(MAX_QUEUED * self.rate) * self._frame_bytes
            while self._queued_bytes > limit and self._queue:
                self._queued_bytes -= len(self._queue.popleft())
        return (None, pyaudio.paContinue)

    @property
    def _frame_bytes(self) -> int:
        return self.channels * SAMPLE_BYTES

    def _take(self, nbytes: int) -> bytes:
        """Up to nbytes of queued audio, padded with silence to nbytes."""
        parts: list[bytes] = []
        got = 0
        with self._lock:
            while self._queue and got < nbytes:
                chunk = self._queue.popleft()
                room = nbytes - got
                if len(chunk) > room:
                    self._queue.appendleft(chunk[room:])
                    chunk = chunk[:room]
                parts.append(chunk)
                got += len(chunk)
            self._queued_bytes -= got
        if got < nbytes:
            parts.append(bytes(nbytes - got))
        return b"".join(parts)

    def _pace(self) -> None:
        t0 = time.monotonic()
        written = 0  # frames
        while not self._stop.is_set():
            time.sleep(TICK)
            target = int((time.monotonic() - t0 - LATENCY) * self.rate)
            need = target - written
            if need <= 0:
                continue
            data = self._take(need * self._frame_bytes)
            written += need
            with self._lock:
                sinks = list(self._sinks.items())
            for sink_id, write in sinks:
                try:
                    write(data)
                except (BrokenPipeError, OSError, ValueError):
                    # That ffmpeg is gone; its owner notices and removes it.
                    self.remove_sink(sink_id)
