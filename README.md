# AI Rough Cut (`ai-rough-cut`)

**Video:** [watch the Claude Code vs Gemini walkthrough on YouTube](https://youtu.be/0fp4hPkxK1g)

Turn an AI take selection (`takeplan.json`) and local transcripts (WhisperX or Resolve) into a fully editable `.otio` and `.fcpxml` rough-cut timeline — **without any NLE plugin, API lock-in, or `pip install`**.

- **Left side of the timeline:** your tightly cut rough cut on `V1`/`A1`, trimmed directly on the audio waveform using a loudness-normalized pause norm, with **blue** block markers and **red** check/doubt markers.
- **Right side of the timeline:** after a 15-second gap and a **yellow** `Not used` marker, every rejected take stays on the same timeline — organized into:
  1. **Per-line groups** (`Line 1`, `Line 2`, … in edit order): the uncut chosen take first (**blue** clip marker), followed by the AI's doubt alternative (**purple** clip marker) and every other fluent take (**cyan** clip marker), wrapped in a **green** span marker showing where the line sits in the edit.
  2. **Other usable takes** (**yellow** section marker): fluent takes that did not match a chosen line.
  3. **Unusable** (**red** section marker): stumbles, filler words (`uh`, `um`), repetitions, and incomplete fragments.
- **Bidirectional timecodes:** every AI-doubt marker from the takeplan on the left points to the exact timecode of that line's outtake group on the right, and every outtake group points back to its exact position in the edit.
- **Tested live in DaVinci Resolve Studio 21.2.1 and Adobe Premiere Pro 26.5.2** (`.otio`). Also writes `.fcpxml` 1.10 for Final Cut Pro and targets DaVinci Resolve Free's `.otio` importer (both not yet live-tested). Your original camera files are only read — never modified, moved, or overwritten.

---

## Requirements

> **Easiest way: let your AI install everything.** Open Claude Code, Antigravity, Codex CLI (ChatGPT), or another AI coding tool in your project folder and paste:
>
> ```text
> Check if Python 3.12, FFmpeg, and WhisperX are installed on this computer. Install whatever is missing for me, following the README of ai-rough-cut, and then test that all three work.
> ```
>
> If it asks for your computer password, type it yourself in the terminal. The manual steps are below.

- **Python 3.9 or newer** (standard library only — zero `pip` packages)
- **FFmpeg + `ffprobe`** on your `PATH` ([ffmpeg.org](https://ffmpeg.org) · macOS: `brew install ffmpeg` · Windows: `winget install -e --id Gyan.FFmpeg.Shared`, then open a new terminal)
  - *Note:* if you run with `--no-tight-cut`, only `ffprobe` is used.
- **Transcript JSON files** from [WhisperX](https://github.com/m-bain/whisperX) (one `.json` per recording) or DaVinci Resolve transcript export — see [Set up WhisperX once](#set-up-whisperx-once) below
- **A `takeplan.json`** listing the chosen takes (see [`examples/takeplan-example.json`](examples/takeplan-example.json))

---

## Installation

1. Go to the [latest release](https://github.com/cuttingclockwork/ai-rough-cut/releases/latest) and download **`ai-rough-cut-1.0.2.zip`**.
2. Double-click to unzip it — you get one ready-to-use **`Project Folder`** with four items:
   - `footage/` — drop your raw talking-head video clips in here
   - `script.txt` — optional: paste your spoken script in here (or leave as-is if you spoke off the cuff)
   - `PROMPT.txt` — copy-paste prompt for **Claude Code**, **Google Antigravity**, and **Codex CLI** (ChatGPT)
   - `ai-rough-cut/` — the script itself (no need to open it)
3. Open **`Project Folder`** in your AI tool, paste the text from `PROMPT.txt`, and press Enter:
   - **Claude Code** or **Antigravity:** drag the folder into the app.
   - **ChatGPT (via [Codex CLI](https://github.com/openai/codex)):** ChatGPT in the browser can't run local tools on your folder, so use OpenAI's Codex CLI, version 0.177.1 or newer (check with `codex --version`).
     1. Install it once (run the same command again to update). macOS or Linux (**Terminal**): `curl -fsSL https://chatgpt.com/codex/install.sh | sh`. Windows (**PowerShell**): `powershell -ExecutionPolicy ByPass -c "irm https://chatgpt.com/codex/install.ps1 | iex"`. Both come from OpenAI and need no Homebrew or Node.js; the [Codex docs](https://developers.openai.com/codex) list other options.
     2. Open a **new** terminal window inside **`Project Folder`** (close the one from step 1, so `codex` is found). macOS: open a new **Terminal** window (`⌘N`), type `cd ` (with a space), drag **`Project Folder`** into the window, and press Enter. Windows: open **`Project Folder`** in File Explorer, click the address bar, type `powershell`, and press Enter.
     3. Run `codex -m gpt-6.3-astra`, sign in with your ChatGPT account, confirm that you trust the folder when asked, and paste `PROMPT.txt`. If `gpt-6.3-astra` isn't listed under `/model`, your account may not have access yet.
     4. By default, Codex CLI asks before it installs tools or goes online. Read each request, and approve the ones for Python, FFmpeg, WhisperX, and the WhisperX model download.

### Which AI tool can do what

| Tool | How it picks takes | Good to know |
|---|---|---|
| **Google Antigravity** (Gemini) | Watches and listens to small 360p previews | Sends those previews to Google |
| **ChatGPT** (GPT-6.3 Astra in Codex CLI) | Watches and listens to small 360p previews | Needs ChatGPT Plus or higher (not Free or Go); rejects files over 512 MiB, so it can't open raw 4K clips; sends the previews to OpenAI |
| **Claude Code** | Reads the transcripts only | This workflow gives it no picture or sound, so check eye contact and energy yourself |

*ChatGPT status:* take picking was tested with GPT-6.3 Astra in Codex CLI 0.177.4 on full-length 360p copies of 74 minutes of footage, and this script built the timeline from its takeplan. The starter `PROMPT.txt` has not been run from start to finish in Codex CLI yet.

*(Manual CLI check if you prefer running the script yourself: `python3 ai-rough-cut/ai_rough_cut.py --version` and `ffmpeg -version`.)*

### Set up WhisperX once

WhisperX turns your recordings into word-level transcripts on your own computer, so it costs no credits. It is free, but separate from this script, and you install it only once. WhisperX needs **Python 3.10 to 3.13** (not 3.9 or 3.14+) and **FFmpeg** (see above).

**macOS / Linux** (if `python3 --version` is outside 3.10–3.13, install one first, for example `brew install python@3.12`):
```bash
python3.12 -m venv ~/whisperx-venv
~/whisperx-venv/bin/pip install whisperx
~/whisperx-venv/bin/whisperx --help
```

**Windows (PowerShell)** (install Python 3.12 or 3.13 from [python.org](https://www.python.org/downloads/) if you don't have it):
```powershell
py -3.12 -m venv "$HOME\whisperx-venv"
& "$HOME\whisperx-venv\Scripts\pip.exe" install whisperx
& "$HOME\whisperx-venv\Scripts\whisperx.exe" --help
```

**Transcribe your recordings** (one `.json` per clip; change `*.MP4` to match your files, and change or drop `--language en` for other languages):

*macOS / Linux*
```bash
~/whisperx-venv/bin/whisperx footage/*.MP4 --model large-v3 --language en --device cpu --compute_type int8 --output_format json --output_dir transcripts
```

*Windows (PowerShell does not expand `*.MP4` for `.exe` tools, so `Get-ChildItem` lists the files)*
```powershell
& "$HOME\whisperx-venv\Scripts\whisperx.exe" (Get-ChildItem -File footage\*.MP4).FullName --model large-v3 --language en --device cpu --compute_type int8 --output_format json --output_dir transcripts
```

- The first run downloads the models (about 3.5 GB for `large-v3` in English), so it needs internet once; after that everything runs locally.
- No Hugging Face account or token is needed unless you add `--diarize` for speaker labels.
- On a CPU it takes a while: about 12 minutes for 31 minutes of 4K footage on an Apple Silicon Mac (Apple Silicon always runs on the CPU).
- An NVIDIA GPU is much faster, but needs a GPU build of PyTorch (a plain `pip install whisperx` on Windows is CPU-only); follow the GPU steps in the [WhisperX README](https://github.com/m-bain/whisperX), then use `--device cuda`.
- You can also let your AI coding tool install Python, FFmpeg, and WhisperX for you (see the prompt under [Requirements](#requirements)).
- Tested with WhisperX 3.8.6 on Python 3.12 (macOS, Apple Silicon). The Windows commands follow the standard Python `venv` and PowerShell layout and are not yet live-tested.

---

## Usage

### 1. Prepare a takeplan

Create a JSON file (or have Claude Code, Gemini, or ChatGPT generate one from your transcripts and review) following [`examples/takeplan-example.json`](examples/takeplan-example.json):

```json
{
  "version": "v1",
  "takes": [
    {
      "line": 1,
      "block": "Hook",
      "clip": "C0001",
      "start": "01:00:02:00",
      "end": "01:00:07:12",
      "text": "I let Claude Code and Gemini build my rough cut from raw camera clips.",
      "reason": "Clean delivery, direct eye contact."
    }
  ],
  "doubts": [
    {
      "line": 1,
      "alternative": {
        "clip": "C0002",
        "start": "01:00:04:05",
        "end": "01:00:09:00"
      },
      "reason": "Slightly faster phrasing; compare delivery."
    }
  ],
  "missing": []
}
```

Timestamps in `start` and `end` accept either:
- **SMPTE timecode** (`"HH:MM:SS:FF"` or `"HH:MM:SS;FF"` for drop-frame), counted from each recording's embedded start timecode, or
- **Seconds** (`12.5`, `"12.5"`, or `"01:02.500"`), counted from the start of the media file (matching WhisperX output).

By default, SMPTE timecodes (`HH:MM:SS:FF`) are parsed at **each clip's own native framerate** from `ffprobe`, so mixed-framerate footage (for example 25 fps camera clips plus 50 fps screen recordings) works in the same takeplan without overriding anything. Add the optional top-level `"fps"` field only if all SMPTE timecodes in your takeplan were generated at one fixed framerate that differs from the clips' native framerates.

### 2. Generate the timeline files

```bash
python3 ai_rough_cut.py takeplan.json \
  --transcript ./whisperx \
  --media ./footage \
  --fps 25 \
  --name "My Video Rough Cut" \
  --out ./output
```

This writes three files to `./output`:
- `My Video Rough Cut.otio` — import into **DaVinci Resolve Studio 21.2.1** or **Premiere Pro 26.5+** (Resolve Free uses the same `.otio` importer; not yet live-tested)
- `My Video Rough Cut.fcpxml` — import into **Final Cut Pro** (not yet live-tested; also opens in Resolve without markers)
- `My Video Rough Cut.md` — human-readable report of every take, tight-cut adjustment, check marker, and outtake group

### 3. Import into your NLE

- **DaVinci Resolve (tested on Studio 21.2.1; Resolve Free uses the same `.otio` importer, not yet live-tested):** `File > Import > Timeline…` (or `⇧⌘I`) → choose `My Video Rough Cut.otio` → keep *Automatically import source clips* checked (or uncheck if clips are already in your Media Pool) → **OK**.
- **Premiere Pro 26+:** `File > Import…` → choose `My Video Rough Cut.otio` → double-click the imported sequence. Sequence resolution (e.g. `3840 × 2160`) and framerate are set automatically via `PremierePro_OTIO` metadata.
- **Final Cut Pro:** `File > Import > XML…` → choose `My Video Rough Cut.fcpxml`.

---

## Settings and CLI options

| Option | Default | Description |
|---|---|---|
| `--transcript PATH` | *(required)* | WhisperX `.json` file or folder, or Resolve transcript export (repeatable). |
| `--media DIR` | — | Folder containing the original camera/audio recordings (repeatable). |
| `--fps RATE` | first clip / `25` | Timeline framerate (`23.976`, `24`, `25`, `29.97`, `30`, `50`, `59.94`, `60`, or fraction `30000/1001`). |
| `--start TC` | `01:00:00:00` | Timeline start timecode (`;` enables SMPTE drop-frame on `29.97` / `59.94`). |
| `--name NAME` | `Rough Cut <ver>` | Timeline name and output filename stem. |
| `--out DIR` | takeplan folder | Output directory. |
| `--overwrite` | off | Replace existing output files of the same name. |
| `--separate-not-used` | off | Write grouped outtakes to a second `<name> not-used.otio`/`.fcpxml` instead of the right side of the main timeline. |
| `--no-outtakes` | off | Export only the main edit (no outtakes). |
| `--no-tight-cut` | off | Skip FFmpeg waveform refinement and cut at exact takeplan timestamps (only `ffprobe` required). |
| `--margin-in N` | `~80 ms` (`2 f` @ 25) | Frames kept before speech onset. |
| `--margin-out N` | `~40 ms` (`1 f` @ 25) | Frames kept after mid-sentence speech. |
| `--margin-end N` | `~80 ms` (`2 f` @ 25) | Frames kept after sentence punctuation (`. ? !`). |
| `--min-cut N` | `~160 ms` (`4 f` @ 25) | Minimum internal dead-air frames to cut inside a continuous take (`0` disables internal pause cuts). |
| `--silence-db DB` | `-40.0` | Mix silence threshold in dBFS (paired with `--ref-lufs`). |
| `--ref-lufs LUFS` | `-16.0` | Reference mix loudness in LUFS (`threshold = clip_lufs + silence_db - ref_lufs`). |
| `--audio-stream N` | `1` | 1-based audio stream to measure with FFmpeg and select in multi-track Resolve OTIO metadata. |
| `--section-gap SEC` | `15` | Gap in seconds before `Not used`, `Other usable takes`, and `Unusable`. |
| `--group-gap SEC` | `2` | Gap in seconds between per-line outtake groups. |
| `--tight-gap SEC` | `0.05` | Word-boundary warning threshold in seconds when `--no-tight-cut` is active. |
| `--cache-dir DIR` | per-user cache dir | Folder for cached FFmpeg waveform and loudness measurements. |
| `--no-cache` | off | Disable waveform caching. |
| `--otio-url` | off | Write `file://` URIs in `.otio` `target_url` (Premiere reads both; DaVinci Resolve 21.2 requires plain paths). |

---

## Limitations

- **Clip colors & clip markers in `.otio`:**
  - DaVinci Resolve's OTIO importer does not import timeline clip colors (`Orange`, `Chocolate`), but **does** import both timeline span markers (`Yellow` / `Green` / `Red`) and clip-level markers (`Blue` chosen, `Purple` AI doubt, `Cyan` fluent alt, `Red` unusable) that move with each clip when swapped.
  - Premiere Pro 26.5 imports all **timeline span markers** (colors, names, durations, and full notes) and opens directly at native resolution (`3840 × 2160`) and framerate, but ignores OTIO clip-level markers and imports `V1`/`A1` clips unlinked (because `Link Group ID` is Resolve-specific; select both `V1` and `A1` or link clips in Premiere as needed).
- **Multi-track audio (`--audio-stream`):** selects the audio stream for FFmpeg waveform measurement and sets Resolve multi-track channel mapping (`Resolve_OTIO.Channels`) in `.otio`. Premiere Pro `.otio` and `.fcpxml` ignore `--audio-stream` and always reference stream 1.
- **Markers in FCPXML:** DaVinci Resolve ignores markers inside `.fcpxml` on import — use `.otio` for Resolve and Premiere Pro. FCPXML output is validated as well-formed XML, not yet live-tested in Final Cut Pro.
- **Mixed framerates:** Clips whose framerate does not divide evenly into the timeline framerate (for example 30 fps footage on a 25 fps timeline) may shift cut points by up to 1 frame; the report warns whenever this occurs.
- **Workflow prerequisites:** This script itself requires zero installation beyond Python and FFmpeg, but creating transcripts (WhisperX) and selecting takes with AI (Claude Code, Gemini in Google Antigravity, GPT-6.3 Astra in Codex CLI, or your own workflow) happens beforehand. Sending footage to cloud AI models sends video and audio to that provider — only use recordings you are allowed to share.

---

## How this was built and tested

- **Built with** Google Antigravity (Gemini 4 Neon) and reviewed with Claude.
- **Always back up your NLE project first** before importing or editing on production timelines.
- **Tested on:**
  - macOS (Apple Silicon), Python 3.9+ syntax validated, `ruff` + `bandit -ll` clean, 34 automated unit and synthetic FFmpeg tests (including 25 fps, 29.97 drop-frame, mixed 25 + 50 fps native TC parsing, 44.1 kHz resampling, multi-stream audio, audio-only/video-only clips, neighbor-word isolation, split-utterance outtakes, atomic rollback/cleanup warnings, cp1252 stdout, and Windows-reserved filenames).
  - Official ASWF `opentimelineio` 0.18.1 schema validation.
  - Real 4K 25 fps Sony footage (9 recordings, ~31 min raw → 10 tightly cut edit clips + 7 grouped line sections with 55 alternatives + 126 other usable + 83 unusable; 0 notes) and real 50 fps 2-stream OBS footage imported live into **DaVinci Resolve Studio 21.2.1** (0 offline clips, 281/281 linked V1/A1 clips, 18/18 timeline span markers, 271/271 clip markers, multi-stream channel mapping `[1,2]` vs `[3,4]` verified).
  - Real 4K 25 fps Sony footage imported live into **Adobe Premiere Pro 26.5.2** (macOS): `3840 × 2160` at `25,00p` automatically via `PremierePro_OTIO` metadata, 281/281 `V1` and 281/281 `A1` clips online, 18/18 timeline span markers with exact frame positions, durations, colors, and notes; clip-level markers and Resolve `Link Group ID` linking are ignored by Premiere 26.5.2.
  - A takeplan for 58 script lines, made by GPT-6.3 Astra in Codex CLI 0.177.4 from 8 full-length 360p copies (74 minutes): 58 takes → 96 edit clips, imported live into **DaVinci Resolve Studio 21.2.1**.
  - **Not yet live-tested:** the starter `PROMPT.txt` from start to finish in Codex CLI, DaVinci Resolve Free (same OTIO importer as Studio, not independently verified on this build), Final Cut Pro, and Windows.
- **License:** Provided under the [Cutting Clockwork Free Use License 1.0](LICENSE) — provided "as is", without warranty.

---

## Help and feedback

- Found a bug or want to suggest an improvement? Open an issue on GitHub with your OS, NLE version, and the generated `.md` report (without private footage).
- Want an email when a new version is out? Click **Watch → Custom → Releases** at the top of this page.
- Want this set up for your own team? Business enquiries: cuttingclockwork@gmail.com

---

## License

[Cutting Clockwork Free Use License 1.0](LICENSE) — free to use for personal and client work; redistribution or resale is not permitted.

---

## Technical details

- **Package layout:** `ai_rough_cut.py` (CLI) + `rough_cut_lib/` (`timecode.py`, `takes.py`, `media.py`, `tight_cut.py`, `layout.py`, `export.py`).
- **Waveform tight cutting:** resamples audio to 48 kHz mono with an 80 Hz high-pass filter, computes integrated loudness (`ebur128`) and frame-accurate RMS (`astats`, using exact integer samples for 24/25/30/50/60 fps and zero-drift 10 ms subframe resampling for fractional NTSC rates). Rescues clipped word starts/tails within `max_fix`, trims short neighbor-word bleed (`<= residue`), and removes dead-air pauses inside continuous takes (`>= min_cut`).
- **Safety guarantees:** source files are never opened for writing; each output file is staged to a sibling temporary file, existing targets are backed up before replacement via `os.replace` (per-file atomic, with best-effort multi-file rollback restoring backups if any rename fails); external commands always pass argument lists (never `shell=True`) with resolved paths and explicit timeouts.
