"""Waveform-based tight cutting using a loudness-normalized pause norm.

Refines rough take boundaries directly on the measured speech mask:
  - Moves cut points to actual speech onset/offset plus tight breathing margins
    (margin_in before speech, margin_out mid-sentence, margin_end after . ? !).
  - Rescues clipped word tails/onsets up to max_fix frames outside the rough cut.
  - Trims short neighbor-word bleed (<= residue frames) separated by silence.
  - Cuts internal dead-air pauses inside a continuous take when >= min_cut frames are removed.
  - Flags speech-through-cut boundaries without moving them so the editor can inspect them.

All frame thresholds scale automatically from seconds to any timeline framerate.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction

from .takes import MAX_WORD_SEC, bound_utterance, ends_sentence
from .timecode import seconds_to_frames


@dataclass(frozen=True)
class CutParams:
    """Frame-scaled tight-cutting parameters (defaults match the 25 fps pause norm)."""

    margin_in: int
    margin_out: int
    margin_end: int
    min_cut: int
    lead_frames: int
    search: int
    residue: int
    max_fix: int
    min_len: int
    dip_frames: int
    residue_gap: int

    @classmethod
    def for_fps(
        cls,
        fps: Fraction,
        margin_in: int | None = None,
        margin_out: int | None = None,
        margin_end: int | None = None,
        min_cut: int | None = None,
    ) -> CutParams:
        return cls(
            margin_in=seconds_to_frames(0.08, fps, 1) if margin_in is None else margin_in,
            margin_out=seconds_to_frames(0.04, fps, 1) if margin_out is None else margin_out,
            margin_end=seconds_to_frames(0.08, fps, 1) if margin_end is None else margin_end,
            min_cut=seconds_to_frames(0.16, fps, 1) if min_cut is None else min_cut,
            lead_frames=seconds_to_frames(0.48, fps, 1),
            search=seconds_to_frames(0.60, fps, 2),
            residue=seconds_to_frames(0.24, fps, 1),
            max_fix=seconds_to_frames(0.20, fps, 1),
            min_len=seconds_to_frames(0.08, fps, 2),
            dip_frames=seconds_to_frames(0.08, fps, 1),
            residue_gap=seconds_to_frames(0.12, fps, 2),
        )


def margin_after_word(
    words_frames: Sequence[tuple[int, str]],
    margin_end: int,
    margin_out: int,
    lead_lookback: int = 2,
) -> Callable[[int], int]:
    """Return a function frame -> trailing margin (margin_end after sentence end, else margin_out)."""
    def _margin(frame: int) -> int:
        prior = [text for start_f, text in words_frames if start_f <= frame - lead_lookback]
        return margin_end if (not prior or ends_sentence(prior[-1])) else margin_out

    return _margin


def expand_take(
    mask: Sequence[bool],
    start_f: int,
    end_f: int,
    words: Sequence[tuple[Fraction, Fraction, str]],
    fps: Fraction,
    clip_end: int,
    lead_frames: int,
    jitter: int | None = None,
) -> tuple[int, int, list[tuple[Fraction, Fraction, str]], str]:
    """Expand a planned take to generous word/speech bounds plus surrounding silence before tight cutting.

    Never drops un-transcribed speech inside [start_f, end_f) between neighboring transcribed words:
    any speech in that gap is preserved and flagged when separated by silence or extending past
    `jitter` frames (default: ~200 ms, matching CutParams.max_fix).

    Returns (expanded_start, expanded_end, words_inside, warning_note).
    """
    n_mask = len(mask)
    a_sec = Fraction(start_f) / fps
    b_sec = Fraction(end_f) / fps
    inside = [w for w in words if a_sec <= (w[0] + w[1]) / 2 < b_sec]
    tol = seconds_to_frames(0.20, fps, 1) if jitter is None else jitter
    if inside:
        ns_sec, ne_sec = bound_utterance(inside)
        ns = math.floor(ns_sec * fps)
        ne = math.ceil(ne_sec * fps)
        last = inside[-1]
        if last[1] <= last[0]:
            # Zero-duration final word (timeless or rounded): follow speech on waveform
            next_starts = [math.floor(w[0] * fps) for w in words if w[0] > last[0]]
            limit = min([*next_starts, end_f, n_mask, clip_end])
            while 0 <= ne < limit and mask[ne]:
                ne += 1
        note = ""
        # Scan only between neighboring transcribed words, capped at MAX_WORD_SEC like bound_utterance
        # (Review B1 + R1). Bloated neighbor silence can no longer hide un-transcribed speech; a
        # neighbor word genuinely longer than 1 s may be flagged instead (safe side: kept — listen).
        prev_words = [w for w in words if (w[0] + w[1]) / 2 < a_sec]
        next_words = [w for w in words if (w[0] + w[1]) / 2 >= b_sec]
        prev_end = max(
            (math.ceil(min(w[1], w[0] + MAX_WORD_SEC) * fps) for w in prev_words),
            default=0,
        )
        next_start = min(
            (math.floor(max(w[0], w[1] - MAX_WORD_SEC) * fps) for w in next_words),
            default=clip_end,
        )
        head_lo = max(0, start_f, prev_end)
        head_hi = min(ns, n_mask)
        tail_lo = max(0, ne)
        tail_hi = min(end_f, n_mask, clip_end, next_start)
        missed_speech = False
        if head_lo < head_hi:
            first_head = next((f for f in range(head_lo, head_hi) if mask[f]), None)
            if first_head is not None:
                separated = any(not mask[f] for f in range(first_head, head_hi))
                if separated or ns - first_head > tol:
                    missed_speech = True
                ns = min(ns, first_head)
        if tail_lo < tail_hi:
            last_tail = next((f for f in range(tail_hi - 1, tail_lo - 1, -1) if mask[f]), None)
            if last_tail is not None:
                separated = any(not mask[f] for f in range(tail_lo, last_tail + 1))
                if separated or (last_tail + 1) - ne > tol:
                    missed_speech = True
                ne = max(ne, last_tail + 1)
        if missed_speech:
            note = "speech inside planned range outside transcript words: kept — listen"
    else:
        lo, hi = max(0, start_f), min(end_f, n_mask)
        speech_frames = [f for f in range(lo, hi) if mask[f]]
        if not speech_frames:
            return (
                start_f,
                end_f,
                [],
                "no transcript words and no speech measured in this take: kept as planned — listen",
            )
        ns = speech_frames[0]
        ne = speech_frames[-1] + 1
        note = "no transcript words in this take: boundaries set from waveform — listen"

    ns = max(0, min(ns, clip_end))
    ne = max(ns, min(ne, clip_end))
    steps = 0
    while steps < lead_frames and 0 <= ns - 1 < n_mask and not mask[ns - 1]:
        ns -= 1
        steps += 1
    steps = 0
    while steps < lead_frames and 0 <= ne < n_mask and ne < clip_end and not mask[ne]:
        ne += 1
        steps += 1
    return ns, ne, inside, note


def refine_piece(
    mask: Sequence[bool],
    start_f: int,
    end_f: int,
    params: CutParams,
    out_margin: Callable[[int], int],
    clip_end: int,
) -> tuple[int, int, list[str], list[str]]:
    """Refine (start_f, end_f) on a clip's speech mask.

    Returns (new_start, new_end, info_notes, doubt_warnings).
    doubt_warnings lists unmovable speech-through-cut or silent boundaries that need human review.
    """
    info: list[str] = []
    doubts: list[str] = []
    n = len(mask)
    limit = min(n, clip_end)
    lo, hi = max(0, start_f), min(limit, end_f)

    # Out-point: find last speech inside [lo, hi) and inspect continuation past end_f
    p = next((f for f in range(hi - 1, lo - 1, -1) if mask[f]), None)
    new_e = end_f
    if p is not None:
        q = p
        while q + 1 < limit and mask[q + 1] and q + 1 <= end_f - 1 + params.search:
            q += 1
        run_start = p
        while run_start - 1 >= lo and mask[run_start - 1]:
            run_start -= 1
        before = next((f for f in range(run_start - 1, lo - 1, -1) if mask[f]), None)
        continues = q + 1 < limit and mask[q + 1]
        rest = p - run_start + 1
        if (
            (continues or q - end_f + 1 > params.max_fix)
            and rest <= params.residue
            and before is not None
            and run_start - before - 1 >= params.residue_gap
        ):
            new_e = min(clip_end, run_start, before + 1 + out_margin(before))
            info.append(f"trimmed next-word bleed ({rest} frames) at end")
        elif continues:
            doubts.append("out-point falls inside speech (voice continues past cut): not moved — listen")
        elif q - end_f + 1 > params.max_fix:
            doubts.append(
                f"speech continues {q - end_f + 1} frames past out-point: not moved "
                "(intentionally trimmed word? listen)"
            )
        else:
            new_e = min(clip_end, q + 1 + out_margin(q))
            if q >= end_f:
                delta = q - end_f + 1
                info.append(f"rescued clipped word tail (+{delta} frame{'s' if delta != 1 else ''}) at end")

    # In-point: find first speech inside [lo, hi) and inspect continuation before start_f
    p = next((f for f in range(lo, hi) if mask[f]), None)
    new_s = start_f
    if p is not None:
        q = p
        while q - 1 >= 0 and mask[q - 1] and q - 1 >= start_f - params.search:
            q -= 1
        run_end = p
        while run_end + 1 < hi and mask[run_end + 1]:
            run_end += 1
        after = next((f for f in range(run_end + 1, hi) if mask[f]), None)
        continues = q - 1 >= 0 and mask[q - 1]
        rest = run_end - p + 1
        if (
            (continues or start_f - q > params.max_fix)
            and rest <= params.residue
            and after is not None
            and after - run_end - 1 >= params.residue_gap
        ):
            new_s = max(0, run_end + 1, after - params.margin_in)
            info.append(f"trimmed previous-word tail ({rest} frames) at start")
        elif continues:
            doubts.append("in-point falls inside speech (voice already active): not moved — listen")
        elif start_f - q > params.max_fix:
            doubts.append(
                f"speech starts {start_f - q} frames before in-point: not moved "
                "(intentionally trimmed word? listen)"
            )
        else:
            new_s = max(0, q - params.margin_in)
            if q < start_f:
                delta = start_f - q
                info.append(f"rescued clipped word start (+{delta} frame{'s' if delta != 1 else ''}) at start")

    new_s = max(0, min(new_s, clip_end))
    new_e = max(0, min(new_e, clip_end))
    if p is None or new_e - new_s < params.min_len:
        doubts.append("no usable speech measured in piece: kept as planned — listen")
        return start_f, end_f, info, doubts
    return new_s, new_e, info, doubts


def find_inner_cuts(
    mask: Sequence[bool],
    start_f: int,
    end_f: int,
    params: CutParams,
    out_margin: Callable[[int], int],
) -> list[tuple[int, int]]:
    """Find internal dead-air pauses inside [start_f, end_f) worth cutting (>= min_cut frames)."""
    if params.min_cut <= 0:
        return []
    cuts: list[tuple[int, int]] = []
    hi = min(end_f, len(mask))
    f = max(1, start_f + 1)
    while f < hi:
        if mask[f] or not mask[f - 1]:
            f += 1
            continue
        b = f
        while b < hi and not mask[b]:
            b += 1
        if b < hi:
            cut_start = f + out_margin(f - 1)
            cut_end = b - params.margin_in
            if cut_end - cut_start >= params.min_cut:
                cuts.append((cut_start, cut_end))
        f = b
    return cuts


def split_by_inner_cuts(start_f: int, end_f: int, cuts: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Split [start_f, end_f) around removed internal pause intervals."""
    segments: list[tuple[int, int]] = []
    cur = start_f
    for cut_a, cut_b in cuts:
        if cut_a > cur:
            segments.append((cur, cut_a))
        cur = max(cur, cut_b)
    if end_f > cur:
        segments.append((cur, end_f))
    return segments or [(start_f, end_f)]


def tighten_pieces(
    merged_pieces: Sequence[dict],
    clips: dict[str, dict],
    masks: dict[str, list[bool]],
    fps: Fraction,
    params: CutParams,
) -> tuple[list[dict], list[dict]]:
    """Refine merged pieces on waveforms and cut internal pauses.

    Returns:
      final_segments: list of {"clip", "a", "b", "pos", "takes", "cut_notes", "cut_doubts", ...}
      piece_report:   per merged-piece summary for the Markdown report
    """
    final_segments: list[dict] = []
    piece_report: list[dict] = []
    pos = 0
    lookback = max(1, seconds_to_frames(0.08, fps, 1))

    for piece in merged_pieces:
        clip_name = piece["clip"]
        c = clips[clip_name]
        mask = masks.get(clip_name)
        old_a, old_b = piece["a"], piece["b"]
        report_old_a = piece.get("plan_a", old_a)
        report_old_b = piece.get("plan_b", old_b)

        if not mask:
            seg = {
                "clip": clip_name,
                "a": old_a,
                "b": old_b,
                "pos": pos,
                "takes": list(piece["takes"]),
                "in_doubts": [],
                "out_doubts": [],
                "info": ["no audio stream: waveform tight-cut skipped"],
            }
            final_segments.append(seg)
            piece_report.append(
                {
                    "clip": clip_name,
                    "pos": pos,
                    "old_a": report_old_a,
                    "old_b": report_old_b,
                    "new_a": old_a,
                    "new_b": old_b,
                    "inner_cuts": 0,
                    "notes": seg["info"],
                }
            )
            pos += old_b - old_a
            continue

        words_f = [(math.floor(w[0] * fps), w[2]) for w in c["words"]]
        out_m = margin_after_word(words_f, params.margin_end, params.margin_out, lookback)
        new_a, new_b, info, doubts = refine_piece(mask, old_a, old_b, params, out_m, c["end_frame"])
        inner = find_inner_cuts(mask, new_a, new_b, params, out_m)
        sub_ranges = split_by_inner_cuts(new_a, new_b, inner)

        in_doubts = [d for d in doubts if d.startswith(("in-point", "speech starts", "no usable"))]
        out_doubts = [d for d in doubts if d.startswith(("out-point", "speech continues"))]
        piece_start_pos = pos
        for idx, (sa, sb) in enumerate(sub_ranges):
            final_segments.append(
                {
                    "clip": clip_name,
                    "a": sa,
                    "b": sb,
                    "pos": pos,
                    "takes": list(piece["takes"]),
                    "in_doubts": in_doubts if idx == 0 else [],
                    "out_doubts": out_doubts if idx == len(sub_ranges) - 1 else [],
                    "info": info if idx == 0 else [],
                }
            )
            pos += sb - sa
        piece_report.append(
            {
                "clip": clip_name,
                "pos": piece_start_pos,
                "old_a": report_old_a,
                "old_b": report_old_b,
                "new_a": new_a,
                "new_b": new_b,
                "inner_cuts": len(inner),
                "notes": info + doubts,
            }
        )

    return final_segments, piece_report
