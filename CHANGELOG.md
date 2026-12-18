# Changelog

All notable changes to `ai-rough-cut` are documented in this file.

## 1.0.2 — 2026-12-18

### Changed
- README and `PROMPT.txt`: added ChatGPT (GPT-6.3 Astra in Codex CLI) next to Claude Code and Google Antigravity, including the 512 MiB file limit. No changes to how the script works.
- `PROMPT.txt` and `script.txt` from the starter `Project Folder` now live in the repo under `starter/`.

### Tested
- GPT-6.3 Astra in Codex CLI 0.177.4 (macOS) watched and listened to 8 full-length 360p copies (74 minutes) and wrote a takeplan for 58 script lines; `ai_rough_cut.py` built the timeline from it (58 takes, 96 edit clips), opened in DaVinci Resolve Studio 21.2.1.
- Not yet tested: the starter `PROMPT.txt` from start to finish in Codex CLI.

## 1.0.1 — 2026-12-12

### Changed
- Release ZIP (`ai-rough-cut-1.0.1.zip`) now unzips into one ready-to-use `Project Folder/` with `footage/`, an optional `script.txt`, `PROMPT.txt`, and a clean `ai-rough-cut/` folder (no `tests/` or developer docs cluttering the download).
- README: added Quick Start for dragging `Project Folder` into Claude Code or Google Antigravity, plus a copy-paste prompt that lets your AI coding tool install Python, FFmpeg, and WhisperX for you.

## 1.0.0 — 2026-12-09

### Added
- Standalone Python 3.9+ standard-library CLI (`ai_rough_cut.py`) generating editable `.otio` (OpenTimelineIO), `.fcpxml` (v1.10), and Markdown cut reports directly from a `takeplan.json` and WhisperX / Resolve transcripts.
- Loudness-normalized FFmpeg waveform tight cutting (enabled by default; disable with `--no-tight-cut`): speech-mask boundary refinement, word-tail/onset rescue, neighbor-word bleed trimming, and internal dead-air pause removal, automatically scaled to any framerate (including zero-drift 10 ms subframe resampling for NTSC 23.976 / 29.97 / 59.94 fps).
- Single-timeline layout (default): tightly cut edit on the left with blue block markers and red check/doubt markers; grouped outtakes on the right after a 15 s gap (`Not used` → per-line `Line N` groups with chosen uncut take + AI doubt alternative + fluent alternatives → `Other usable takes` → `Unusable`), with bidirectional timecode references and clip-level markers.
- Optional `--separate-not-used` (two-file workflow) and `--no-outtakes` modes, plus `--audio-stream N` for multi-track recordings (verified `[1,2]` vs `[3,4]` channel mapping in Resolve 21.2.1).
- README: one-time WhisperX setup for macOS/Linux and Windows (fact-checked against WhisperX 3.8.6).
- Safe multi-file staging/backup/rollback (`os.replace`, per-file atomic), Windows-safe filenames, UTF-8 BOM support, and per-user waveform cache.

### Tested
- Automated suite: 34 unit and synthetic FFmpeg tests (`python3 -m unittest discover -s tests`), `ruff check .` (0 warnings), `bandit -r . -ll` (0 issues), Python 3.9 AST syntax validation.
- Official ASWF `opentimelineio` 0.18.1 schema validation.
- Live import in DaVinci Resolve Studio 21.2.1 (macOS, Apple Silicon) on 9 real 4K 25 fps Sony clips (~31 min raw → 10 edit clips + 271 grouped outtakes; 0 notes, 0 offline, 281/281 linked, 18/18 timeline span markers, 271/271 clip markers) and 50 fps 2-stream OBS footage (`--audio-stream 1` and `2`).
- Live import in Adobe Premiere Pro 26.5.2 (macOS) on the same 9 real 4K Sony clips: native `3840 × 2160` (`25,00p`) sequence via `PremierePro_OTIO` metadata, 281/281 `V1` and `A1` clips online, 18/18 timeline span markers with exact frame positions, durations, colors, and notes (Premiere ignores OTIO clip-level markers and `Resolve_OTIO` link groups).
- Not yet live-tested: DaVinci Resolve Free, Final Cut Pro, Windows.
