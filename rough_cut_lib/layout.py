"""Takeplan parsing, main-edit assembly, doubt markers, and grouped outtakes layout.

Supports both English takeplan keys (version, takes: line/block/clip/start/end/text/reason,
doubts: line/alternative/reason, missing) and Dutch aliases (versie, zin/blok/van/tot/tekst/waarom,
twijfel/alternatief, ontbreekt) so existing workflows drop straight in.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from fractions import Fraction
from itertools import chain
from typing import Any

from .takes import (
    MAX_WORD_SEC,
    MIN_COVERAGE,
    MIN_SIMILAR,
    bound_utterance,
    classify_fluency,
    clip_stem,
    coverage,
    similarity,
    split_utterances,
    spoken_in_range,
    word_tokens,
)
from .tight_cut import CutParams, expand_take, tighten_pieces
from .timecode import frames_to_tc, parse_time

TIGHT_GAP_SEC = Fraction(1, 20)  # 50 ms default word-boundary check when --no-tight-cut is used


def _pick(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def parse_range(
    entry: Any,
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
    tc_fps: Fraction | None,
    where: str,
) -> tuple[str, int, int] | str:
    """Convert a {clip, start/van, end/tot} dict into (clip_stem, a_frame, b_frame) or error string."""
    if not isinstance(entry, dict):
        return f"{where}: expected an object with 'clip', 'start', and 'end'"
    raw_clip = _pick(entry, "clip")
    raw_start = _pick(entry, "start", "van")
    raw_end = _pick(entry, "end", "tot")
    if not all(isinstance(v, (str, int, float)) and not isinstance(v, bool) and v != "" for v in (raw_clip, raw_start, raw_end)):
        return f"{where}: 'clip', 'start', and 'end' are required"
    clip = clip_stem(raw_clip)
    if clip not in clips:
        return f"{where}: media file not found for {raw_clip!r} (check transcript paths or --media)"
    c = clips[clip]
    eff_tc_fps = tc_fps or c["fps"] or fps
    try:
        start_sec, is_tc1 = parse_time(raw_start, eff_tc_fps)
        end_sec, is_tc2 = parse_time(raw_end, eff_tc_fps)
    except ValueError:
        return (
            f"{where}: unreadable time range ({raw_start} – {raw_end}; "
            f"use HH:MM:SS:FF at {float(eff_tc_fps):g} fps or seconds)"
        )
    if is_tc1 or is_tc2:
        c["tc_used"] = True
        for raw_t, is_tc in ((raw_start, is_tc1), (raw_end, is_tc2)):
            if is_tc:
                ff = int(re.split(r"[:;]", str(raw_t).strip())[-1])
                c["tc_max_ff"] = max(c.get("tc_max_ff", -1), ff)
    rel_start = start_sec - (c["base"] if is_tc1 else Fraction(0))
    rel_end = end_sec - (c["base"] if is_tc2 else Fraction(0))
    a = math.floor(rel_start * fps)
    b = math.ceil(rel_end * fps)
    if a < 0 or b > c["end_frame"] + 1 or not a < min(b, c["end_frame"]):
        return (
            f"{where}: {raw_start}–{raw_end} is outside {clip} or shorter than one frame "
            f"(start TC {c['tc'] or '00:00:00:00'}, duration {float(c['duration']):.2f} s)"
        )
    return clip, a, min(b, c["end_frame"])


def parse_takeplan(
    plan: dict[str, Any],
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
    tc_fps: Fraction | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Validate and parse takeplan['takes'] -> (takes, errors, notes)."""
    takes: list[dict[str, Any]] = []
    errors: list[str] = []
    notes: list[str] = []
    raw_takes = plan.get("takes")
    if not isinstance(raw_takes, list) or not raw_takes:
        return [], ["takeplan has no 'takes' list (or it is empty)"], []

    for idx, raw in enumerate(raw_takes, 1):
        line_id = _pick(raw, "line", "zin", default=idx) if isinstance(raw, dict) else "?"
        where = f"take {idx} (line {line_id})"
        parsed = parse_range(raw, clips, fps, tc_fps, where)
        if isinstance(parsed, str):
            errors.append(parsed)
            continue
        clip, a, b = parsed
        takes.append(
            {
                "n": idx,
                "line": str(line_id),
                "block": str(_pick(raw, "block", "blok", default="") or ""),
                "clip": clip,
                "plan_a": a,
                "plan_b": b,
                "a": a,
                "b": b,
                "text": str(_pick(raw, "text", "tekst", default="") or ""),
                "reason": str(_pick(raw, "reason", "waarom", default="") or ""),
                "expand_note": "",
            }
        )

    # Check duplicate and overlapping takes (matches P5 #15)
    for i, x in enumerate(takes):
        for j, y in enumerate(takes[i + 1 :], i + 1):
            if x["clip"] != y["clip"] or not (x["plan_a"] < y["plan_b"] and y["plan_a"] < x["plan_b"]):
                continue
            if (x["plan_a"], x["plan_b"]) == (y["plan_a"], y["plan_b"]):
                suffix = (
                    ": they will be merged into one clip"
                    if j == i + 1
                    else ": the same words may appear twice in the edit"
                )
                notes.append(f"Take {x['n']} and take {y['n']} are identical (listed twice?){suffix}")
            elif j == i + 1 and x["plan_a"] <= y["plan_a"] and y["plan_b"] <= x["plan_b"]:
                notes.append(
                    f"Take {y['n']} falls completely inside take {x['n']} ({x['clip']}): "
                    "it adds nothing to the edit (did you mean another take?)"
                )
            elif not (j == i + 1 and y["plan_a"] >= x["plan_a"]):
                notes.append(
                    f"Take {x['n']} and take {y['n']} overlap in {x['clip']} without being adjacent: "
                    "the same words may appear twice in the edit"
                )

    return takes, errors, notes


def merge_adjacent_takes(takes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive takes that touch or overlap in the same source clip into one continuous piece."""
    merged: list[dict[str, Any]] = []
    pos = 0
    for take in takes:
        if (
            merged
            and merged[-1]["clip"] == take["clip"]
            and merged[-1]["a"] <= take["a"] <= merged[-1]["b"]
        ):
            piece = merged[-1]
            pos += max(0, take["b"] - piece["b"])
            piece["b"] = max(piece["b"], take["b"])
            piece["plan_a"] = min(piece["plan_a"], take["plan_a"])
            piece["plan_b"] = max(piece["plan_b"], take["plan_b"])
        else:
            piece = {
                "clip": take["clip"],
                "a": take["a"],
                "b": take["b"],
                "plan_a": take["plan_a"],
                "plan_b": take["plan_b"],
                "pos": pos,
                "takes": [],
                "in_doubts": [],
                "out_doubts": [],
                "info": [],
            }
            merged.append(piece)
            pos += take["b"] - take["a"]
        piece["takes"].append(take)
    return merged


def _take_core_frames(
    take: dict[str, Any],
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
) -> tuple[int, int]:
    """Return spoken core [ka, kb) in timeline frames for a take."""
    clip_words = clips[take["clip"]]["words"]
    a_sec = Fraction(take["plan_a"]) / fps
    b_sec = Fraction(take["plan_b"]) / fps
    inside = [w for w in clip_words if a_sec <= (w[0] + w[1]) / 2 < b_sec]
    if inside:
        ka_s, kb_s = bound_utterance(inside)
        ka = math.floor(ka_s * fps)
        kb = max(ka + 1, math.ceil(kb_s * fps))
        return ka, kb
    return take["plan_a"], max(take["plan_a"] + 1, take["plan_b"])


def map_takes_to_segments(
    takes: Sequence[dict[str, Any]],
    segments: Sequence[dict[str, Any]],
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
) -> list[str]:
    """Attach final timeline position (`pos`) and cut range to each take after cutting."""
    notes: list[str] = []
    cores = [_take_core_frames(t, clips, fps) for t in takes]
    assigned: list[set[int]] = []
    cursor = 0
    for take, (ka, kb) in zip(takes, cores):
        owned = [
            idx
            for idx, seg in enumerate(segments)
            if any(t is take for t in seg.get("takes", ())) and seg["a"] < kb and seg["b"] > ka
        ]
        if not owned:
            owned = [
                idx
                for idx, seg in enumerate(segments)
                if seg["clip"] == take["clip"] and seg["a"] < kb and seg["b"] > ka
            ]
        forward = [idx for idx in owned if idx >= cursor] or owned
        if forward:
            run = [forward[0]]
            for nxt in forward[1:]:
                if nxt == run[-1] + 1:
                    run.append(nxt)
                else:
                    break
            first_idx = run[0]
            cursor = first_idx
            first = segments[first_idx]
            if not any(first_idx in prev for prev in assigned):
                take["pos"] = first["pos"]
            else:
                take["pos"] = first["pos"] + max(0, min(ka, first["b"] - 1) - first["a"])
            take["cut_a"] = max(first["a"], take["a"])
            take["cut_b"] = min(segments[run[-1]]["b"], take["b"])
            assigned.append(set(run))
        else:
            fallback_pos = segments[min(cursor, len(segments) - 1)]["pos"] if segments else 0
            take["pos"] = fallback_pos
            take["cut_a"] = take["plan_a"]
            take["cut_b"] = take["plan_b"]
            assigned.append(set())
            notes.append(f"Take {take['n']} (line {take['line']}) could not be mapped to a cut segment")
    return notes


def build_main_edit(
    takes: list[dict[str, Any]],
    clips: dict[str, dict[str, Any]],
    masks: dict[str, list[bool]],
    fps: Fraction,
    tight_cut: bool,
    params: CutParams,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Build main-edit segments on the left side of the timeline (tight waveform cut or raw plan)."""
    notes: list[str] = []
    if tight_cut:
        for take in takes:
            c = clips[take["clip"]]
            mask = masks.get(take["clip"])
            if mask:
                ns, ne, _, exp_note = expand_take(
                    mask,
                    take["plan_a"],
                    take["plan_b"],
                    c["words"],
                    fps,
                    c["end_frame"],
                    params.lead_frames,
                    jitter=params.max_fix,
                )
                take["a"], take["b"] = ns, ne
                if exp_note:
                    take["expand_note"] = exp_note
                    notes.append(f"Take {take['n']} (line {take['line']}): {exp_note}")
        merged = merge_adjacent_takes(takes)
        segments, cut_report = tighten_pieces(merged, clips, masks, fps, params)
    else:
        segments = merge_adjacent_takes(takes)
        cut_report = []

    notes += map_takes_to_segments(takes, segments, clips, fps)
    return segments, cut_report, notes


def _word_boundary_warnings(
    words: Sequence[tuple[Fraction, Fraction, str]],
    cut_sec: Fraction,
    side: str,
    tight_gap: Fraction,
) -> list[str]:
    """Check whether a raw cut falls inside a word or within tight_gap seconds of a word."""
    for start_s, end_s, word in words:
        if start_s < cut_sec < end_s:
            extra = (
                f" (word spans {float(end_s - start_s):.1f} s in transcript: boundary uncertain)"
                if end_s - start_s > MAX_WORD_SEC
                else ""
            )
            return [f"{side} falls inside {word!r}{extra}"]
    prev_w = max((w for w in words if w[1] <= cut_sec), key=lambda w: w[1], default=None)
    next_w = min((w for w in words if w[0] >= cut_sec), key=lambda w: w[0], default=None)
    warnings: list[str] = []
    if next_w and next_w[0] - cut_sec < tight_gap:
        warnings.append(f"{side} is {float(next_w[0] - cut_sec) * 1000:.0f} ms before {next_w[2]!r}")
    if prev_w and cut_sec - prev_w[1] < tight_gap:
        warnings.append(f"{side} is {float(cut_sec - prev_w[1]) * 1000:.0f} ms after {prev_w[2]!r}")
    return warnings


def interval_overlap(a: int, b: int, intervals: Sequence[tuple[int, int]]) -> int:
    """Exact union overlap of [a, b) with intervals (overlapping intervals never double-counted)."""
    total = 0
    cursor = a
    clipped = sorted((max(a, s), min(b, e)) for s, e in intervals if s < b and e > a)
    for s, e in clipped:
        if e > cursor:
            total += e - max(s, cursor)
            cursor = e
    return total


def _take_reference_text(take: dict[str, Any], clips: dict[str, dict[str, Any]], fps: Fraction) -> str:
    if take["text"].strip():
        return take["text"].strip()
    c = clips[take["clip"]]
    if c["has_transcript"]:
        return spoken_in_range(c["words"], Fraction(take["plan_a"]) / fps, Fraction(take["plan_b"]) / fps)
    return ""


def _all_free_spans(
    a: int,
    b: int,
    busy: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Subtract busy intervals from [a, b) and return all remaining non-empty sub-intervals in order."""
    if b <= a:
        return []
    free: list[tuple[int, int]] = []
    cursor = a
    for s, e in sorted((max(a, x), min(b, y)) for x, y in busy if x < b and y > a):
        if s > cursor:
            free.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < b:
        free.append((cursor, b))
    return free


def build_outtakes(
    takes: Sequence[dict[str, Any]],
    segments: Sequence[dict[str, Any]],
    plan: dict[str, Any],
    clips: dict[str, dict[str, Any]],
    clip_order: Sequence[str],
    fps: Fraction,
    tc_fps: Fraction | None,
    source_tc: Callable[[str, int], str],
    handle_frames: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Classify unused spoken material into three outtake sections:

      1. line_groups: per-line groups [chosen_uncut, doubt_alts..., fluent_alts...] in edit order
      2. other_usable: fluent takes not matched to any edit line (>= 4 words)
      3. unusable: stumbles, fillers, repetitions, incomplete fragments

    Non-chosen outtake clips never overlap the main edit or each other, and every spoken word
    outside the edit is preserved in its own free span.
    """
    notes: list[str] = []
    used: dict[str, list[tuple[int, int]]] = {}
    for seg in segments:
        used.setdefault(seg["clip"], []).append((seg["a"], seg["b"]))

    chosen_by_line: dict[str, dict[str, Any]] = {}
    take_refs: list[tuple[str, dict[str, Any], str]] = []
    for take in takes:
        ref_text = _take_reference_text(take, clips, fps)
        line_key = take["line"]
        if line_key not in chosen_by_line:
            chosen_by_line[line_key] = take
        take_refs.append((line_key, take, ref_text))

    claimed: dict[str, list[tuple[int, int]]] = {}

    def pad_item(clip_name: str, a: int, b: int) -> tuple[int, int]:
        end_limit = clips[clip_name]["end_frame"]
        return max(0, a - handle_frames), min(end_limit, b + handle_frames)

    line_alts: dict[str, list[dict[str, Any]]] = {}

    # 1. Doubt alternatives from the takeplan first (always prioritized right after chosen uncut!)
    raw_doubts = _pick(plan, "doubts", "twijfel", default=[]) or []
    for entry in raw_doubts:
        if not isinstance(entry, dict):
            continue
        line_id = str(_pick(entry, "line", "zin", default="?"))
        where = f"doubt on line {line_id}"
        alt_obj = _pick(entry, "alternative", "alternatief")
        parsed = (
            parse_range(alt_obj, clips, fps, tc_fps, where)
            if isinstance(alt_obj, dict)
            else f"{where}: missing 'alternative'"
        )
        if isinstance(parsed, str):
            notes.append(f"{parsed}; skipped from outtakes")
            continue
        clip_name, a, b = parsed
        busy = used.get(clip_name, []) + claimed.get(clip_name, [])
        ov = interval_overlap(a, b, busy)
        if ov >= b - a:
            notes.append(
                f"{where}: alternative falls completely inside the edit or an earlier alternative; skipped"
            )
            continue
        if ov > 0:
            notes.append(f"{where}: alternative partially overlaps the edit or an earlier alternative")
        raw_pa, raw_pb = pad_item(clip_name, a, b)
        spans = _all_free_spans(raw_pa, raw_pb, busy)
        if not spans:
            continue
        pa, pb = max(spans, key=lambda span: span[1] - span[0])
        spoken = spoken_in_range(clips[clip_name]["words"], Fraction(pa) / fps, Fraction(pb) / fps)
        reason = str(_pick(entry, "reason", "waarom", default="") or "").strip()
        note_parts = [p for p in (reason, f'Spoken: "{spoken}"' if spoken else "") if p]
        alt_item = {
            "clip": clip_name,
            "a": pa,
            "b": pb,
            "kind": "doubt_alt",
            "line": line_id,
            "clip_marker_name": f"Alt · line {line_id} (AI doubt)",
            "clip_marker_color": "PURPLE",
            "note": f"{' '.join(note_parts)} ({clip_name} {source_tc(clip_name, pa)}–{source_tc(clip_name, pb)})".strip(),
            "spoken": spoken,
            "reason": reason,
        }
        claimed.setdefault(clip_name, []).append((pa, pb))
        if line_id in chosen_by_line:
            line_alts.setdefault(line_id, []).append(alt_item)
        else:
            notes.append(f"{where}: line {line_id!r} not found in takes; placed in Other usable takes")
            line_alts.setdefault("__orphan__", []).append(alt_item)

    # 2. Scan all clip transcripts for remaining utterances (preserving every free spoken span)
    other_usable: list[dict[str, Any]] = list(line_alts.pop("__orphan__", []))
    unusable: list[dict[str, Any]] = []

    for clip_name in clip_order:
        c = clips[clip_name]
        words = [w for w in c["words"] if word_tokens([w])]
        if not words:
            continue
        raw_utts: list[tuple[int, int, list[tuple[Fraction, Fraction, str]]]] = []
        for utt in split_utterances(words):
            u_start_s, u_end_s = bound_utterance(utt)
            ua = max(0, math.floor(u_start_s * fps))
            ub = min(c["end_frame"], math.ceil(u_end_s * fps))
            if ub > ua:
                raw_utts.append((ua, ub, utt))

        for u_idx, (a, b, utt) in enumerate(raw_utts):
            lo_mid = (raw_utts[u_idx - 1][1] + a) // 2 if u_idx > 0 else 0
            hi_mid = (b + raw_utts[u_idx + 1][0]) // 2 if u_idx + 1 < len(raw_utts) else c["end_frame"]
            raw_pa = max(lo_mid, min(a, a - handle_frames))
            raw_pb = min(hi_mid, max(b, b + handle_frames))
            busy = used.get(clip_name, []) + claimed.get(clip_name, [])
            for fa, fb in _all_free_spans(raw_pa, raw_pb, busy):
                fa_s, fb_s = Fraction(fa) / fps, Fraction(fb) / fps
                sub_words = [w for w in utt if fa_s <= (w[0] + w[1]) / 2 < fb_s]
                if not sub_words:
                    continue
                sub_s, sub_e = bound_utterance(sub_words)
                pa = max(fa, math.floor(sub_s * fps) - handle_frames)
                pb = min(fb, math.ceil(sub_e * fps) + handle_frames)
                if pb <= pa:
                    continue
                ok, fluency_note = classify_fluency(sub_words)
                text = " ".join(w[2] for w in sub_words)
                tc_span = f"{clip_name} {source_tc(clip_name, pa)}–{source_tc(clip_name, pb)}"
                claimed.setdefault(clip_name, []).append((pa, pb))
                if ok:
                    best_line: str | None = None
                    best_score = 0.0
                    for line_key, _take, ref_text in take_refs:
                        if not ref_text:
                            continue
                        score = similarity(ref_text, text)
                        if score >= MIN_SIMILAR and score > best_score:
                            best_score = score
                            best_line = line_key
                    if best_line is not None:
                        extra_pause = f" [{fluency_note}]" if fluency_note else ""
                        line_alts.setdefault(best_line, []).append(
                            {
                                "clip": clip_name,
                                "a": pa,
                                "b": pb,
                                "kind": "alt",
                                "line": best_line,
                                "clip_marker_name": f"Alt · line {best_line}",
                                "clip_marker_color": "CYAN",
                                "note": f'"{text}"{extra_pause} ({tc_span})',
                                "spoken": text,
                                "reason": fluency_note,
                            }
                        )
                    elif len(word_tokens(sub_words)) >= 4:
                        extra_pause = f" [{fluency_note}]" if fluency_note else ""
                        other_usable.append(
                            {
                                "clip": clip_name,
                                "a": pa,
                                "b": pb,
                                "kind": "other",
                                "line": "",
                                "clip_marker_name": "Usable take",
                                "clip_marker_color": "CYAN",
                                "note": f'"{text}"{extra_pause} ({tc_span})',
                                "spoken": text,
                                "reason": fluency_note or "free / unmatched",
                            }
                        )
                    else:
                        unusable.append(
                            {
                                "clip": clip_name,
                                "a": pa,
                                "b": pb,
                                "kind": "unusable",
                                "line": "",
                                "clip_marker_name": "Unusable",
                                "clip_marker_color": "RED",
                                "note": f'too short — "{text}" ({tc_span})',
                                "spoken": text,
                                "reason": "too short",
                            }
                        )
                else:
                    unusable.append(
                        {
                            "clip": clip_name,
                            "a": pa,
                            "b": pb,
                            "kind": "unusable",
                            "line": "",
                            "clip_marker_name": "Unusable",
                            "clip_marker_color": "RED",
                            "note": f'{fluency_note} — "{text}" ({tc_span})',
                            "spoken": text,
                            "reason": fluency_note,
                        }
                    )

    # 3. Assemble per-line groups in main-edit timeline order:
    #    [chosen uncut take] + [doubt alts] + [other fluent alts sorted by (clip, a)]
    line_groups: list[dict[str, Any]] = []
    seen_chosen: dict[tuple[str, int, int, int], dict[str, Any]] = {}
    ordered_lines = sorted(
        (lk for lk in line_alts if lk in chosen_by_line),
        key=lambda lk: chosen_by_line[lk]["pos"],
    )
    for line_key in ordered_lines:
        take = chosen_by_line[line_key]
        pa, pb = pad_item(take["clip"], take["plan_a"], take["plan_b"])
        if pb <= pa:
            continue
        dedup_key = (take["clip"], pa, pb, take["pos"])
        alts = sorted(
            line_alts[line_key],
            key=lambda item: (item["kind"] != "doubt_alt", item["clip"], item["a"]),
        )
        if dedup_key in seen_chosen:
            seen_chosen[dedup_key]["items"].extend(alts)
            continue
        spoken = _take_reference_text(take, clips, fps)
        tc_span = f"{take['clip']} {source_tc(take['clip'], pa)}–{source_tc(take['clip'], pb)}"
        chosen_item = {
            "clip": take["clip"],
            "a": pa,
            "b": pb,
            "kind": "chosen",
            "line": line_key,
            "clip_marker_name": f"Chosen · line {line_key} (uncut)",
            "clip_marker_color": "BLUE",
            "note": f'Selected take (uncut reference): "{spoken}" ({tc_span})',
            "spoken": spoken,
            "reason": "chosen take",
        }
        group = {
            "line": line_key,
            "block": take["block"],
            "text": spoken,
            "edit_pos": take["pos"],
            "items": [chosen_item, *alts],
        }
        seen_chosen[dedup_key] = group
        line_groups.append(group)

    other_usable.sort(key=lambda item: (item["kind"] != "doubt_alt", item["clip"], item["a"]))
    unusable.sort(key=lambda item: (item["clip"], item["a"]))
    return line_groups, other_usable, unusable, notes


def arrange_outtakes_timeline(
    line_groups: Sequence[dict[str, Any]],
    other_usable: Sequence[dict[str, Any]],
    unusable: Sequence[dict[str, Any]],
    start_pos: int,
    section_gap: int,
    group_gap: int,
    fps: Fraction,
    timeline_start: int,
    start_df: bool,
    include_lead_gap: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int], int]:
    """Place grouped outtakes sequentially starting at `start_pos`.

    Returns:
      rows:       list of timeline items (clip=None for gaps, or dict with clip/a/b/marker metadata)
      markers:    list of {"frame", "duration", "color", "name", "note", "kind"}
      group_pos:  {line_id: timeline_frame_offset} for cross-linking doubt markers
      end_pos:    final frame offset after all outtakes
    """
    if not (line_groups or other_usable or unusable):
        return [], [], {}, start_pos

    rows: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = []
    group_pos: dict[str, int] = {}
    pos = start_pos

    def add_gap(frames: int) -> None:
        nonlocal pos
        if frames > 0:
            rows.append({"pos": pos, "clip": None, "a": 0, "b": frames})
            pos += frames

    if include_lead_gap:
        if section_gap > 0:
            add_gap(section_gap)
        markers.append(
            {
                "frame": pos,
                "duration": 1,
                "color": "YELLOW",
                "name": "Not used",
                "note": (
                    "Grouped outtakes by line (chosen uncut + alternatives), "
                    "followed by other usable takes and unusable attempts."
                ),
                "kind": "section",
            }
        )
    if line_groups:
        if include_lead_gap:
            add_gap(group_gap)
        for idx, group in enumerate(line_groups):
            if idx > 0:
                add_gap(group_gap)
            g_start = pos
            group_pos[group["line"]] = g_start
            for item in group["items"]:
                item["timeline_pos"] = pos
                rows.append(
                    {
                        "pos": pos,
                        "clip": item["clip"],
                        "a": item["a"],
                        "b": item["b"],
                        "clip_marker": {
                            "name": item["clip_marker_name"],
                            "color": item["clip_marker_color"],
                            "note": item["note"],
                        },
                    }
                )
                pos += item["b"] - item["a"]
            edit_tc = frames_to_tc(timeline_start + group["edit_pos"], fps, start_df)
            alt_count = len(group["items"]) - 1
            snippet = group["text"][:100] + ("…" if len(group["text"]) > 100 else "")
            markers.append(
                {
                    "frame": g_start,
                    "duration": max(1, pos - g_start),
                    "color": "GREEN",
                    "name": f"Line {group['line']} ({alt_count} alt{'s' if alt_count != 1 else ''})",
                    "note": f"{snippet} · in edit at {edit_tc}".strip(" ·"),
                    "kind": "group",
                }
            )

    if other_usable:
        if line_groups:
            add_gap(section_gap)
        elif include_lead_gap:
            add_gap(group_gap)
        sec_start = pos
        for item in other_usable:
            item["timeline_pos"] = pos
            rows.append(
                {
                    "pos": pos,
                    "clip": item["clip"],
                    "a": item["a"],
                    "b": item["b"],
                    "clip_marker": {
                        "name": item["clip_marker_name"],
                        "color": item["clip_marker_color"],
                        "note": item["note"],
                    },
                }
            )
            pos += item["b"] - item["a"]
        markers.append(
            {
                "frame": sec_start,
                "duration": max(1, pos - sec_start),
                "color": "YELLOW",
                "name": f"Other usable takes ({len(other_usable)})",
                "note": "Fluent takes not matched to a line in the edit.",
                "kind": "section",
            }
        )

    if unusable:
        if line_groups or other_usable:
            add_gap(section_gap)
        elif include_lead_gap:
            add_gap(group_gap)
        sec_start = pos
        for item in unusable:
            item["timeline_pos"] = pos
            rows.append(
                {
                    "pos": pos,
                    "clip": item["clip"],
                    "a": item["a"],
                    "b": item["b"],
                    "clip_marker": {
                        "name": item["clip_marker_name"],
                        "color": item["clip_marker_color"],
                        "note": item["note"],
                    },
                }
            )
            pos += item["b"] - item["a"]
        markers.append(
            {
                "frame": sec_start,
                "duration": max(1, pos - sec_start),
                "color": "RED",
                "name": f"Unusable ({len(unusable)})",
                "note": "Stumbles, fillers, repetitions, and incomplete takes.",
                "kind": "section",
            }
        )

    return rows, markers, group_pos, pos


def build_edit_markers(
    takes: Sequence[dict[str, Any]],
    segments: Sequence[dict[str, Any]],
    plan: dict[str, Any],
    clips: dict[str, dict[str, Any]],
    fps: Fraction,
    tight_cut: bool,
    tight_gap: Fraction,
    edit_length: int,
    source_tc: Callable[[str, int], str],
    group_pos: dict[str, int],
    timeline_start: int,
    start_df: bool,
    separate_not_used: bool,
) -> list[dict[str, Any]]:
    """Build BLUE block markers and RED check/doubt markers for the main edit.

    Resolves same-frame collisions because DaVinci Resolve permits one timeline marker per frame.
    """
    placed: dict[int, dict[str, Any]] = {}
    doubts: dict[int, dict[str, Any]] = {}

    def add(bucket: dict[int, dict[str, Any]], frame: int, kind: str, color: str, name: str, note: str) -> None:
        clamped = max(0, min(frame, max(0, edit_length - 1)))
        item = bucket.setdefault(clamped, {"kind": kind, "color": color, "names": [], "notes": []})
        if name not in item["names"]:
            item["names"].append(name)
        item["notes"].append(note)

    # 1. Block markers whenever block label changes
    run: list[dict[str, Any]] = []
    for take in [*takes, None]:
        if run and (take is None or take["block"] != run[0]["block"]):
            add(
                placed,
                run[0]["pos"],
                "block",
                "BLUE",
                run[0]["block"],
                f"Block {run[0]['block']}: lines {run[0]['line']}–{run[-1]['line']} ({len(run)} takes)",
            )
            run = []
        if take and take["block"]:
            run.append(take)

    # 2. Takeplan doubt markers + transcript content verification
    plan_doubts: dict[str, list[dict[str, Any]]] = {}
    for entry in _pick(plan, "doubts", "twijfel", default=[]) or []:
        if isinstance(entry, dict):
            key = str(_pick(entry, "line", "zin", default=""))
            plan_doubts.setdefault(key, []).append(entry)

    for take in takes:
        line_id = take["line"]
        for entry in plan_doubts.get(line_id, []):
            alt = _pick(entry, "alternative", "alternatief")
            alt = alt if isinstance(alt, dict) else {}
            reason = str(_pick(entry, "reason", "waarom", default="-") or "-")
            if line_id in group_pos:
                loc_tc = frames_to_tc(timeline_start + group_pos[line_id], fps, start_df)
                where_txt = (
                    f"in not-used timeline (Line {line_id} group at {loc_tc})"
                    if separate_not_used
                    else f"in Line {line_id} group at {loc_tc}"
                )
            else:
                where_txt = "see outtakes"
            alt_clip = _pick(alt, "clip", default="-")
            alt_s = _pick(alt, "start", "van", default="")
            alt_e = _pick(alt, "end", "tot", default="")
            add(
                doubts,
                take["pos"],
                "doubt",
                "RED",
                f"Check line {line_id}",
                f"AI doubt: {reason} Alternative: {alt_clip} {alt_s}–{alt_e} ({where_txt}).",
            )

        if take["expand_note"]:
            add(doubts, take["pos"], "doubt", "RED", f"Check line {line_id}", take["expand_note"])

        c = clips[take["clip"]]
        if c["has_transcript"]:
            spoken = spoken_in_range(c["words"], Fraction(take["plan_a"]) / fps, Fraction(take["plan_b"]) / fps)
            if not spoken:
                add(
                    doubts,
                    take["pos"],
                    "doubt",
                    "RED",
                    f"Check line {line_id}",
                    "No transcript words found inside this take: listen.",
                )
            elif take["text"] and (
                similarity(take["text"], spoken) < MIN_SIMILAR or coverage(take["text"], spoken) < MIN_COVERAGE
            ):
                add(
                    doubts,
                    take["pos"],
                    "doubt",
                    "RED",
                    f"Check line {line_id}",
                    f'Transcript mismatch: heard "{spoken}"; plan says "{take["text"]}". Check timestamps.',
                )

    # 3. Cut-boundary warnings: waveform doubts (tight_cut=True) OR WhisperX word-boundary checks (tight_cut=False)
    for seg in segments:
        first_line = seg["takes"][0]["line"]
        last_take = max(seg["takes"], key=lambda t: t["b"])
        end_frame = seg["pos"] + seg["b"] - seg["a"] - 1
        if tight_cut:
            for warn in seg.get("in_doubts") or []:
                add(
                    doubts,
                    seg["pos"],
                    "doubt",
                    "RED",
                    f"Check line {first_line}",
                    f"Waveform cut (in): {warn} ({seg['clip']} {source_tc(seg['clip'], seg['a'])}).",
                )
            for warn in seg.get("out_doubts") or []:
                add(
                    doubts,
                    end_frame,
                    "doubt",
                    "RED",
                    f"Check line {last_take['line']}",
                    f"Waveform cut (out): {warn} ({seg['clip']} {source_tc(seg['clip'], seg['b'])}).",
                )
        elif clips[seg["clip"]]["has_transcript"]:
            words = clips[seg["clip"]]["words"]
            for side, src_f, tl_f, line_ref in (
                ("in-point", seg["a"], seg["pos"], first_line),
                ("out-point", seg["b"], end_frame, last_take["line"]),
            ):
                for warn in _word_boundary_warnings(words, Fraction(src_f) / fps, side, tight_gap):
                    add(
                        doubts,
                        tl_f,
                        "doubt",
                        "RED",
                        f"Check line {line_ref}",
                        f"Cut check: {warn} ({seg['clip']} {source_tc(seg['clip'], src_f)}). Listen.",
                    )

    # Merge doubt markers onto placed dict without colliding with block markers
    for frame, item in sorted(doubts.items()):
        target = (
            frame
            if frame not in placed
            else next(
                (cand for cand in chain(range(frame, edit_length), range(frame - 1, -1, -1)) if cand not in placed),
                None,
            )
        )
        if target is None:
            placed[frame]["kind"] = "doubt"
            placed[frame]["color"] = "RED"
            placed[frame]["names"].extend(n for n in item["names"] if n not in placed[frame]["names"])
            placed[frame]["notes"].extend(item["notes"])
        else:
            placed[target] = item

    return [
        {
            "frame": frame,
            "duration": 1,
            "color": item["color"],
            "name": " · ".join(item["names"]),
            "note": "\n".join(item["notes"]),
            "kind": item["kind"],
        }
        for frame, item in sorted(placed.items())
    ]


def merge_timeline_markers(
    edit_markers: Sequence[dict[str, Any]],
    outtake_markers: Sequence[dict[str, Any]],
    total_frames: int | None = None,
) -> list[dict[str, Any]]:
    """Combine main-edit and outtake timeline markers cleanly, avoiding duplicate frame positions."""
    by_frame: dict[int, dict[str, Any]] = {}
    for m in [*edit_markers, *outtake_markers]:
        orig_frame = int(m["frame"])
        frame = orig_frame
        dur = max(1, int(m.get("duration") or 1))
        if total_frames is not None and total_frames > 0:
            frame = max(0, min(frame, total_frames - 1))
            if frame in by_frame:
                free = next(
                    (c for c in chain(range(frame, total_frames), range(frame - 1, -1, -1)) if c not in by_frame),
                    None,
                )
                if free is not None:
                    frame = free
                else:
                    by_frame[frame]["name"] = f"{by_frame[frame]['name']} · {m['name']}"
                    by_frame[frame]["note"] = f"{by_frame[frame]['note']}\n{m['note']}"
                    continue
            if dur > 1:
                if frame > orig_frame:
                    dur = max(1, dur - (frame - orig_frame))
                dur = min(dur, max(1, total_frames - frame))
        else:
            while frame in by_frame:
                frame += 1
            if dur > 1 and frame > orig_frame:
                dur = max(1, dur - (frame - orig_frame))
        by_frame[frame] = dict(m, frame=frame, duration=dur)
    return [by_frame[f] for f in sorted(by_frame)]
