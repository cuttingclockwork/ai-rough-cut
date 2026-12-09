"""Tests for rough_cut_lib.media and rough_cut_lib.tight_cut using synthetic FFmpeg media."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rough_cut_lib import media as media_mod
from rough_cut_lib.media import (
    compute_threshold,
    measure_envelope,
    measure_loudness,
    probe_media,
    speech_mask,
)
from rough_cut_lib.tight_cut import (
    CutParams,
    expand_take,
    find_inner_cuts,
    margin_after_word,
    refine_piece,
    split_by_inner_cuts,
)
from rough_cut_lib.timecode import NTSC

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_test_clip(
    path: Path,
    duration: float = 4.0,
    fps: str = "25",
    sample_rate: int = 48000,
    tone_ranges: tuple[tuple[float, float], ...] = ((1.0, 2.0),),
    timecode: str = "01:00:00:00",
    audio_streams: int = 1,
    video: bool = True,
) -> None:
    """Create a tiny synthetic clip with exact silent/voiced tone segments using FFmpeg."""
    expr = "+".join(f"between(t,{a},{b})" for a, b in tone_ranges) if tone_ranges else "0"
    vol_expr = f"if({expr},0.35,0.0001)"
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if video:
        cmd += ["-f", "lavfi", "-i", f"color=c=black:s=160x90:r={fps}:d={duration}"]
    for s_idx in range(audio_streams):
        freq = 440 + s_idx * 220
        if s_idx == 0:
            af = f"sine=f={freq}:r={sample_rate}:d={duration},volume='{vol_expr}':eval=frame"
        else:
            # Second stream has tone at a distinct region (2.5–3.5 s)
            af = f"sine=f={freq}:r={sample_rate}:d={duration},volume='if(between(t,2.5,3.5),0.35,0.0001)':eval=frame"
        cmd += ["-f", "lavfi", "-i", af]
    maps = []
    idx = 0
    if video:
        maps += ["-map", "0:v:0"]
        idx = 1
    for s_idx in range(audio_streams):
        maps += ["-map", f"{idx + s_idx}:a:0"]
    cmd += maps
    if video:
        cmd += ["-c:v", "mpeg4", "-q:v", "10", "-timecode", timecode]
    if audio_streams:
        cmd += ["-c:a", "pcm_s16le", "-ac", "2"]
    cmd += [str(path)]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr}")


class TightCutUnitTests(unittest.TestCase):
    def test_refine_rescues_word_tail_and_trims_neighbor_bleed(self):
        params = CutParams.for_fps(Fraction(25))
        # 25 fps defaults must match the pause norm (2 in, 1 mid, 2 end, 4 min_cut)
        self.assertEqual((params.margin_in, params.margin_out, params.margin_end, params.min_cut), (2, 1, 2, 4))

        # Tail extends 3 frames past rough end (<= max_fix=5): should rescue + add margin_end=2
        mask = [False] * 10 + [True] * 23 + [False] * 20
        ns, ne, info, doubts = refine_piece(mask, 8, 30, params, lambda _f: 2, len(mask))
        self.assertEqual((ns, ne), (8, 35))
        self.assertTrue(any("rescued clipped word tail" in m for m in info))
        self.assertEqual(doubts, [])

        # Short 4-frame bleed from next word after 5 frames silence: should trim bleed
        mask2 = [False] * 5 + [True] * 15 + [False] * 5 + [True] * 20
        _ns2, ne2, info2, doubts2 = refine_piece(mask2, 3, 29, params, lambda _f: 2, len(mask2))
        self.assertEqual(ne2, 22)
        self.assertTrue(any("trimmed next-word bleed" in m for m in info2))
        self.assertEqual(doubts2, [])

        # Speech running continuously past out-point (> search): must NOT move, must flag doubt
        mask3 = [False] * 5 + [True] * 50
        _ns3, ne3, _info3, doubts3 = refine_piece(mask3, 3, 25, params, lambda _f: 2, len(mask3))
        self.assertEqual(ne3, 25)
        self.assertTrue(any("out-point falls inside speech" in d for d in doubts3))

    def test_inner_cuts_respect_sentence_margin_and_min_cut(self):
        params = CutParams.for_fps(Fraction(25))
        # Speech 5..14, silence 15..29 (15 frames), speech 30..44
        mask = [False] * 5 + [True] * 10 + [False] * 15 + [True] * 15 + [False] * 5
        out_m = margin_after_word([(5, "Hello.")], margin_end=2, margin_out=1)
        cuts = find_inner_cuts(mask, 3, 47, params, out_m)
        # 15 + 2 = 17, 30 - 2 = 28 -> cut (17, 28) = 11 frames >= 4
        self.assertEqual(cuts, [(17, 28)])
        self.assertEqual(split_by_inner_cuts(3, 47, cuts), [(3, 17), (28, 47)])

        # Mid-sentence word keeps only 1 frame trailing margin
        out_mid = margin_after_word([(5, "Hello,")], margin_end=2, margin_out=1)
        self.assertEqual(find_inner_cuts(mask, 3, 47, params, out_mid), [(16, 28)])

    def test_expand_take_handles_zero_duration_word_and_silence(self):
        fps = Fraction(25)
        mask = [False] * 20 + [True] * 15 + [False] * 20
        words = [(Fraction(20, 25), Fraction(20, 25), "Zero")]  # 0-duration word
        ns, ne, inside, note = expand_take(mask, 15, 45, words, fps, 55, lead_frames=5)
        self.assertEqual(len(inside), 1)
        self.assertEqual(note, "")
        self.assertEqual(ns, 15)  # 20 - 5 silence frames
        self.assertEqual(ne, 40)  # walked speech 20..35 + 5 silence frames

    def test_expand_take_preserves_untranscribed_speech_head_and_tail(self):
        """Review #1: speech inside [plan_a, plan_b) missed by transcript must never be dropped."""
        fps = Fraction(25)
        # Plan [100, 300), transcript words only cover 150..200;
        # un-transcribed speech at head 120..135 ("So,") and tail 210..225
        mask = [False] * 350
        for f in (*range(120, 136), *range(150, 200), *range(210, 226)):
            mask[f] = True
        words = [(Fraction(150, 25), Fraction(200, 25), "middle.")]
        ns, ne, inside, note = expand_take(mask, 100, 300, words, fps, 350, lead_frames=12)
        self.assertEqual(len(inside), 1)
        self.assertLessEqual(ns, 120)
        self.assertGreaterEqual(ne, 226)
        self.assertIn("outside transcript words", note)

        # Head-only un-transcribed speech
        mask_head = [False] * 350
        for f in (*range(120, 136), *range(150, 200)):
            mask_head[f] = True
        ns_h, ne_h, _, note_h = expand_take(mask_head, 100, 300, words, fps, 350, lead_frames=12)
        self.assertLessEqual(ns_h, 120)
        self.assertGreaterEqual(ne_h, 200)
        self.assertIn("outside transcript words", note_h)

        # Tail-only un-transcribed speech
        mask_tail = [False] * 350
        for f in (*range(150, 200), *range(210, 226)):
            mask_tail[f] = True
        ns_t, ne_t, _, note_t = expand_take(mask_tail, 100, 300, words, fps, 350, lead_frames=12)
        self.assertLessEqual(ns_t, 150)
        self.assertGreaterEqual(ne_t, 226)
        self.assertIn("outside transcript words", note_t)

    def test_expand_take_ignores_transcribed_neighbor_words_scenarios_a_b_d(self):
        """Review B1: neighbor words outside the plan must not trigger false notes or degrade cuts."""
        fps = Fraction(25)
        params = CutParams.for_fps(fps)

        # Scenario B: prev word 90..108 (8 f bleed > residue 6), plan 100..200, take words 130..200
        mask_b = [False] * 350
        for f in (*range(90, 108), *range(130, 200)):
            mask_b[f] = True
        words_b = [
            (Fraction(90, 25), Fraction(108, 25), "previous"),
            (Fraction(130, 25), Fraction(200, 25), "target."),
        ]
        ns_b, ne_b, _, note_b = expand_take(
            mask_b, 100, 200, words_b, fps, 350, params.lead_frames, jitter=params.max_fix
        )
        self.assertEqual(note_b, "")
        cut_s, cut_e, _info, doubts = refine_piece(mask_b, ns_b, ne_b, params, lambda _f: 2, 350)
        self.assertEqual(cut_s, 128)
        self.assertEqual(cut_e, 202)
        self.assertEqual(doubts, [])

        # Scenario A: prev word 92..105, plan 100..200, take words 110..190
        mask_a = [False] * 350
        for f in (*range(92, 105), *range(110, 190)):
            mask_a[f] = True
        words_a = [
            (Fraction(92, 25), Fraction(105, 25), "prev"),
            (Fraction(110, 25), Fraction(190, 25), "line."),
        ]
        ns_a, ne_a, _, note_a = expand_take(
            mask_a, 100, 200, words_a, fps, 350, params.lead_frames, jitter=params.max_fix
        )
        self.assertEqual(note_a, "")
        cut_sa, _cut_ea, _ia, doubts_a = refine_piece(mask_a, ns_a, ne_a, params, lambda _f: 2, 350)
        self.assertEqual(cut_sa, 108)
        self.assertEqual(doubts_a, [])

        # Scenario D: next word 296..312, plan 100..300, take words 110..200
        mask_d = [False] * 350
        for f in (*range(110, 200), *range(296, 312)):
            mask_d[f] = True
        words_d = [
            (Fraction(110, 25), Fraction(200, 25), "line."),
            (Fraction(296, 25), Fraction(312, 25), "next"),
        ]
        ns_d, ne_d, _, note_d = expand_take(
            mask_d, 100, 300, words_d, fps, 350, params.lead_frames, jitter=params.max_fix
        )
        self.assertEqual(note_d, "")
        _cut_sd, cut_ed, _id, doubts_d = refine_piece(mask_d, ns_d, ne_d, params, lambda _f: 2, 350)
        self.assertEqual(cut_ed, 202)
        self.assertEqual(doubts_d, [])

    def test_expand_take_continuous_onset_within_max_fix_is_not_flagged(self):
        """Review B2 (scenario C): continuous speech starting 4 f before word (<= max_fix=5) has no note."""
        fps = Fraction(25)
        params = CutParams.for_fps(fps)
        mask = [False] * 300
        for f in range(146, 200):
            mask[f] = True
        words = [(Fraction(150, 25), Fraction(200, 25), "hello.")]
        ns, ne, _, note = expand_take(mask, 100, 200, words, fps, 300, params.lead_frames, jitter=params.max_fix)
        self.assertEqual(note, "")
        self.assertLessEqual(ns, 146)
        cut_s, cut_e, _info, doubts = refine_piece(mask, ns, ne, params, lambda _f: 2, 300)
        self.assertEqual(cut_s, 144)
        self.assertEqual(cut_e, 202)
        self.assertEqual(doubts, [])

    def test_expand_take_caps_bloated_neighbor_word_silence_r1(self):
        """Review R1: >1 s silence attached to a neighbor word must not hide un-transcribed speech inside plan."""
        fps = Fraction(25)
        params = CutParams.for_fps(fps)
        # Head case: prev word "today." spans 60..130 (2.8 s bloated silence; midpoint 95 < 100),
        # plan 100..300, un-transcribed "So," at 110..125, take words from 140..250
        mask_h = [False] * 360
        for f in (*range(60, 75), *range(110, 125), *range(140, 250)):
            mask_h[f] = True
        words_h = [
            (Fraction(60, 25), Fraction(130, 25), "today."),
            (Fraction(140, 25), Fraction(250, 25), "hello."),
        ]
        ns_h, _ne_h, _, note_h = expand_take(
            mask_h, 100, 300, words_h, fps, 360, params.lead_frames, jitter=params.max_fix
        )
        self.assertLessEqual(ns_h, 110)
        self.assertIn("kept — listen", note_h)

        # Tail case: next word spans 265..340 (3.0 s bloated leading silence; midpoint 302.5 >= 300),
        # plan 100..300, take words 140..250, un-transcribed tail speech at 275..290
        mask_t = [False] * 360
        for f in (*range(140, 250), *range(275, 290), *range(325, 340)):
            mask_t[f] = True
        words_t = [
            (Fraction(140, 25), Fraction(250, 25), "hello."),
            (Fraction(265, 25), Fraction(340, 25), "next"),
        ]
        _ns_t, ne_t, _, note_t = expand_take(
            mask_t, 100, 300, words_t, fps, 360, params.lead_frames, jitter=params.max_fix
        )
        self.assertGreaterEqual(ne_t, 290)
        self.assertIn("kept — listen", note_t)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not installed")
class MediaSyntheticTests(unittest.TestCase):
    def test_probe_envelope_loudness_cache_and_44k_ntsc(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            # Leading dash + non-ASCII filename + 44.1 kHz audio + 25 fps
            clip = root / "-tést_clip.mov"
            make_test_clip(clip, duration=4.0, fps="25", sample_rate=44100, tone_ranges=((1.0, 2.2),))

            meta = probe_media(clip)
            self.assertEqual(meta["fps"], Fraction(25))
            self.assertEqual(meta["tc"], "01:00:00:00")
            self.assertEqual(meta["audio_streams"], 1)

            levels = measure_envelope(clip, Fraction(25), audio_stream=1, cache_dir=cache)
            # 4 s at 25 fps => ~100 frames even though source was 44.1 kHz
            self.assertGreaterEqual(len(levels), 98)
            self.assertLessEqual(len(levels), 102)
            lufs = measure_loudness(clip, audio_stream=1, cache_dir=cache)
            th = compute_threshold(lufs)
            self.assertIsNotNone(th)
            mask = speech_mask(levels, threshold=th)
            # Silence around 0.4 s (frame 10), speech around 1.5 s (frame 37), silence around 3.2 s (frame 80)
            self.assertFalse(mask[10])
            self.assertTrue(mask[37])
            self.assertFalse(mask[80])

            # Changing CACHE_SCHEMA invalidates old cache keys automatically for both waveform & loudness (Review B9 + R6)
            before_json = {cf.name for cf in cache.glob("*.json")}
            before_lufs = {cf.name for cf in cache.glob("*.lufs")}
            self.assertEqual(len(before_json), 1)
            self.assertEqual(len(before_lufs), 1)
            with mock.patch.object(media_mod, "CACHE_SCHEMA", "rms48k-hp80-v999"):
                measure_envelope(clip, Fraction(25), audio_stream=1, cache_dir=cache)
                measure_loudness(clip, audio_stream=1, cache_dir=cache)
            after_json = {cf.name for cf in cache.glob("*.json")}
            after_lufs = {cf.name for cf in cache.glob("*.lufs")}
            self.assertEqual(len(after_json), 2)
            self.assertEqual(len(after_lufs), 2)

            # Corrupt cache file must self-heal instead of crashing
            for cf in cache.glob("*.json"):
                cf.write_text("{broken", encoding="utf-8")
            levels2 = measure_envelope(clip, Fraction(25), audio_stream=1, cache_dir=cache)
            self.assertEqual(levels2, levels)

            # Review #13: cache_dir pointing to an existing regular file must fall back cleanly without caching
            not_a_dir = root / "cache_is_a_file"
            not_a_dir.write_text("occupied", encoding="utf-8")
            levels_nocache = measure_envelope(clip, Fraction(25), audio_stream=1, cache_dir=not_a_dir)
            self.assertEqual(levels_nocache, levels)
            self.assertEqual(not_a_dir.read_text(encoding="utf-8"), "occupied")

            # NTSC 29.97 fps zero-drift subframe path + multi-stream audio
            ntsc_clip = root / "ntsc_multi.mov"
            make_test_clip(
                ntsc_clip,
                duration=4.0,
                fps="30000/1001",
                tone_ranges=((0.8, 1.8),),
                timecode="01:00:00;00",
                audio_streams=2,
            )
            meta_n = probe_media(ntsc_clip)
            self.assertEqual(meta_n["fps"], NTSC[30])
            self.assertEqual(meta_n["audio_streams"], 2)
            env_s2 = measure_envelope(ntsc_clip, NTSC[30], audio_stream=2, cache_dir=cache)
            mask_s2 = speech_mask(env_s2)
            # Stream 2 has tone at 2.5-3.5 s (~frames 75-105 @ 29.97), silent at 1.2 s (~frame 36)
            self.assertFalse(mask_s2[36])
            self.assertTrue(mask_s2[88])


if __name__ == "__main__":
    unittest.main()
