# Vice on Windows (experimental port)

This branch runs Vice on Windows 10/11. The UI, editor, playlists and sharing
are the same code as on Linux; capture, hotkeys and window detection have
Windows backends.

## How capture works

| | Linux | Windows |
|---|---|---|
| Capture | gpu-screen-recorder | ffmpeg `ddagrab` (Desktop Duplication, D3D11 textures) |
| Encode | NVENC / VAAPI | AMF (`h264_amf` + `vpp_amf` for NV12), NVENC or Quick Sync, all on the GPU |
| Replay buffer | GSR in-memory buffer | 2 s MPEG-TS segments in a ring under `%TEMP%\vice\segs`, joined without re-encoding on save |
| Desktop audio | PipeWire / PulseAudio | WASAPI loopback (PyAudioWPatch) piped to ffmpeg, padded with silence to stay in sync |
| Microphone | PipeWire | ffmpeg DirectShow |
| Hotkeys | evdev | low-level keyboard hook, reporting the same `KEY_*` names |
| Game detection | xdotool / hyprctl / … | `GetForegroundWindow` + psutil |
| Daemon IPC | Unix socket | loopback TCP; the port lives in `%TEMP%\vice\vice.sock` |

Measured on a Radeon RX 9070 XT at 2560×1440, 60 fps: about 0.3 % CPU for
ffmpeg and 0.1 % for the daemon. Frames never leave the GPU.

## Run it

Needs Python 3.11+ and ffmpeg 6.1 or newer (`ddagrab`).

```powershell
winget install Gyan.FFmpeg
python -m venv .venv
.venv\Scripts\pip install -e . PyAudioWPatch
.venv\Scripts\python -m vice.main start
```

Press **F9** to save the last 20 seconds and double-tap it to start or stop a
session. Clips go to `%USERPROFILE%\Videos\Vice`, and the UI is at
http://127.0.0.1:8765/. Config lives in `%USERPROFILE%\.config\vice\config.toml`.
`recording.encoder` takes `auto` (H.264), `hevc`, `av1`, or an ffmpeg encoder
name.

## Known limits

- Exclusive-fullscreen games that Desktop Duplication can't see record black.
  Borderless or modern flip-model fullscreen works.
- While an elevated (administrator) window has focus, the keyboard hook gets
  no keys. Run Vice elevated for games that run elevated.
- Not ported yet: Discord Rich Presence (named pipe), the tray icon, the
  on-screen key overlay, window-only capture, the installer/autostart.
