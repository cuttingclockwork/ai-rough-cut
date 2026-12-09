#!/usr/bin/env python3
"""Build an editable rough-cut timeline (.otio + .fcpxml) directly from a takeplan and transcripts.

Zero pip installs, zero NLE API lock-in: pure Python 3.9+ standard library plus FFmpeg/ffprobe.
Tested live in DaVinci Resolve Studio 21.2.1 and Adobe Premiere Pro 26.5.2 (.otio); also writes
.fcpxml 1.10 for Final Cut Pro and targets DaVinci Resolve Free (both not yet live-tested).

Default layout (single timeline):
  - Left:  tightly cut chosen takes on V1/A1 (waveform pause-norm) with BLUE block markers
           and RED check/doubt markers.
  - Right: after a 15 s gap + YELLOW "Not used" marker, grouped outtakes:
           (1) per-line groups (chosen uncut take + AI doubt alternative + fluent alternatives),
           (2) Other usable takes, and (3) Unusable attempts.

Use --separate-not-used to write outtakes into a second timeline file, --no-outtakes to omit
outtakes, or --no-tight-cut to keep raw takeplan timestamps without FFmpeg waveform analysis.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

# Support direct execution (`python3 ai_rough_cut.py`) from any working directory
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rough_cut_lib import VERSION
from rough_cut_lib.export import atomic_write, build_fcpxml, build_otio, build_report
from rough_cut_lib.layout import (
    TIGHT_GAP_SEC,
    arrange_outtakes_timeline,
    build_edit_markers,
    build_main_edit,
    build_outtakes,
    merge_timeline_markers,
    parse_takeplan,
)
from rough_cut_lib.media import (
    REF_MIX_LUFS,
    SILENCE_DBFS,
    compute_threshold,
    default_cache_dir,
    find_media_file,
    measure_envelope,
    measure_loudness,
    probe_media,
    speech_mask,
)
from rough_cut_lib.takes import clip_stem, load_transcripts
from rough_cut_lib.tight_cut import CutParams
from rough_cut_lib.timecode import (
    InputError,
    frames_to_tc,
    parse_fps,
    safe_filename,
    seconds_to_frames,
    tc_to_frames,
)


def _pick(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _load_clips(
    args: argparse.Namespace,
    plan: dict[str, Any],
    plan_path: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str], list[str]]:
    for folder in args.media or []:
        if not Path(folder).is_dir():
            raise InputError(f"--media {folder}: directory does not exist")

    transcripts, notes = load_transcripts(args.transcript, plan_path)

    required: list[str] = []
    raw_takes = plan.get("takes") if isinstance(plan.get("takes"), list) else []
    raw_doubts = _pick(plan, "doubts", "twijfel", default=[]) or []
    alt_entries = [
        _pick(d, "alternative", "alternatief")
        for d in raw_doubts
        if isinstance(d, dict)
    ]
    for entry in [*raw_takes, *alt_entries]:
        stem = clip_stem(entry.get("clip")) if isinstance(entry, dict) else ""
        if stem and stem not in required:
            required.append(stem)

    clips: dict[str, dict[str, Any]] = {}
    for name in required + sorted(set(transcripts) - set(required)):
        tr_entry = transcripts.get(name) or {}
        media_path = find_media_file(name, tr_entry.get("path"), args.media or [])
        if media_path:
            try:
                meta = probe_media(media_path)
            except InputError as exc:
                if name in required:
                    raise
                notes.append(f"{name}: media unreadable ({exc}); omitted from outtakes")
                continue
            clips[name] = {
                **meta,
                "path": media_path,
                "words": tr_entry.get("words") or [],
                "has_transcript": name in transcripts,
            }
        elif name not in required:
            notes.append(f"{name}: transcript present, but source media not found (--media); omitted from outtakes")

    return clips, transcripts, required, notes


def build_project(args: argparse.Namespace) -> tuple[dict[Path, str], str, list[Path]]:
    """Build all output contents in memory before touching disk. Raises InputError on invalid inputs."""
    plan_path = Path(args.takeplan)
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InputError(f"Could not read takeplan {plan_path}: {exc}") from None

    if not isinstance(plan, dict):
        raise InputError(f"{plan_path.name}: expected a JSON object with 'takes' (and optional 'doubts' list)")
    raw_doubts = _pick(plan, "doubts", "twijfel", default=[])
    raw_missing = _pick(plan, "missing", "ontbreekt", default=[])
    if not isinstance(raw_doubts if raw_doubts is not None else [], list):
        raise InputError(f"{plan_path.name}: 'doubts' must be a list")
    if raw_missing is not None and not (isinstance(raw_missing, list) and all(isinstance(x, str) for x in raw_missing)):
        raise InputError(f"{plan_path.name}: 'missing' must be a list of strings")

    clips, transcripts, required, notes = _load_clips(args, plan, plan_path)

    first_video_fps = next(
        (clips[n]["fps"] for n in required if n in clips and clips[n]["fps"]),
        None,
    )
    fps = parse_fps(args.fps) if args.fps else (first_video_fps or Fraction(25))
    plan_tc_fps = parse_fps(plan["fps"], '"fps" in takeplan') if plan.get("fps") is not None else None
    try:
        start_frame = tc_to_frames(args.start, fps)
    except ValueError as exc:
        raise InputError(f"--start: {exc}") from None
    start_df = ";" in args.start

    for name, c in clips.items():
        if c.get("has_video_stream") and not c["fps"]:
            c["fps"] = fps
            notes.append(f"{name}: video stream has unreadable framerate; assuming timeline fps ({float(fps):g})")
        cfps = c["fps"] or fps
        tr_tc = (transcripts.get(name) or {}).get("start_tc")
        c["tc"] = c["tc"] or tr_tc
        try:
            c["base"] = Fraction(tc_to_frames(c["tc"], cfps)) / cfps if c["tc"] else Fraction(0)
        except ValueError:
            notes.append(f"{name}: unreadable start timecode {c['tc']!r}; assuming 00:00:00:00")
            c["base"], c["tc"] = Fraction(0), None
        if tr_tc and c["tc"] and tr_tc != c["tc"]:
            try:
                differs = tc_to_frames(tr_tc, cfps) != tc_to_frames(c["tc"], cfps) or (";" in tr_tc) != (";" in c["tc"])
            except ValueError:
                differs = True
            if differs:
                notes.append(f"{name}: start TC {c['tc']} (ffprobe) differs from {tr_tc} (transcript); using ffprobe")
        c["df"] = ";" in (c["tc"] or "")
        c["asset_duration"] = Fraction(math.floor(c["duration"] * cfps)) / cfps
        c["end_frame"] = math.floor(c["asset_duration"] * fps)
        if c["fps"] and (c["fps"] / fps).denominator != 1 and (fps / c["fps"]).denominator != 1:
            notes.append(
                f"{name}: {float(c['fps']):g} fps clip on a {float(fps):g} fps timeline (non-integer ratio): "
                "verify cut points and markers"
            )

    def source_tc(clip_name: str, frame: int) -> str:
        c = clips[clip_name]
        cfps = c["fps"] or fps
        display_fps = plan_tc_fps or cfps
        tc_frame = round((c["base"] + Fraction(frame) / fps) * display_fps)
        return frames_to_tc(tc_frame, display_fps, c["df"] and display_fps == cfps)

    takes, errors, plan_notes = parse_takeplan(plan, clips, fps, plan_tc_fps)
    if errors:
        raise InputError("Takeplan validation failed; nothing was written:\n- " + "\n- ".join(errors))
    notes.extend(plan_notes)

    params = CutParams.for_fps(
        fps,
        margin_in=args.margin_in,
        margin_out=args.margin_out,
        margin_end=args.margin_end,
        min_cut=args.min_cut,
    )

    used_clips = list(dict.fromkeys(t["clip"] for t in takes))
    masks: dict[str, list[bool]] = {}
    if not args.no_tight_cut:
        cache_dir = None if args.no_cache else (Path(args.cache_dir) if args.cache_dir else default_cache_dir())
        for name in used_clips:
            c = clips[name]
            if not c["audio_streams"]:
                notes.append(f"{name}: video-only clip (no audio stream); skipped waveform tight-cutting")
                continue
            stream_idx = args.audio_stream
            if stream_idx > c["audio_streams"]:
                notes.append(
                    f"{name}: has {c['audio_streams']} audio stream(s), requested --audio-stream {stream_idx}; using stream 1"
                )
                stream_idx = 1
            levels = measure_envelope(c["path"], fps, audio_stream=stream_idx, cache_dir=cache_dir)
            if not levels:
                notes.append(f"{name}: empty audio waveform measured; skipped waveform tight-cutting")
                continue
            lufs = measure_loudness(c["path"], audio_stream=stream_idx, cache_dir=cache_dir)
            threshold = compute_threshold(lufs, silence_dbfs=args.silence_db, ref_lufs=args.ref_lufs)
            masks[name] = speech_mask(levels, threshold=threshold, dip_frames=params.dip_frames)

    segments, cut_report, edit_notes = build_main_edit(
        takes, clips, masks, fps, tight_cut=not args.no_tight_cut, params=params
    )
    notes.extend(edit_notes)
    edit_length = segments[-1]["pos"] + (segments[-1]["b"] - segments[-1]["a"]) if segments else 0

    for name in used_clips:
        if not clips[name]["has_transcript"]:
            notes.append(f"{name}: no transcript loaded; skipped word checks and outtakes for this clip")

    clip_order = [n for n in used_clips + sorted(set(clips) - set(used_clips)) if clips[n]["has_transcript"]]
    handle_frames = seconds_to_frames(0.16, fps, 1)
    section_gap = seconds_to_frames(args.section_gap, fps, 0)
    group_gap = seconds_to_frames(args.group_gap, fps, 0)

    line_groups: list[dict[str, Any]] = []
    other_usable: list[dict[str, Any]] = []
    unusable: list[dict[str, Any]] = []
    outtake_rows: list[dict[str, Any]] = []
    outtake_markers: list[dict[str, Any]] = []
    group_pos: dict[str, int] = {}

    if not args.no_outtakes:
        line_groups, other_usable, unusable, out_notes = build_outtakes(
            takes, segments, plan, clips, clip_order, fps, plan_tc_fps, source_tc, handle_frames
        )
        notes.extend(out_notes)
        out_start = 0 if args.separate_not_used else edit_length
        outtake_rows, outtake_markers, group_pos, _ = arrange_outtakes_timeline(
            line_groups,
            other_usable,
            unusable,
            start_pos=out_start,
            section_gap=section_gap,
            group_gap=group_gap,
            fps=fps,
            timeline_start=start_frame,
            start_df=start_df,
            include_lead_gap=not args.separate_not_used,
        )

    edit_markers = build_edit_markers(
        takes,
        segments,
        plan,
        clips,
        fps,
        tight_cut=not args.no_tight_cut,
        tight_gap=args.tight_gap,
        edit_length=edit_length,
        source_tc=source_tc,
        group_pos=group_pos,
        timeline_start=start_frame,
        start_df=start_df,
        separate_not_used=args.separate_not_used,
    )

    for name, c in clips.items():
        if not (c.get("tc_used") and c["fps"]):
            continue
        if plan_tc_fps is not None and c["fps"] != plan_tc_fps:
            notes.append(
                f"{name}: takeplan timecodes read at {float(plan_tc_fps):g} fps (takeplan \"fps\") "
                f"from start TC {c['tc'] or '00:00:00:00'} ({float(c['fps']):g} fps source); "
                "double-check the first take"
            )
        elif plan_tc_fps is None and c["fps"] != fps and c.get("tc_max_ff", -1) < round(fps):
            notes.append(
                f"{name}: takeplan timecodes read at clip's native {float(c['fps']):g} fps from start TC "
                f"{c['tc'] or '00:00:00:00'} (timeline is {float(fps):g} fps); "
                f'set "fps": {float(fps):g} in takeplan if your timecodes use timeline fps'
            )

    version_tag = _pick(plan, "version", "versie")
    timeline_name = args.name or f"Rough Cut {version_tag or plan_path.stem}"
    out_dir = Path(args.out) if args.out else plan_path.parent
    if not out_dir.is_dir():
        raise InputError(f"--out {out_dir}: directory does not exist")

    base_name = safe_filename(timeline_name)
    paths = {
        ".otio": out_dir / f"{base_name}.otio",
        ".fcpxml": out_dir / f"{base_name}.fcpxml",
        " not-used.otio": out_dir / f"{base_name} not-used.otio",
        " not-used.fcpxml": out_dir / f"{base_name} not-used.fcpxml",
        ".md": out_dir / f"{base_name}.md",
    }

    active_keys = [".otio", ".fcpxml", ".md"]
    if args.separate_not_used and outtake_rows:
        active_keys += [" not-used.otio", " not-used.fcpxml"]
    if not args.overwrite:
        existing = [paths[k].name for k in active_keys if paths[k].exists()]
        if existing:
            raise InputError(
                f"Already exists: {', '.join(existing)}. Choose a different --name or pass --overwrite."
            )

    main_rows = [{"pos": s["pos"], "clip": s["clip"], "a": s["a"], "b": s["b"]} for s in segments]
    files: dict[Path, str] = {}
    stale: list[Path] = []

    if args.separate_not_used:
        files[paths[".otio"]] = build_otio(
            timeline_name, main_rows, edit_markers, clips, fps, start_frame, args.otio_url, args.audio_stream
        )
        files[paths[".fcpxml"]] = build_fcpxml(
            timeline_name, main_rows, edit_markers, clips, fps, start_frame, start_df
        )
        if outtake_rows:
            nu_name = f"{timeline_name} not-used"
            out_len = outtake_rows[-1]["pos"] + outtake_rows[-1]["b"] - outtake_rows[-1]["a"]
            safe_out_markers = merge_timeline_markers(outtake_markers, [], total_frames=out_len)
            files[paths[" not-used.otio"]] = build_otio(
                nu_name, outtake_rows, safe_out_markers, clips, fps, start_frame, args.otio_url, args.audio_stream
            )
            files[paths[" not-used.fcpxml"]] = build_fcpxml(
                nu_name, outtake_rows, safe_out_markers, clips, fps, start_frame, start_df
            )
        else:
            notes.append("No unused takes found for separate not-used timeline.")
            if args.overwrite:
                stale = [paths[k] for k in (" not-used.otio", " not-used.fcpxml") if paths[k].exists()]
    else:
        combined_rows = main_rows + outtake_rows
        total_len = (combined_rows[-1]["pos"] + combined_rows[-1]["b"] - combined_rows[-1]["a"]) if combined_rows else 0
        combined_markers = merge_timeline_markers(edit_markers, outtake_markers, total_frames=total_len)
        files[paths[".otio"]] = build_otio(
            timeline_name, combined_rows, combined_markers, clips, fps, start_frame, args.otio_url, args.audio_stream
        )
        files[paths[".fcpxml"]] = build_fcpxml(
            timeline_name, combined_rows, combined_markers, clips, fps, start_frame, start_df
        )
        if args.overwrite:
            stale = [paths[k] for k in (" not-used.otio", " not-used.fcpxml") if paths[k].exists()]

    written_paths = [*files.keys(), paths[".md"]]
    files[paths[".md"]] = build_report(
        {
            "name": timeline_name,
            "plan_path": plan_path,
            "takes": takes,
            "segments": segments,
            "cut_report": cut_report,
            "edit_markers": edit_markers,
            "line_groups": line_groups,
            "other_usable": other_usable,
            "unusable": unusable,
            "notes": notes,
            "missing": raw_missing or [],
            "fps": fps,
            "start": start_frame,
            "start_df": start_df,
            "edit_length": edit_length,
            "tight_cut": not args.no_tight_cut,
            "separate_not_used": args.separate_not_used,
            "no_outtakes": args.no_outtakes,
            "otio_url": args.otio_url,
            "source_tc": source_tc,
            "written_paths": written_paths,
        }
    )

    doubt_count = sum(1 for m in edit_markers if m["kind"] == "doubt")
    alt_total = sum(len(g["items"]) - 1 for g in line_groups)
    summary = (
        f"{len(takes)} take{'s' if len(takes) != 1 else ''} -> "
        f"{len(segments)} edit clip{'s' if len(segments) != 1 else ''} "
        f"({edit_length / float(fps):.1f} s at {float(fps):g} fps); "
        f"{len(edit_markers)} edit marker{'s' if len(edit_markers) != 1 else ''} "
        f"({doubt_count} check{'s' if doubt_count != 1 else ''}); "
        f"outtakes: {len(line_groups)} line group{'s' if len(line_groups) != 1 else ''} "
        f"({alt_total} alt{'s' if alt_total != 1 else ''}), "
        f"{len(other_usable)} other usable, {len(unusable)} unusable; "
        f"{len(notes)} note{'s' if len(notes) != 1 else ''}."
    )
    return files, summary, stale


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai_rough_cut.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("takeplan", help="Path to takeplan JSON file")
    parser.add_argument(
        "--transcript",
        action="append",
        required=True,
        help="WhisperX JSON (file or folder) or Resolve transcript JSON; repeatable",
    )
    parser.add_argument("--media", action="append", help="Folder containing original source media; repeatable")
    parser.add_argument("--fps", help="Timeline framerate (default: first take's video fps from ffprobe, or 25)")
    parser.add_argument("--start", default="01:00:00:00", help="Timeline start TC (default 01:00:00:00; ';' = drop-frame)")
    parser.add_argument("--name", help="Timeline and output filename stem (default: 'Rough Cut <version>')")
    parser.add_argument("--out", help="Output directory (default: takeplan's folder)")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing output files")

    layout_group = parser.add_mutually_exclusive_group()
    layout_group.add_argument(
        "--separate-not-used",
        action="store_true",
        help="Write grouped outtakes to a separate '<name> not-used' timeline instead of right on the main timeline",
    )
    layout_group.add_argument(
        "--no-outtakes",
        action="store_true",
        help="Export only the main edit without any outtakes",
    )

    parser.add_argument(
        "--no-tight-cut",
        action="store_true",
        help="Skip FFmpeg waveform tight-cutting and use exact takeplan timestamps (only ffprobe required)",
    )
    parser.add_argument("--margin-in", type=int, help="Frames kept before speech start (default: ~80 ms, 2 f @ 25 fps)")
    parser.add_argument("--margin-out", type=int, help="Frames kept after mid-sentence speech (default: ~40 ms, 1 f @ 25 fps)")
    parser.add_argument("--margin-end", type=int, help="Frames kept after sentence end . ? ! (default: ~80 ms, 2 f @ 25 fps)")
    parser.add_argument("--min-cut", type=int, help="Minimum internal silence frames to remove (0 disables; default: ~160 ms, 4 f @ 25 fps)")
    parser.add_argument("--silence-db", type=float, default=SILENCE_DBFS, help=f"Mix silence threshold in dBFS (default: {SILENCE_DBFS})")
    parser.add_argument("--ref-lufs", type=float, default=REF_MIX_LUFS, help=f"Reference mix loudness in LUFS (default: {REF_MIX_LUFS})")
    parser.add_argument("--audio-stream", type=int, default=1, help="1-based audio stream for voice measurement & multi-track OTIO (default: 1)")
    parser.add_argument("--section-gap", type=float, default=15.0, help="Seconds of gap before outtake sections (default: 15)")
    parser.add_argument("--group-gap", type=float, default=2.0, help="Seconds of gap between line groups (default: 2)")
    parser.add_argument(
        "--tight-gap",
        type=Fraction,
        default=TIGHT_GAP_SEC,
        help=f"Seconds of air around words for --no-tight-cut boundary check (default: {float(TIGHT_GAP_SEC)})",
    )
    parser.add_argument("--cache-dir", help="Custom folder for FFmpeg waveform cache (default: per-user cache dir)")
    parser.add_argument("--no-cache", action="store_true", help="Disable FFmpeg waveform cache")
    parser.add_argument(
        "--otio-url",
        action="store_true",
        help="Write file:// URIs in .otio target_url (Premiere reads both; DaVinci Resolve 21.2 requires plain paths)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)

    if not 0 <= args.tight_gap <= 2:
        parser.error("--tight-gap must be between 0 and 2 seconds")
    if args.audio_stream < 1:
        parser.error("--audio-stream must be >= 1")
    for flt_name in ("section_gap", "group_gap", "silence_db", "ref_lufs"):
        val = getattr(args, flt_name)
        if not math.isfinite(val):
            parser.error(f"--{flt_name.replace('_', '-')} must be a finite number")
    if args.section_gap < 0 or args.group_gap < 0:
        parser.error("--section-gap and --group-gap must be >= 0")
    for flag_name in ("margin_in", "margin_out", "margin_end", "min_cut"):
        val = getattr(args, flag_name)
        if val is not None and val < 0:
            parser.error(f"--{flag_name.replace('_', '-')} must be >= 0")

    try:
        files, summary, stale = build_project(args)
    except InputError as exc:
        sys.exit(str(exc))
    except OSError as exc:
        sys.exit(f"Read failed ({exc}). Nothing was written.")

    try:
        cleanup_warnings = atomic_write(files, stale)
    except OSError as exc:
        sys.exit(f"Write failed ({exc}). Source files were not touched.")

    for warn in cleanup_warnings:
        print(f"Warning: {warn}", file=sys.stderr)
    print(summary)
    print("Written: " + ", ".join(path.name for path in files))


if __name__ == "__main__":
    main()
