"""Tests for rough_cut_lib.layout (bilingual takeplan, markers, grouped outtakes)."""

from __future__ import annotations

import sys
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rough_cut_lib.layout import (
    TIGHT_GAP_SEC,
    arrange_outtakes_timeline,
    build_edit_markers,
    build_main_edit,
    build_outtakes,
    interval_overlap,
    map_takes_to_segments,
    merge_timeline_markers,
    parse_takeplan,
)
from rough_cut_lib.tight_cut import CutParams
from rough_cut_lib.timecode import frames_to_tc


def _make_clips():
    fps = Fraction(25)
    # Clip A: 30 s, start TC 01:00:00:00
    # Contains:
    #  - 1.0..4.0 s: Line 1 chosen take
    #  - 5.0..8.0 s: Line 1 fluent alternative
    #  - 10.0..12.5 s: Unusable attempt with filler "uh"
    #  - 14.0..17.0 s: Other usable fluent sentence (>= 4 words)
    #  - 20.0..23.0 s: Line 1 doubt alternative
    words = [
        (Fraction(1), Fraction(15, 10), "This"),
        (Fraction(16, 10), Fraction(20, 10), "is"),
        (Fraction(21, 10), Fraction(25, 10), "line"),
        (Fraction(26, 10), Fraction(32, 10), "one."),
        # Alt take
        (Fraction(5), Fraction(55, 10), "This"),
        (Fraction(56, 10), Fraction(60, 10), "is"),
        (Fraction(61, 10), Fraction(65, 10), "line"),
        (Fraction(66, 10), Fraction(72, 10), "one."),
        # Unusable with filler
        (Fraction(10), Fraction(105, 10), "This"),
        (Fraction(106, 10), Fraction(110, 10), "uh"),
        (Fraction(111, 10), Fraction(118, 10), "fails."),
        # Other usable free sentence (5 words)
        (Fraction(14), Fraction(145, 10), "Bonus"),
        (Fraction(146, 10), Fraction(150, 10), "thought"),
        (Fraction(151, 10), Fraction(155, 10), "for"),
        (Fraction(156, 10), Fraction(160, 10), "later"),
        (Fraction(161, 10), Fraction(168, 10), "here."),
        # Doubt alt
        (Fraction(20), Fraction(205, 10), "This"),
        (Fraction(206, 10), Fraction(210, 10), "really"),
        (Fraction(211, 10), Fraction(215, 10), "is"),
        (Fraction(216, 10), Fraction(222, 10), "one."),
    ]
    return {
        "A": {
            "fps": fps,
            "duration": Fraction(30),
            "asset_duration": Fraction(30),
            "end_frame": 750,
            "tc": "01:00:00:00",
            "base": Fraction(3600),
            "df": False,
            "width": 1920,
            "height": 1080,
            "audio_streams": 1,
            "audio_channels": [2],
            "channels": 2,
            "sample_rate": 48000,
            "path": Path("A.mp4"),
            "words": words,
            "has_transcript": True,
        }
    }


class LayoutTests(unittest.TestCase):
    def test_interval_overlap_union(self):
        # Overlapping intervals must not be double counted
        self.assertEqual(interval_overlap(10, 20, [(10, 18), (12, 18)]), 8)

    def test_bilingual_takeplan_and_grouped_outtakes(self):
        fps = Fraction(25)
        clips = _make_clips()
        # Dutch-key takeplan (verifies bilingual alias support)
        plan = {
            "versie": "v2",
            "takes": [
                {
                    "zin": 1,
                    "blok": "P1",
                    "clip": "A",
                    "van": "01:00:01:00",
                    "tot": "01:00:03:10",
                    "tekst": "This is line one.",
                }
            ],
            "twijfel": [
                {
                    "zin": 1,
                    "alternatief": {"clip": "A", "van": "01:00:20:00", "tot": "01:00:22:10"},
                    "waarom": "Shorter energy.",
                }
            ],
        }
        takes, errors, _notes = parse_takeplan(plan, clips, fps, fps)
        self.assertEqual(errors, [])
        self.assertEqual(len(takes), 1)
        params = CutParams.for_fps(fps)
        segments, _cr, _en = build_main_edit(takes, clips, {}, fps, tight_cut=False, params=params)
        edit_len = segments[-1]["pos"] + (segments[-1]["b"] - segments[-1]["a"])

        def src_tc(clip, f):
            return frames_to_tc(round((clips[clip]["base"] + Fraction(f) / fps) * fps), fps)

        groups, other, unusable, _on = build_outtakes(
            takes, segments, plan, clips, ["A"], fps, fps, src_tc, handle_frames=4
        )
        self.assertEqual(len(groups), 1)
        # Group order: chosen uncut -> doubt_alt -> fluent alt
        self.assertEqual([it["kind"] for it in groups[0]["items"]], ["chosen", "doubt_alt", "alt"])
        self.assertEqual(len(other), 1)
        self.assertIn("Bonus thought", other[0]["spoken"])
        self.assertEqual(len(unusable), 1)
        self.assertEqual(unusable[0]["reason"], "filler word")

        _rows, out_mk, gpos, _end = arrange_outtakes_timeline(
            groups, other, unusable, start_pos=edit_len, section_gap=375, group_gap=50,
            fps=fps, timeline_start=90000, start_df=False, include_lead_gap=True
        )
        self.assertIn("1", gpos)
        self.assertTrue(any(m["name"] == "Not used" and m["color"] == "YELLOW" for m in out_mk))
        self.assertTrue(any(m["name"].startswith("Line 1") and m["color"] == "GREEN" for m in out_mk))
        self.assertTrue(any(m["name"].startswith("Other usable") and m["color"] == "YELLOW" for m in out_mk))
        self.assertTrue(any(m["name"].startswith("Unusable") and m["color"] == "RED" for m in out_mk))
        # Doubt marker in main edit must point to the exact Line 1 group TC on the right
        edit_mk = build_edit_markers(
            takes, segments, plan, clips, fps, tight_cut=False, tight_gap=TIGHT_GAP_SEC,
            edit_length=edit_len, source_tc=src_tc, group_pos=gpos, timeline_start=90000,
            start_df=False, separate_not_used=False
        )
        expected_tc = frames_to_tc(90000 + gpos["1"], fps)
        doubt_notes = "\n".join(m["note"] for m in edit_mk if m["kind"] == "doubt")
        self.assertIn(f"in Line 1 group at {expected_tc}", doubt_notes)
        # Combined markers must have unique frames
        combined = merge_timeline_markers(edit_mk, out_mk, total_frames=_end)
        frames = [m["frame"] for m in combined]
        self.assertEqual(len(frames), len(set(frames)))

    def test_exact_50ms_word_boundary_fraction(self):
        fps = Fraction(25)
        clips = _make_clips()
        # Word "This" starts at 1.000 s. Cut at 0.96 s = 24 frames (40 ms before "This" < 50 ms -> warns)
        # Cut at 0.92 s = 23 frames (80 ms before "This" >= 50 ms -> clean)
        plan_tight = {
            "takes": [{"line": 1, "clip": "A", "start": 0.96, "end": 3.4, "text": "This is line one."}]
        }
        takes, errors, _ = parse_takeplan(plan_tight, clips, fps, fps)
        self.assertEqual(errors, [])
        segs, _, _ = build_main_edit(takes, clips, {}, fps, tight_cut=False, params=CutParams.for_fps(fps))
        mk = build_edit_markers(
            takes, segs, plan_tight, clips, fps, tight_cut=False, tight_gap=Fraction(1, 20),
            edit_length=segs[0]["b"] - segs[0]["a"], source_tc=lambda _c, f: str(f),
            group_pos={}, timeline_start=0, start_df=False, separate_not_used=False
        )
        self.assertTrue(any("40 ms before 'This'" in m["note"] for m in mk))

    def test_rescued_start_aligns_take_pos_to_segment_start(self):
        fps = Fraction(25)
        clips = _make_clips()
        # Speech starts at frame 23 (2 frames before plan_a=25), so refine_piece rescues start to frame 21
        mask = [False] * 23 + [True] * 55 + [False] * 672
        plan = {
            "takes": [
                {"line": 1, "block": "Hook", "clip": "A", "start": 1.0, "end": 3.2, "text": "This is line one."}
            ]
        }
        takes, errors, _ = parse_takeplan(plan, clips, fps, fps)
        self.assertEqual(errors, [])
        segs, _, _ = build_main_edit(takes, clips, {"A": mask}, fps, tight_cut=True, params=CutParams.for_fps(fps))
        self.assertEqual(takes[0]["pos"], segs[0]["pos"])
        self.assertEqual(takes[0]["pos"], 0)

    def test_merged_takes_with_inner_cut_maps_second_take_pos(self):
        """Review missing test: two merged takes split by an internal pause cut map take 2 to post-cut start."""
        fps = Fraction(25)
        clips = _make_clips()
        # Take 1 words at 25..80 (1.0..3.2 s), Take 2 words at 96..150 (3.84..6.0 s):
        # 16-frame pause (<= 2*lead_frames=24) so expand_take merges them into 1 piece, then inner_cuts splits it.
        clips["A"]["words"] = [
            (Fraction(25, 25), Fraction(50, 25), "First"),
            (Fraction(52, 25), Fraction(80, 25), "sentence."),
            (Fraction(96, 25), Fraction(120, 25), "Second"),
            (Fraction(122, 25), Fraction(150, 25), "sentence."),
        ]
        mask = [False] * 750
        for f in (*range(25, 80), *range(96, 150)):
            mask[f] = True
        plan = {
            "takes": [
                {"line": 1, "block": "P1", "clip": "A", "start": 0.8, "end": 3.52, "text": "First sentence."},
                {"line": 2, "block": "P1", "clip": "A", "start": 3.52, "end": 6.2, "text": "Second sentence."},
            ]
        }
        takes, errors, _ = parse_takeplan(plan, clips, fps, fps)
        self.assertEqual(errors, [])
        segs, cut_rep, _ = build_main_edit(takes, clips, {"A": mask}, fps, tight_cut=True, params=CutParams.for_fps(fps))
        self.assertEqual(len(cut_rep), 1)
        self.assertEqual(cut_rep[0]["inner_cuts"], 1)
        self.assertEqual(len(segs), 2)
        self.assertEqual(takes[0]["pos"], segs[0]["pos"])
        self.assertEqual(takes[1]["pos"], segs[1]["pos"])
        # Review #5: cut_report old_a/old_b must be relative to plan_a/plan_b (20..155), not expanded bounds
        self.assertEqual(cut_rep[0]["old_a"], 20)
        self.assertEqual(cut_rep[0]["old_b"], 155)

    def test_outtakes_have_zero_overlapping_source_ranges(self):
        """Review #8: closely spaced utterances and partial overlaps must never share frames in outtakes."""
        fps = Fraction(25)
        clips = _make_clips()
        # Replace clip A words with two adjacent utterances only 2 frames apart (600..650 and 652..700)
        clips["A"]["words"] = [
            (Fraction(25, 25), Fraction(50, 25), "Chosen"),
            (Fraction(51, 25), Fraction(75, 25), "sentence."),
            # Utterance 1: 600..650 (24.00..26.00 s)
            (Fraction(600, 25), Fraction(610, 25), "First"),
            (Fraction(612, 25), Fraction(622, 25), "extra"),
            (Fraction(624, 25), Fraction(634, 25), "usable"),
            (Fraction(636, 25), Fraction(650, 25), "sentence."),
            # Utterance 2: starts right after punctuation at 652..700 (only 2 frames gap < 2*handle=8)
            (Fraction(652, 25), Fraction(662, 25), "Second"),
            (Fraction(664, 25), Fraction(674, 25), "extra"),
            (Fraction(676, 25), Fraction(686, 25), "usable"),
            (Fraction(688, 25), Fraction(700, 25), "sentence."),
        ]
        plan = {"takes": [{"line": 1, "clip": "A", "start": 1.0, "end": 3.0, "text": "Chosen sentence."}]}
        takes, errors, _ = parse_takeplan(plan, clips, fps, fps)
        self.assertEqual(errors, [])
        segs, _, _ = build_main_edit(takes, clips, {}, fps, tight_cut=False, params=CutParams.for_fps(fps))
        groups, other, unusable, _ = build_outtakes(
            takes, segs, plan, clips, ["A"], fps, fps, lambda _c, f: str(f), handle_frames=4
        )
        non_chosen = [
            it for g in groups for it in g["items"] if it["kind"] != "chosen"
        ] + list(other) + list(unusable)
        self.assertEqual(len(non_chosen), 2)
        spans = sorted((it["a"], it["b"]) for it in non_chosen)
        for i in range(len(spans) - 1):
            self.assertLessEqual(spans[i][1], spans[i + 1][0])

    def test_outtakes_keep_all_free_spans_around_middle_chosen_take(self):
        """Review B3: every word outside the edit in a split utterance lands in its own outtake item."""
        fps = Fraction(25)
        clips = _make_clips()
        # One continuous utterance 100..440 (no pause >= 0.9 s, no mid punctuation) with chosen take 220..318
        clips["A"]["words"] = [
            (Fraction(100, 25), Fraction(125, 25), "Before"),
            (Fraction(130, 25), Fraction(155, 25), "part"),
            (Fraction(160, 25), Fraction(185, 25), "stays"),
            (Fraction(190, 25), Fraction(215, 25), "here"),
            # Chosen middle segment [220, 318)
            (Fraction(222, 25), Fraction(250, 25), "selected"),
            (Fraction(255, 25), Fraction(285, 25), "middle"),
            (Fraction(290, 25), Fraction(315, 25), "take"),
            # After middle segment
            (Fraction(322, 25), Fraction(348, 25), "after"),
            (Fraction(352, 25), Fraction(380, 25), "part"),
            (Fraction(384, 25), Fraction(410, 25), "stays"),
            (Fraction(414, 25), Fraction(440, 25), "too."),
        ]
        plan = {
            "takes": [
                {
                    "line": 1,
                    "clip": "A",
                    "start": 220 / 25,
                    "end": 318 / 25,
                    "text": "selected middle take",
                }
            ]
        }
        takes, errors, _ = parse_takeplan(plan, clips, fps, fps)
        self.assertEqual(errors, [])
        segs, _, _ = build_main_edit(takes, clips, {}, fps, tight_cut=False, params=CutParams.for_fps(fps))
        groups, other, unusable, _ = build_outtakes(
            takes, segs, plan, clips, ["A"], fps, fps, lambda _c, f: str(f), handle_frames=4
        )
        non_chosen = [
            it for g in groups for it in g["items"] if it["kind"] != "chosen"
        ] + list(other) + list(unusable)
        self.assertEqual(len(non_chosen), 2)
        non_chosen.sort(key=lambda it: it["a"])
        # Both halves preserved with exact per-span text, per-span fluency, and zero overlap with [220, 318)
        self.assertEqual(non_chosen[0]["spoken"], "Before part stays here")
        self.assertLessEqual(non_chosen[0]["b"], 220)
        self.assertEqual(non_chosen[0]["reason"], "incomplete sentence")
        self.assertEqual(non_chosen[1]["spoken"], "after part stays too.")
        self.assertGreaterEqual(non_chosen[1]["a"], 318)
        self.assertEqual(non_chosen[1]["reason"], "starts mid-sentence (restart fragment)")
        self.assertEqual(len(unusable), 2)

    def test_map_takes_to_segments_duplicate_non_adjacent_and_merged_no_inner_cut(self):
        """Review B4: duplicate non-adjacent takes and merged takes without inner cut map exact pos."""
        fps = Fraction(25)
        clips = _make_clips()
        clips["B"] = {**clips["A"], "words": [(Fraction(50, 25), Fraction(90, 25), "Middle.")]}
        clips["A"]["words"] = [
            (Fraction(25, 25), Fraction(50, 25), "First"),
            (Fraction(52, 25), Fraction(60, 25), "part"),
            (Fraction(64, 25), Fraction(95, 25), "second."),
        ]
        # (a) Duplicate non-adjacent take: take 1 = A 25..60, take 2 = B 50..90, take 3 = A 25..60
        mask_a = [False] * 750
        for f in (*range(25, 60), *range(64, 95)):
            mask_a[f] = True
        mask_b = [False] * 750
        for f in range(50, 90):
            mask_b[f] = True
        plan_dup = {
            "takes": [
                {"line": 1, "clip": "A", "start": 1.0, "end": 2.4, "text": "First part"},
                {"line": 2, "clip": "B", "start": 2.0, "end": 3.6, "text": "Middle."},
                {"line": 3, "clip": "A", "start": 1.0, "end": 2.4, "text": "First part"},
            ]
        }
        takes_d, errors_d, _ = parse_takeplan(plan_dup, clips, fps, fps)
        self.assertEqual(errors_d, [])
        segs_d, _, _ = build_main_edit(
            takes_d, clips, {"A": mask_a, "B": mask_b}, fps, tight_cut=True, params=CutParams.for_fps(fps)
        )
        self.assertEqual(len(segs_d), 3)
        # segs_d[2]["a"] is 23 (2 f margin before ka=25); take 3 must map to segs_d[2]["pos"], NOT +2!
        self.assertEqual(takes_d[0]["pos"], segs_d[0]["pos"])
        self.assertEqual(takes_d[1]["pos"], segs_d[1]["pos"])
        self.assertEqual(takes_d[2]["pos"], segs_d[2]["pos"])
        self.assertNotIn("dur", takes_d[0])
        self.assertNotIn("matched_segments", takes_d[0])

        # (b) Two merged takes WITHOUT internal pause cut (4 f pause < margin_out+margin_in+min_cut)
        plan_merged = {
            "takes": [
                {"line": 1, "clip": "A", "start": 1.0, "end": 2.44, "text": "First part"},
                {"line": 2, "clip": "A", "start": 2.44, "end": 3.84, "text": "second."},
            ]
        }
        takes_m, errors_m, _ = parse_takeplan(plan_merged, clips, fps, fps)
        self.assertEqual(errors_m, [])
        segs_m, cut_rep_m, _ = build_main_edit(
            takes_m, clips, {"A": mask_a}, fps, tight_cut=True, params=CutParams.for_fps(fps)
        )
        self.assertEqual(len(segs_m), 1)
        self.assertEqual(cut_rep_m[0]["inner_cuts"], 0)
        self.assertEqual(takes_m[0]["pos"], 0)
        # Second take shares segs_m[0] -> earlier_in_first == True -> positioned at word start (64 - seg.a)
        self.assertEqual(takes_m[1]["pos"], segs_m[0]["pos"] + (64 - segs_m[0]["a"]))
        # Sanity check direct call with synthetic segments without 'takes'
        synth_segs = [{"clip": "A", "a": 23, "b": 97, "pos": 10}]
        self.assertEqual(map_takes_to_segments(takes_m, synth_segs, clips, fps), [])
        self.assertEqual(takes_m[0]["pos"], 10)
        self.assertEqual(takes_m[1]["pos"], 10 + (64 - 23))

    def test_merge_timeline_markers_shrinks_shifted_span_duration(self):
        """Review B6: a span marker nudged right on collision shrinks so it never spills into the next group."""
        edit_m = [{"frame": 10, "duration": 1, "color": "YELLOW", "name": "Not used", "note": "", "kind": "section"}]
        out_m = [
            {"frame": 10, "duration": 50, "color": "GREEN", "name": "Line 1", "note": "", "kind": "group"},
            {"frame": 60, "duration": 40, "color": "GREEN", "name": "Line 2", "note": "", "kind": "group"},
        ]
        merged = merge_timeline_markers(edit_m, out_m, total_frames=100)
        self.assertEqual([(m["frame"], m["duration"]) for m in merged], [(10, 1), (11, 49), (60, 40)])


if __name__ == "__main__":
    unittest.main()
