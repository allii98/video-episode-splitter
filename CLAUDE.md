# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Episode Splitter is a desktop app (macOS + Windows) that splits a long video into N episodes using FFmpeg, with optional per-episode labels and logo/text watermarks. The entire app lives in one file, [episode_splitter.py](episode_splitter.py). The UI, user-facing strings, log messages, comments and README are in **Indonesian**; keep new user-facing text in Indonesian.

## Commands

```bash
# Run from source (desktop window via pywebview)
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python3 episode_splitter.py

# Browser mode (no pywebview needed) -> http://127.0.0.1:8800
python3 episode_splitter.py --browser

# Build
./build_mac.sh     # -> dist/EpisodeSplitter.app
build_win.bat      # -> dist\EpisodeSplitter\EpisodeSplitter.exe

# Regenerate assets/icon.icns + assets/icon.ico from assets/icon.png (needs pillow)
python3 tools/make_icons.py
```

There is no test suite or linter configured. Runtime requires `ffmpeg` and `ffprobe` on PATH. Python 3.10–3.12.

Releases: pushing a `v*` tag triggers [.github/workflows/build.yml](.github/workflows/build.yml), which builds with PyInstaller on macOS arm64, macOS Intel and Windows x64 and attaches zips to the GitHub Release. Keep the PyInstaller flags in the workflow and the two build scripts in sync.

## Architecture

The core uses only the stdlib; `pywebview` is the sole dependency and is optional.

- **Local HTTP server + embedded HTML UI.** `HTML` is a large inline string (HTML/CSS/JS) served by `Handler` (`ThreadingHTTPServer`). Endpoints: `GET /`, `/status`, `/ping`; `POST /start`, `/probe`, `/srt`, `/cancel`, `/quit`, `/open_folder`. The front-end polls `/status`.
- **Three launch modes** (in `__main__`):
  1. Window mode: server on a random port, shown in a `pywebview` window; `Api` exposes native file/folder dialogs via `pywebview.api`.
  2. `--browser` (or pywebview missing): server on fixed `PORT` 8800, opened in the default browser.
  3. Fallback: if the pywebview window fails (common on Windows with pythonnet/WebView2), `MODE["fallback"]` is set, the browser opens instead, `/quit` becomes enabled, and the process exits after `IDLE_EXIT_SEC` without `/ping`s while idle.
- **Job state.** A single global `STATE` dict (guarded by `LOCK`, reset via `fresh_state()`) holds progress/stage/log; `snapshot()` adds elapsed/ETA for `/status`. `PROC["p"]` holds the currently running ffmpeg subprocess so cancel/quit can terminate it. Only one job runs at a time (`/start` returns 409 otherwise). Cancellation is cooperative via `STATE["cancel"]` + `check_cancel()` raising `Cancelled`.
- **Pipeline (`run_job`, background thread):** probe duration → resolve watermark → write episode label PNGs → `build_filter()` builds the `filter_complex` overlay chain → optional silence detection (`find_silences`) and `make_cuts` snaps cut points to nearby silences → in `copy` mode cuts are realigned to keyframes (`keyframes`), which can change the episode count → per-episode ffmpeg run, parsing `-progress pipe:1` for progress. Encoder attempts fall back from hardware (`pick_hw_encoder`: VideoToolbox / NVENC / QSV / AMF, each verified with a 1-frame test encode since builds include encoders for GPUs that may be absent) to libx264. Heavy filters (backdrop blur, rotate) run at reduced/final resolution for speed.
- **Text rendering happens in the browser, not ffmpeg.** Text watermarks and the "Part {n}" labels are drawn on a JS `<canvas>` and sent to `/start` as base64 PNG data URLs (`wmpng`, `labels[]`, one per episode). The server decodes them (`decode_png`) to temp files and overlays them. This avoids depending on ffmpeg's `drawtext`. The JS computes the episode count (via `/probe`) so `labels` length must equal `n`.
- **Input order is a contract:** `input_order()` defines it (0=video, then watermark, label, subtitle, face cam, circle mask, circle ring, BGM, ambient, each only if enabled) and the `-i` sequence in `run_job` must match. `build_filter()` returns `(filter, audio_changed)`; video always ends in `[v]`, audio in `[a]` when changed. It is called **per episode** (`make_filter`) because the face cam may be absent or delayed differently in each episode. Output formats (`FORMATS`) scale/blur-pad or crop before overlays; label/subtitle/PIP margins grow on portrait output to clear the Reels UI.
- **Face cam (PIP):** `facestart` = second of the main video at which the face recording begins. Per episode, `off = start - facestart` gives either an input `-ss` into the face file or a delay (`setpts`/`adelay` for corners, `tpad` black for split layout); episodes outside the recording get no PIP. Circle shape uses `mask.png`/`ring.png` written by `make_circle_pngs()` (pure-Python PNG, no Pillow) with `alphamerge`; the mask must be a single-frame input (no `-loop 1`), otherwise the PIP freezes instead of disappearing when the recording ends. Face audio is mixed in `build_filter` with optional sidechain ducking of original + BGM.
- **Subtitles:** `/srt` parses the file server-side (`parse_srt`); the JS renders one fixed-size 1080×340 RGBA PNG per unique cue text plus a blank PNG (sizes and pixel formats must match, or ffmpeg drops the overlay silently). Per episode, `write_sub_list` writes an `ffconcat` slideshow timed relative to the cut start, fed as one `-f concat` input.
- **Post-Processing Enhancement** (`enh`, constants `ENH_*`): rotate + crop-zoom + `eq` are applied to the main video first (scaled back to the probed source size, so `probe_size` must stay rotation-aware), `noise` grain after the format step; all before PNG overlays. Speed (`setpts`; `asetrate` on the source sample rate from `probe_sample_rate`, then EQ + `stereotools`) is applied at the very end of the chain so subtitles/labels/face cam stay in sync, then the optional ambient track is mixed. Every output gets `-map_metadata -1 -fflags +bitexact`.
- **Blurred Backdrop Canvas** (`backdrop`): forces `fmt="9x16"`, `fit="backdrop"`; `[0:v]` is split so the background (`_backdrop`) uses the raw source while the foreground is the enhanced video. Ignored with the split face cam layout.
- **Tighten pacing** (`tighten`): `find_silences` returns `(start, end)` ranges; `episode_trims` turns pauses > `TRIM_MIN` into removed ranges relative to the episode, applied with `select`/`aselect` + PTS remapping (`_trim_v`/`_trim_a`) to the main video, audio and face cam; subtitle cues are remapped with `trim_map`. Cuts stay in source time; output `-t`, progress and metadata `durasi` use `(rlen - removed) / speed`. Long filtergraphs (> 8000 chars) are passed via a file (`-/filter_complex`, or `-filter_complex_script` on FFmpeg < 7) to stay under the Windows command-line limit.
- **BGM / voice-over** is a `-stream_loop -1` input mixed with `amix ... normalize=0` (FFmpeg ≥ 4.4), optionally ducked with `sidechaincompress`.
- File names come from the `nametpl` template (`{nama} {judul} {n} {nn}`); `metadata_upload.csv/.txt` (`write_metadata`) is written after a non-preview run from user templates filled by `fill()`.
- Any watermark/label/subtitle/face cam/format/audio change forces re-encode: `copy` mode is auto-switched to `hw`.
- **Platform details:** `_setup_path()` prepends Homebrew paths (Finder-launched macOS apps don't inherit the shell PATH) and PyInstaller's `sys._MEIPASS/bin` (for ffmpeg bundled from `bin/`). On Windows every subprocess call must pass `**NOWIN` (`CREATE_NO_WINDOW`) to avoid flashing console windows.
