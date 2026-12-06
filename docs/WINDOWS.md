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

## Install

From a clone of the repository, in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

It checks for Python 3.11+ and ffmpeg (offering to install either with winget),
installs Vice into `%LOCALAPPDATA%\Vice\venv`, adds a Start Menu shortcut, and
asks whether to start Vice at login and add `vice` to your PATH. No
administrator rights needed. `vice uninstall` undoes all of it.

For development, run from the clone instead:

```powershell
python -m venv .venv
.venv\Scripts\pip install -e .
.venv\Scripts\python -m vice.app
```

Press **F9** to save the last 20 seconds and double-tap it to start or stop a
session. Clips go to `%USERPROFILE%\Videos\Vice`. Config lives in
`%USERPROFILE%\.config\vice\config.toml`; `recording.encoder` takes `auto`
(H.264), `hevc`, `av1`, or an ffmpeg encoder name.

Useful commands: `vice doctor` (checks the whole capture chain),
`vice autostart on|off`, `vice clip 30`, `vice stop`.

## What else is ported

- App window on Edge WebView2, native tray icon (Open / Quit) and single-window activation.
- Discord Rich Presence over `\\.\pipe\discord-ipc-N`.
- Clipboard (links, screenshots, clip files for pasting into Discord).
- Screenshots via the same Desktop Duplication source.
- Monitor and microphone lists in Settings; follow-the-mouse picks the monitor under the pointer.
- Keyboard overlay as a layered click-through window drawn with the same cairo code (needs pycairo).
- No console windows flash up for ffmpeg/ffprobe when Vice runs in the background.

## Known limits

- Exclusive-fullscreen games that Desktop Duplication can't see record black.
  Borderless or modern flip-model fullscreen works. The keyboard overlay can't
  draw over exclusive fullscreen either.
- While an elevated (administrator) window has focus, the keyboard hook gets
  no keys. Run Vice elevated for games that run elevated.
- Not ported yet: window-only capture, Steam app ids for game names, and the
  overlay's "missing pycairo" message in Settings (the web UI needs a rebuild).
