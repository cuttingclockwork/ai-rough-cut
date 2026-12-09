"""OpenTimelineIO (.otio), FCPXML 1.10 (.fcpxml), Markdown report, and atomic file writer.

Pure Python 3.9+ standard library. Formats match measured behavior in DaVinci Resolve 21.2.1
and Premiere Pro 26.5.2 (and FCPXML 1.10 for Final Cut Pro).
"""

from __future__ import annotations

import json
import os
import sys
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import Iterable, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import VERSION
from .timecode import frames_to_tc, md_cell


def _rt(value: float | Fraction, rate: float | Fraction) -> dict[str, Any]:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": float(rate), "value": float(value)}


def _tr(start: float | Fraction, duration: float | Fraction, rate: float | Fraction) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _rt(start, rate),
        "duration": _rt(duration, rate),
    }


def _source_rt(seconds: Fraction, clip_info: dict[str, Any], tl_fps: Fraction) -> tuple[Fraction, Fraction]:
    """Express source time on native clip frames when exact, otherwise on timeline frames."""
    for rate in (clip_info.get("fps"), tl_fps):
        if rate and (seconds * rate).denominator == 1:
            return seconds * rate, rate
    return seconds * tl_fps, tl_fps


def build_otio(
    name: str,
    rows: Sequence[dict[str, Any]],
    markers: Sequence[dict[str, Any]],
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
    start_frame: int,
    use_file_url: bool = False,
    audio_stream: int = 1,
) -> str:
    """Serialize timeline into OpenTimelineIO JSON (Timeline.1, Clip.2, Marker.2).

    - Plain filesystem path in target_url by default (DaVinci Resolve 21.2 ignores file:// URLs;
      Premiere Pro 26.5 reads both). Pass use_file_url=True for strict RFC file:// URIs.
    - Links V1 + A1 clips via Resolve_OTIO Link Group ID.
    - Preserves timeline duration markers and clip-level markers.
    """
    def base_node(schema: str, node_name: str, **extra: Any) -> dict[str, Any]:
        return {
            "OTIO_SCHEMA": schema,
            "metadata": {},
            "name": node_name,
            "source_range": None,
            "effects": [],
            "markers": [],
            "enabled": True,
            **extra,
        }

    tracks: list[dict[str, Any]] = []
    for kind in ("Video", "Audio"):
        children: list[dict[str, Any]] = []
        for link_id, row in enumerate(rows, 1):
            clip_name = row.get("clip")
            a, b = int(row["a"]), int(row["b"])
            c = clips.get(clip_name) if clip_name else None
            has_track = bool(c and (c["fps"] if kind == "Video" else c["audio_streams"]))
            if not has_track:
                children.append(base_node("Gap.1", "", source_range=_tr(0, b - a, fps)))
                continue

            s0, r0 = _source_rt(c["base"] + Fraction(a) / fps, c, fps)
            d0, r1 = _source_rt(Fraction(b - a) / fps, c, fps)
            if r0 != r1:
                s0, r0, d0 = c["base"] * fps + a, fps, Fraction(b - a)
            bs, br = _source_rt(c["base"], c, fps)
            resolved = c["path"].resolve()
            ref = {
                "OTIO_SCHEMA": "ExternalReference.1",
                "metadata": {},
                "name": c["path"].name,
                "available_range": _tr(bs, c["asset_duration"] * br, br),
                "available_image_bounds": None,
                "target_url": resolved.as_uri() if use_file_url else str(resolved),
            }

            resolve_meta: dict[str, Any] = {}
            if c["fps"] and c["audio_streams"]:
                resolve_meta["Link Group ID"] = link_id
            if kind == "Audio" and c["audio_streams"] > 1:
                stream_idx = (audio_stream - 1) if 1 <= audio_stream <= c["audio_streams"] else 0
                ch_list = c.get("audio_channels") or [c.get("channels") or 2]
                n_ch = ch_list[stream_idx] if stream_idx < len(ch_list) else 2
                resolve_meta["Channels"] = [
                    {"Source Channel ID": ch, "Source Track ID": stream_idx}
                    for ch in range(max(1, n_ch))
                ]
            meta = {"Resolve_OTIO": resolve_meta} if resolve_meta else {}

            # Place clip-level marker on Video (or on Audio for audio-only clips)
            clip_markers: list[dict[str, Any]] = []
            cm = row.get("clip_marker")
            if cm and (kind == "Video" or not c["fps"]):
                clip_markers.append(
                    {
                        "OTIO_SCHEMA": "Marker.2",
                        "name": cm["name"],
                        "color": cm["color"],
                        "marked_range": _tr(s0, 1, r0),
                        "comment": cm["note"],
                        "metadata": {"Resolve_OTIO": {"Keywords": [], "Note": cm["note"]}},
                    }
                )

            children.append(
                base_node(
                    "Clip.2",
                    clip_name,
                    source_range=_tr(s0, d0, r0),
                    media_references={"DEFAULT_MEDIA": ref},
                    metadata=meta,
                    markers=clip_markers,
                    active_media_reference_key="DEFAULT_MEDIA",
                )
            )
        tracks.append(base_node("Track.1", "V1" if kind == "Video" else "A1", kind=kind, children=children))

    otio_markers = [
        {
            "OTIO_SCHEMA": "Marker.2",
            "name": m["name"],
            "color": m["color"],
            "marked_range": _tr(int(m["frame"]), max(1, int(m.get("duration") or 1)), fps),
            "comment": m["note"],
            "metadata": {"Resolve_OTIO": {"Keywords": [], "Note": m["note"]}},
        }
        for m in markers
    ]
    first_vid = next((clips[r["clip"]] for r in rows if r.get("clip") and clips[r["clip"]]["fps"]), None)
    width, height = (
        (first_vid["width"], first_vid["height"]) if first_vid and first_vid["width"] else (1920, 1080)
    )
    first_aud = next((clips[r["clip"]] for r in rows if r.get("clip") and clips[r["clip"]]["audio_streams"]), None)
    audio_rate = first_aud["sample_rate"] if first_aud and first_aud.get("sample_rate") else 48000

    # Stack carries the timeline name and PremierePro_OTIO resolution/fps so Premiere 26+ opens at native 4K/fps
    stack = base_node(
        "Stack.1",
        name,
        children=tracks,
        markers=otio_markers,
        metadata={
            "PremierePro_OTIO": {
                "AudioFrameRate": float(audio_rate),
                "PixelAspectRatio": {"denominator": 1.0, "numerator": 1.0},
                "VideoFrameRate": float(fps),
                "VideoResolution": {"height": int(height), "width": int(width)},
            }
        },
    )
    timeline = {
        "OTIO_SCHEMA": "Timeline.1",
        "metadata": {
            "cutting_clockwork": {"tool": "ai-rough-cut", "version": VERSION},
            "PremierePro_OTIO": {"MetadataVersion": "1.0"},
        },
        "name": name,
        "global_start_time": _rt(start_frame, fps),
        "tracks": stack,
    }
    return json.dumps(timeline, indent=1, ensure_ascii=False) + "\n"


def _fcpxml_time(seconds: Fraction) -> str:
    sec = Fraction(seconds)
    return f"{sec.numerator}s" if sec.denominator == 1 else f"{sec.numerator}/{sec.denominator}s"


def build_fcpxml(
    name: str,
    rows: Sequence[dict[str, Any]],
    markers: Sequence[dict[str, Any]],
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
    start_frame: int,
    start_df: bool = False,
) -> str:
    """Serialize timeline into FCPXML 1.10 (Final Cut Pro and DaVinci Resolve).

    Note: DaVinci Resolve ignores FCPXML markers on import; use .otio for Resolve and Premiere Pro.
    """
    root = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(root, "resources")

    first_vid = next((clips[r["clip"]] for r in rows if r.get("clip") and clips[r["clip"]]["fps"]), None)
    width, height = (
        (first_vid["width"], first_vid["height"]) if first_vid and first_vid["width"] else (1920, 1080)
    )
    formats: dict[tuple[Fraction, int, int], str] = {}
    assets: dict[str, str] = {}

    def register_format(rate: Fraction, w: int, h: int) -> str:
        key = (rate, w, h)
        if key not in formats:
            formats[key] = f"r{len(formats) + 1}"
            ET.SubElement(
                resources,
                "format",
                id=formats[key],
                frameDuration=_fcpxml_time(Fraction(1) / rate),
                width=str(w),
                height=str(h),
            )
        return formats[key]

    seq_fmt = register_format(fps, width, height)
    for row in rows:
        clip_name = row.get("clip")
        if not clip_name or clip_name in assets:
            continue
        c = clips[clip_name]
        assets[clip_name] = f"a{len(assets) + 1}"
        attrs = {
            "id": assets[clip_name],
            "name": clip_name,
            "start": _fcpxml_time(c["base"]),
            "duration": _fcpxml_time(c["asset_duration"]),
            "hasVideo": "1" if c["fps"] else "0",
            "hasAudio": "1" if c["audio_streams"] else "0",
        }
        if c["fps"]:
            attrs["format"] = register_format(c["fps"], c["width"] or width, c["height"] or height)
            attrs["videoSources"] = "1"
        if c["audio_streams"]:
            attrs["audioSources"] = "1"
            attrs["audioChannels"] = str(c["channels"] or 2)
            attrs["audioRate"] = str(c["sample_rate"])
        asset_el = ET.SubElement(resources, "asset", attrs)
        ET.SubElement(asset_el, "media-rep", kind="original-media", src=c["path"].resolve().as_uri())

    total_frames = (rows[-1]["pos"] + rows[-1]["b"] - rows[-1]["a"]) if rows else 0
    library = ET.SubElement(root, "library")
    event = ET.SubElement(library, "event", name=name)
    project = ET.SubElement(event, "project", name=name)
    sequence = ET.SubElement(
        project,
        "sequence",
        format=seq_fmt,
        duration=_fcpxml_time(Fraction(total_frames) / fps),
        tcStart=_fcpxml_time(Fraction(start_frame) / fps),
        tcFormat="DF" if start_df else "NDF",
        audioLayout="stereo",
        audioRate="48k",
    )
    spine = ET.SubElement(sequence, "spine")

    by_frame: dict[int, list[dict[str, Any]]] = {}
    for m in markers:
        by_frame.setdefault(int(m["frame"]), []).append(m)

    for row in rows:
        pos = int(row["pos"])
        a, b = int(row["a"]), int(row["b"])
        clip_name = row.get("clip")
        offset = _fcpxml_time(Fraction(start_frame + pos) / fps)
        duration = _fcpxml_time(Fraction(b - a) / fps)
        if clip_name is None:
            el = ET.SubElement(spine, "gap", name="Gap", offset=offset, start="0s", duration=duration)
            local_start = Fraction(0)
        else:
            c = clips[clip_name]
            local_start = c["base"] + Fraction(a) / fps
            attrs = {
                "ref": assets[clip_name],
                "offset": offset,
                "name": clip_name,
                "start": _fcpxml_time(local_start),
                "duration": duration,
                "tcFormat": "DF" if c["df"] else "NDF",
            }
            if c["audio_streams"]:
                attrs["audioRole"] = "dialogue"
            el = ET.SubElement(spine, "asset-clip", attrs)
            cm = row.get("clip_marker")
            if cm:
                cm_attrs = {
                    "start": _fcpxml_time(local_start),
                    "duration": _fcpxml_time(Fraction(1) / fps),
                    "value": cm["name"],
                    "note": cm["note"],
                }
                if cm["color"] in ("RED", "PURPLE"):
                    cm_attrs["completed"] = "0"
                ET.SubElement(el, "marker", cm_attrs)

        for f in sorted(f for f in by_frame if pos <= f < pos + (b - a)):
            for m in by_frame[f]:
                m_attrs = {
                    "start": _fcpxml_time(local_start + Fraction(f - pos) / fps),
                    "duration": _fcpxml_time(Fraction(max(1, int(m.get("duration") or 1))) / fps),
                    "value": m["name"],
                    "note": m["note"],
                }
                if m.get("kind") == "doubt":
                    m_attrs["completed"] = "0"
                ET.SubElement(el, "marker", m_attrs)

    ET.indent(root, " ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(root, encoding="unicode") + "\n"


def atomic_write(files: dict[Path, str], remove_stale: Iterable[Path] = ()) -> list[str]:
    """Stage every file to a sibling .tmp, back up existing targets, swap via os.replace, and roll back on error.

    Each individual file replacement is atomic; if a later replacement fails (e.g. a locked file),
    previously backed-up targets are restored and newly created targets and .tmp files are removed.
    Returns non-fatal cleanup warnings (e.g. locked stale files or leftover .bak after commit).
    """
    staged: list[tuple[Path, Path]] = []
    backups: list[tuple[Path, Path]] = []
    committed_new: list[Path] = []
    try:
        for idx, (target, content) in enumerate(files.items()):
            tmp = target.with_name(f".ai-rough-cut-{os.getpid()}-{idx}.tmp")
            with open(tmp, "x", encoding="utf-8", newline="\n") as fh:
                staged.append((tmp, target))
                fh.write(content)
        for idx, (_tmp, target) in enumerate(staged):
            if target.exists():
                bak = target.with_name(f".ai-rough-cut-{os.getpid()}-{idx}.bak")
                os.replace(target, bak)
                backups.append((target, bak))
        backed_targets = {target for target, _ in backups}
        for tmp, target in staged:
            os.replace(tmp, target)
            if target not in backed_targets:
                committed_new.append(target)
    except BaseException as exc:
        restore_failed: list[str] = []
        for target in committed_new:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        for target, bak in reversed(backups):
            try:
                if bak.exists():
                    os.replace(bak, target)
            except OSError as rest_exc:
                restore_failed.append(f"{bak} -> {target} ({rest_exc})")
        for tmp, _ in staged:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        if restore_failed:
            msg = f"rollback incomplete — original backups remain at: {', '.join(restore_failed)}"
            if isinstance(exc, Exception):
                raise OSError(f"{exc}; {msg}") from exc
            print(f"WARNING: {msg}", file=sys.stderr)
        raise

    warnings: list[str] = []
    for _, bak in backups:
        try:
            bak.unlink(missing_ok=True)
        except OSError as exc:
            warnings.append(f"Could not remove temporary backup {bak} ({exc})")
    for stale in remove_stale:
        try:
            stale.unlink(missing_ok=True)
        except OSError as exc:
            warnings.append(f"Could not remove stale {stale} ({exc})")
    return warnings


def build_report(ctx: dict[str, Any]) -> str:
    """Build a clear English Markdown report summarizing the edit, cuts, markers, and outtakes."""
    fps: Fraction = ctx["fps"]
    start_f: int = ctx["start"]
    start_df: bool = ctx["start_df"]
    edit_len: int = ctx["edit_length"]
    nom = round(fps)
    mins, secs = divmod(edit_len // nom, 60)

    mode = "waveform tight-cut" if ctx["tight_cut"] else "raw takeplan boundaries (--no-tight-cut)"
    layout_desc = (
        "separate not-used file (--separate-not-used)"
        if ctx["separate_not_used"]
        else "no outtakes (--no-outtakes)"
        if ctx["no_outtakes"]
        else "single timeline (chosen left, grouped outtakes right)"
    )

    lines = [
        f"# {ctx['name']} — Rough Cut Report",
        "",
        (
            f"*Built with `ai-rough-cut` v{VERSION} from `{ctx['plan_path'].name}` "
            f"({len(ctx['takes'])} takes → {len(ctx['segments'])} edit clips, "
            f"{mins}:{secs:02d} / {edit_len} frames at {float(fps):g} fps, start "
            f"{frames_to_tc(start_f, fps, start_df)}). Mode: {mode}; layout: {layout_desc}.*"
        ),
        "",
        "## Output files",
        "",
    ]
    for path in ctx["written_paths"]:
        lines.append(f"- `{path.name}`")
    if ctx["otio_url"]:
        lines.append("- *Note:* `--otio-url` enabled (`file://` URIs); Premiere Pro reads them, DaVinci Resolve 21.2 requires plain paths.")

    if ctx["notes"]:
        lines += ["", "## Notes & warnings", ""]
        lines += [f"- {n}" for n in ctx["notes"]]

    missing = ctx.get("missing") or []
    if missing:
        lines += ["", "## Missing lines (from takeplan)", ""]
        lines += [f"- {m}" for m in missing]

    lines += [
        "",
        "## Main edit (left)",
        "",
        "| # | Line | Block | Timeline | Clip | Source range | Text |",
        "|---:|---|---|---|---|---|---|",
    ]
    source_tc = ctx["source_tc"]
    for t in ctx["takes"]:
        tl_tc = frames_to_tc(start_f + t["pos"], fps, start_df)
        cut_a = t.get("cut_a", t["plan_a"])
        cut_b = t.get("cut_b", t["plan_b"])
        src_span = f"{source_tc(t['clip'], cut_a)}–{source_tc(t['clip'], cut_b)}"
        lines.append(
            f"| {t['n']} | {md_cell(t['line'])} | {md_cell(t['block'])} | {tl_tc} | "
            f"{md_cell(t['clip'])} | {src_span} | {md_cell(t['text'])} |"
        )

    if ctx["cut_report"]:
        lines += [
            "",
            "## Waveform tight-cut adjustments",
            "",
            "| Timeline | Clip | In delta | Out delta | Inner pause cuts | Details |",
            "|---|---|---:|---:|---:|---|",
        ]
        for row in ctx["cut_report"]:
            tl_tc = frames_to_tc(start_f + row["pos"], fps, start_df)
            d_in = row["old_a"] - row["new_a"]
            d_out = row["new_b"] - row["old_b"]
            lines.append(
                f"| {tl_tc} | {md_cell(row['clip'])} | {d_in:+d} f | {d_out:+d} f | "
                f"{row['inner_cuts']} | {md_cell('; '.join(row['notes']))} |"
            )

    doubt_markers = [m for m in ctx["edit_markers"] if m["kind"] == "doubt"]
    lines += [
        "",
        f"## Check / doubt markers ({len(doubt_markers)})",
        "",
        "| Timeline | Name | Note |",
        "|---|---|---|",
    ]
    for m in doubt_markers:
        tl_tc = frames_to_tc(start_f + m["frame"], fps, start_df)
        lines.append(f"| {tl_tc} | {md_cell(m['name'])} | {md_cell(m['note'])} |")

    if not ctx["no_outtakes"]:
        groups = ctx["line_groups"]
        other = ctx["other_usable"]
        unusable = ctx["unusable"]
        alt_total = sum(len(g["items"]) - 1 for g in groups)
        lines += [
            "",
            (
                f"## Outtakes ({len(groups)} line groups with {alt_total} alternatives · "
                f"{len(other)} other usable · {len(unusable)} unusable)"
            ),
            "",
        ]
        if groups:
            lines += [
                "### Grouped by line (chosen uncut first, then alternatives)",
                "",
                "| Timeline | Line | Role | Clip | Spoken |",
                "|---|---|---|---|---|",
            ]
            for g in groups:
                for item in g["items"]:
                    tl_tc = frames_to_tc(start_f + item.get("timeline_pos", 0), fps, start_df)
                    lines.append(
                        f"| {tl_tc} | {md_cell(g['line'])} | {md_cell(item['kind'])} | "
                        f"{md_cell(item['clip'])} | {md_cell(item['spoken'])} |"
                    )
        if other:
            lines += [
                "",
                "### Other usable takes",
                "",
                "| Timeline | Clip | Spoken |",
                "|---|---|---|",
            ]
            for item in other:
                tl_tc = frames_to_tc(start_f + item.get("timeline_pos", 0), fps, start_df)
                lines.append(f"| {tl_tc} | {md_cell(item['clip'])} | {md_cell(item['spoken'])} |")
        if unusable:
            lines += [
                "",
                "### Unusable takes",
                "",
                "| Timeline | Clip | Reason | Spoken |",
                "|---|---|---|---|",
            ]
            for item in unusable:
                tl_tc = frames_to_tc(start_f + item.get("timeline_pos", 0), fps, start_df)
                lines.append(
                    f"| {tl_tc} | {md_cell(item['clip'])} | {md_cell(item['reason'])} | {md_cell(item['spoken'])} |"
                )

    return "\n".join(lines) + "\n"
