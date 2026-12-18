# Quality & Security Report — `ai-rough-cut` v1.0.0

*Prepared: 6 December 2026 (Antigravity, Gemini 4 Neon). Ready for read-only code review by Claude (target: 10/10, trial Option A).*

## 1. Security checklist (`github/RELEASES.md`)

| Rule | Status | Verification |
|---|---|---|
| Source media/projects never modified, moved, or deleted | Pass | All media accesses are read-only (`ffprobe`, `ffmpeg -i`); `test_export_cli.py` verifies identical SHA-256 hashes of every synthetic source clip before and after 3 CLI runs. |
| Deletions limited to own temp/cache files | Pass | Only `.ai-rough-cut-<pid>-<idx>.tmp`/`.bak`, cache temp files (`tempfile.mkstemp` in per-user cache dir), and stale `<name> not-used.{otio,fcpxml}` on `--overwrite` are unlinked. |
| External tools invoked with argument lists (never `shell=True`) | Pass | All `subprocess.run` calls in `rough_cut_lib/media.py` pass explicit `list[str]`, resolved absolute paths (safe against leading `-` filenames), UTF-8 decoding, and timeouts (`120 s` / `1800 s`). |
| No deprecated Resolve API calls | N/A | Zero Resolve API dependency; standalone file exporter. |
| No network connections | Pass | Fully offline; zero HTTP/socket imports. |
| No secrets, tokens, personal paths, or private emails | Pass | Verified across all files in `github/ai-rough-cut/`; only public `cuttingclockwork@gmail.com` in `README.md` per `RELEASES.md`. |
| No client names, products, folder structures, or real footage | Pass | Only synthetic FFmpeg test clips generated in `tempfile.TemporaryDirectory()` during test runs; `examples/takeplan-example.json` uses generic `C0001`/`C0002` examples. |

## 2. Automated static & unit checks

- **Unit & synthetic FFmpeg tests:** `python3 -m unittest discover -s tests -v` — **34/34 passed** (`test_timecode.py`, `test_takes.py`, `test_media_and_cut.py`, `test_layout.py`, `test_export_cli.py`).
- **Linter:** `uvx ruff check .` — **0 issues** (`All checks passed!`).
- **Security scanner:** `uvx bandit -r . -ll` — **0 issues** (Medium/High = 0 across source and tests).
- **Python 3.9 syntax check:** `ast.parse(..., feature_version=(3, 9))` across all 13 `.py` files — **OK**.
- **File size discipline (< 40,000 bytes per file):** largest file is `rough_cut_lib/layout.py` (39,380 bytes); all other modules are 5–23 KB.
- **Official OTIO schema check:** `uvx --with opentimelineio` (ASWF `opentimelineio` 0.18.1) successfully parsed v4 `Hook Rough Cut v1.otio` (2 tracks, 281 clips/track, 18 timeline markers, 271 clip markers; re-verified 8 Dec 2026).

## 3. Empirical measurements (DaVinci Resolve Studio 21.2.1, macOS)

### 3.1 OTIO capability probes (`CC Video 4 demo test`, 6 Dec 2026)
- **Clip colors (`Orange`, `Chocolate`):** exported a timeline with colored clips via `Timeline.Export(..., EXPORT_OTIO)` and re-imported via `ImportTimelineFromFile`. Resolve 21.2.1 neither writes nor imports timeline clip colors in `.otio` (`GetClipColor()` returned `""`).
- **Duration markers & clip-level markers:** Resolve 21.2.1 imports both timeline span markers (`duration > 1`) and clip-level markers (`Blue`, `Purple`, `Cyan`, `Red`, `Yellow`, `Green`) cleanly with exact frame positions, names, and notes. Note: Resolve's `Sand` marker color exports as OTIO `GREEN`.
- **Multi-stream audio selection:** Resolve 21.2.1 honors `Resolve_OTIO.Channels` (`Source Track ID` 0-based) on import: tested on real 50 fps 2-stream OBS footage (`--audio-stream 1` → `channel_idx: [1, 2]`, `--audio-stream 2` → `channel_idx: [3, 4]`, 1 stereo track).

### 3.2 Real-footage end-to-end test (Video 3 hook: 9 × 4K 25 fps Sony clips, ~31 min raw — re-run on v4, 8 Dec 2026)
- Command: `ai_rough_cut.py` on `takeplan-v2.json` + WhisperX transcripts + 9 Sony clips (`--fps 25`, default waveform tight-cut & single-timeline layout).
- Result (re-run on v4, 8 Dec 2026; frame-for-frame identical to v3): `7 takes → 10 edit clips (35.0 s / 876 frames at 25 fps); 8 edit markers (7 checks); outtakes: 7 line groups (55 alts), 126 other usable, 83 unusable; 0 notes.` (`V1=281`, `A1=281`, `18` timeline markers, `271` clip markers; ASWF `opentimelineio` 0.18.1 OK).
- Measured CLI runtime on the 9 Sony 4K clips (~31 min raw, 7 Dec 2026): **`5.93 s` cold** (`--no-cache`, full FFmpeg waveform & loudness analysis) and **`2.45 s` cached**.
- Measured WhisperX vs speech-mask boundary offsets on all 7 hook takes (basis for `jitter = CutParams.max_fix = 5 f` / 200 ms):
  - Take 1: head `0 f`, tail `0 f` · Take 2: head `2 f` (continuous), tail `0 f` · Take 3: head `0 f`, tail `1 f` (continuous) · Take 4: head `0 f`, tail `2 f` (continuous) · Take 5: head `0 f`, tail `0 f` · Take 6: head `0 f`, tail `5 f` (continuous, `"me."` tail) · Take 7: head `0 f`, tail `0 f`. Max continuous offset = **5 f** (`0` separated un-transcribed speech segments).
- Waveform tight-cutting removed 5 internal dead-air pauses across the 5 merged pieces and rescued a `+1 f` clipped word tail on Line 3–4, with **0 false check markers** (only the 7 takeplan AI doubts).
- Live import in Resolve Studio 21.2.1 (`Hook Rough Cut v1 (ai-rough-cut)`, v3 re-verified 6 Dec 2026):
  - `V1 = 281`, `A1 = 281`, `0` offline, `281/281` linked (`GetLinkedItems()`).
  - `18/18` timeline markers imported with exact durations (`P1` Blue, 7 × `Check line N` Red aligned to exact cut starts, `Not used` Yellow, 7 × `Line N` Green spans, `Other usable takes` Yellow span, `Unusable` Red span).
  - `271/271` clip markers imported onto the outtake clips.
- Live FCPXML import in Resolve Studio 21.2.1: `V1 = 281`, `A1 = 281`, `0` markers (known Resolve FCPXML limitation; `.otio` is primary for Resolve).

### 3.3 Live import in Adobe Premiere Pro 26.5.2 (macOS, 6 Dec 2026)
- Imported `Hook Rough Cut v1.otio` into copied test project `CC Video 4 ai-rough-cut test.prproj` and verified visually plus via gzipped `.prproj` XML inspection:
  - **Without `PremierePro_OTIO` metadata:** Premiere defaulted to `1920 × 1080` (cropping 4K Sony clips).
  - **With `PremierePro_OTIO` metadata (`VideoResolution`, `VideoFrameRate`, `AudioFrameRate`, `PixelAspectRatio` on `Stack.1`):** Premiere opened directly at **`3840 × 2160 (1,0)`**, **`25,00p`**, **`48000 Hz - Stereo`**, exact duration `00:20:01:08` — zero manual sequence resizing needed.
  - **Clips & timeline markers (measured on v2 output, 6 Dec 2026; v3 counts are 126 other usable / 83 unusable per §3.2):** `281/281` `VideoClipTrackItem`, `281/281` `AudioClipTrackItem`, all 9 clips online; `18/18` `DVAMarker` timeline markers with exact tick-level start frames and span durations (`P1` Blue, `Check line 1–7` Red, `Not used` Yellow, `Line 1–7` Green span bars, `Other usable takes (129)` Yellow span bar, `Unusable (79)` Red span bar) and full comments visible in the Markers panel.
  - **Measured Premiere 26.5.2 OTIO limitations:** Premiere does not import OTIO clip-level markers (`Clip.2.markers`: `0/271`) and does not link `V1`/`A1` from `Resolve_OTIO.Link Group ID` (`LinkGroups=0`).

## 4. Not yet live-tested
- DaVinci Resolve Free 21.2 (same documented OTIO importer, not independently tested on this machine).
- Final Cut Pro 13 (not installed on test Mac).
- Windows 10/11 (defensive UTF-8, `os.replace`, absolute paths, no `fcntl`, and Windows reserved filename sanitization are unit-tested, not live-run on Windows).

## 5. Review log

### Review v1 (`ai-rough-cut-1.0.0-claude.md`, 6 Dec 2026 — 7/10) — all 16 points resolved in v2

| # | Severity | Resolution in v2 | Test |
|---|---|---|---|
| 1 | **blocking** | `expand_take` (`tight_cut.py`) now scans `[start_f, ns)` and `[ne, end_f)` on `mask`, keeps all speech inside the planned range (`ns = min(...)`, `ne = max(...)`), and flags un-transcribed speech via `expand_note` (RED marker). Verified live on Video 3 hook Line 6 (`me.` tail preserved + flagged in v2; v3: preserved without false marker since 5 f ≤ jitter). | `test_expand_take_preserves_untranscribed_speech_head_and_tail` |
| 2 | important | `atomic_write` (`export.py`) backs up existing targets to `.bak` before replacing via `os.replace` and restores all backups + cleans `.tmp` and newly created files if a later rename fails; README/QUALITY updated to state per-file atomic + best-effort multi-file rollback. | `test_atomic_write_rollback_on_second_replace_restores_backups` |
| 3 | important | Dropped `c["base"]` guard in `ai_rough_cut.py` so 50 fps clips without embedded TC warn when takeplan timecodes differ from source fps; documented top-level `"fps"` in `README.md`. | `test_50fps_zero_tc_warning_and_exact_otio_numbers` |
| 4 | important | Aligned `README.md` and `ai_rough_cut.py` docstring strictly to measured facts (Resolve Studio 21.2.1 & Premiere Pro 26.5.2 live-tested; Resolve Free & Final Cut Pro not yet live-tested; bidirectional TC claim scoped to takeplan AI-doubt markers). | Doc check |
| 5 | important | `merge_adjacent_takes` preserves `plan_a`/`plan_b` per piece and `tighten_pieces` reports cut deltas relative to planned bounds instead of post-`expand_take`. | `test_merged_takes_with_inner_cut_maps_second_take_pos` |
| 6 | minor | Separate `--separate-not-used` timeline markers now pass through `merge_timeline_markers(..., total_frames=out_len)`. | `test_2997_drop_frame_and_separate_group_gap_zero_and_wav_first_fps` |
| 7 | minor | Stale `not-used` files in separate mode with empty outtakes are now only removed when `--overwrite` is passed. | `test_2997_drop_frame_and_separate_group_gap_zero_and_wav_first_fps` |
| 8 | minor | Outtake handles clamped at neighbor midpoints and trimmed via `_largest_free_span` against `used + claimed`; zero overlapping source frames across non-chosen outtakes (re-verified on Video 3 hook: 29,997 f vs 30,033 f). | `test_outtakes_have_zero_overlapping_source_ranges` |
| 9 | minor | `isinstance(plan, dict)` checked immediately after `json.loads` before `_pick`. | `test_invalid_inputs_write_nothing` |
| 10 | minor | `probe_media` errors on non-required outtake-only clips are caught, logged as a note, and skipped. | `test_50fps_zero_tc_warning_and_exact_otio_numbers` |
| 11 | minor | Default `--fps` now searches `required` for the first clip with a video framerate (skipping leading WAVs). | `test_2997_drop_frame_and_separate_group_gap_zero_and_wav_first_fps` |
| 12 | minor | `probe_media` tracks `has_video_stream`; clips with an unreadable video fps fall back to timeline fps with a warning note instead of silently becoming audio-only. | Code check |
| 13 | minor | `default_cache_dir()` moved to per-user OS cache (`~/Library/Caches`, `%LOCALAPPDATA%`, `$XDG_CACHE_HOME`); `_write_cache` uses `tempfile.mkstemp`; cache `OSError` falls back gracefully to uncached operation. | `test_probe_envelope_loudness_cache_and_44k_ntsc` |
| 14 | minor | Takeplan and transcript JSON files now read with `encoding="utf-8-sig"` (supports Windows UTF-8 BOM). | `test_50fps_zero_tc_warning_and_exact_otio_numbers` |
| 15 | minor | CLI stdout summary uses ASCII `->` and `sys.stdout.reconfigure(errors="replace")` for Windows cp1252 safety. | `test_export_cli.py` |
| 16 | minor | Added `--audio-stream` limitation for Premiere Pro `.otio` and `.fcpxml` to `README.md`. | Doc check |

- **Additional regression tests added:** 29.97 DF end-to-end (`tcStart="8999991/2500s"`, `tcFormat="DF"`, exact OTIO frame math), 50 fps → 25 fps exact OTIO `source_range` values, and merged takes split by internal pause cut (`map_takes_to_segments`).
- **Live re-test (6 Dec 2026):** Video 3 hook regenerated and re-imported in DaVinci Resolve Studio 21.2.1 (`V1=281`, `A1=281`, `281/281` linked, `18` timeline markers, `271` clip markers, `0` offline, ASWF `opentimelineio` 0.18.1 OK).

### Review v2 (`ai-rough-cut-1.0.0-v2-claude.md`, 6 Dec 2026 — 8/10) — all 9 points B1–B9 resolved in v3

| # | Severity | Resolution in v3 | Test |
|---|---|---|---|
| B1 | important | `expand_take` (`tight_cut.py`) restricts head/tail missed-speech scans strictly between neighboring transcribed words (`[max(0, start_f, prev_end), ns)` and `[ne, min(end_f, next_start))`), eliminating neighbor-word false markers and preserving clean cuts on Scenarios A, B, and D. | `test_expand_take_ignores_transcribed_neighbor_words_scenarios_a_b_d` |
| B2 | important | `expand_take` `jitter` defaults to `CutParams.max_fix` (200 ms = 5 f @ 25 fps), passed explicitly from `build_main_edit`; empirically verified against all 7 Video 3 hook takes (max continuous WhisperX offset = 5 f on Take 6, 0 separated speech); §3.2 updated with v3 live run (`0 notes`). | `test_expand_take_continuous_onset_within_max_fix_is_not_flagged` |
| B3 | important | Replaced `_largest_free_span` with `_all_free_spans` in `build_outtakes` (`layout.py`): every free spoken span outside the edit becomes its own non-overlapping outtake clip with per-span `text` and `classify_fluency(sub_words)`. | `test_outtakes_keep_all_free_spans_around_middle_chosen_take` |
| B4 | minor | `map_takes_to_segments` (`layout.py`) matches segments by take object identity, restricts `forward` to a contiguous segment run, tracks assigned segment indices per take for `earlier_in_first`, and removes unused `dur`/`matched_segments`. | `test_map_takes_to_segments_duplicate_non_adjacent_and_merged_no_inner_cut` |
| B5 | minor | `atomic_write` (`export.py`) raises an `OSError` listing leftover `.bak` paths if restore fails during rollback; post-commit `.bak`/`remove_stale` unlink errors are returned as non-fatal cleanup warnings printed to `stderr` with exit code `0`. | `test_atomic_write_mixed_new_and_existing_backup_fail_stale_warn_and_restore_fail`, `test_cli_cp1252_stdout_with_non_ascii_name_and_cleanup_warning_exit_zero` |
| B6 | minor | `arrange_outtakes_timeline` omits the redundant `"Not used"` marker and leading `group_gap` in `--separate-not-used` mode so `Line 1` starts cleanly at frame `0`; `merge_timeline_markers` also shrinks shifted span-marker durations so they never spill into the next group. | `test_2997_drop_frame_and_separate_group_gap_zero_and_wav_first_fps`, `test_merge_timeline_markers_shrinks_shifted_span_duration` |
| B7 | minor | Updated `README.md`, `CHANGELOG.md`, and `examples/takeplan-example.json` with exact test counts (`33`), exact v3 live counts, and honest Resolve Studio vs Resolve Free wording. | Doc check |
| B8 | minor | SMPTE timecodes (`HH:MM:SS:FF`) now parse at each clip's own native `ffprobe` fps by default (supporting mixed Sony 25 fps + OBS 50 fps clips in one takeplan); top-level `"fps"` in takeplan is an optional override. | `test_50fps_zero_tc_warning_and_exact_otio_numbers` |
| B9 | minor | Added `CACHE_SCHEMA = "rms48k-hp80-v1"` to waveform and loudness cache keys in `rough_cut_lib/media.py`. | `test_probe_envelope_loudness_cache_and_44k_ntsc` |

- **Additional missing tests from v2 added:** `measure_envelope` with `cache_dir` pointing to an existing regular file (#13) and CLI with redirected `cp1252` `stdout` + non-ASCII clip/timeline name (#15). Total suite: **33/33 passed**.
- **Live re-test (v3, 6 Dec 2026):** Video 3 hook regenerated (`0 notes`, 7 line groups / 55 alts / 126 other usable / 83 unusable) and re-imported live into DaVinci Resolve Studio 21.2.1 (`V1=281`, `A1=281`, `281/281` linked, `18/18` timeline markers, `271/271` clip markers, `0` offline, ASWF `opentimelineio` 0.18.1 OK).
- **Review v3 (`ai-rough-cut-1.0.0-v3-claude.md`, 8 Dec 2026 — 9/10) — all 6 points R1–R6 resolved (v4):**
  - **R1 (important):** `expand_take` caps `prev_end` and `next_start` with `MAX_WORD_SEC` (1.0 s, matching `bound_utterance`) so bloated WhisperX silence on a neighbor word never hides un-transcribed speech inside the planned take (`test_expand_take_caps_bloated_neighbor_word_silence_r1`).
  - **R2–R6 (minor):** removed `"fps": 25` from `examples/takeplan-example.json` and `README.md` snippet; suppressed native-fps ambiguity note when `tc_max_ff >= round(fps)` (e.g. OBS 50 fps with `FF >= 25`); aligned §3.3 & v1 #1 notes; full `str(bak)`/`str(target)`/`str(stale)` paths + `stderr` warning on `BaseException` during rollback (tested with `KeyboardInterrupt`); added `.lufs` cache check to `CACHE_SCHEMA` test. Total suite: **34/34 passed**, `ruff`: 0, `bandit -ll`: 0, Python 3.9 AST: OK.
- **Review v4 (`ai-rough-cut-1.0.0-v4-claude.md`, 8 Dec 2026 — 9,5/10) — all 3 minor points K1–K3 resolved (v5):**
  - **K1:** Re-ran `ai_rough_cut.py` on v4/v5 against `videos/03-ai-taken/montage/p1/takeplan-v2.json` + all 9 Sony 4K clips (8 Dec 2026): exact frame-for-frame match (`7 takes -> 10 edit clips, 35.0 s / 876 f, 8 edit markers / 7 checks, 7 line groups / 55 alts / 126 other usable / 83 unusable, 0 notes`, `V1=281`, `A1=281`, `18` timeline markers, `271` clip markers, ASWF `opentimelineio` 0.18.1 OK); §2 and §3.2 updated.
  - **K2:** Tightened R5 path assertions in `tests/test_export_cli.py` subcases `(c)` (`str(stale)`), `(d)` (`str(root / ".ai-rough-cut-")`), and `(e)` (`str(root / ".ai-rough-cut-")`).
  - **K3:** Updated `rough_cut_lib/tight_cut.py:114-116` comment to state accurately that a neighbor word genuinely longer than `1 s` may be flagged on the safe side (`kept — listen`).

## Release 1.0.2 (18 December 2026, documentation only)

- Changes: `README.md`, `CHANGELOG.md`, version number, and `starter/` (`PROMPT.txt`, `script.txt`). No change to how the script works.
- Checks: 34/34 tests passed; `ruff check .` clean.
- Review by Antigravity, round 1 (7.5/10): all three points processed. Codex CLI setup steps added, required ChatGPT plans corrected, Astra test and untested prompt route added to the README. The API key route was left out because it has not been tested.
- Review by Antigravity, round 2 (9/10, no blocking points): all three points processed (official installers that also update, terminal steps that work with default settings, folder trust prompt).
- Review by Antigravity, round 3 (9.5/10): the one remaining point (open a new terminal window after installing) was processed with the reviewer's replacement text.
