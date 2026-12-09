"""Tests for rough_cut_lib.takes."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rough_cut_lib.takes import (
    bound_utterance,
    classify_fluency,
    clip_stem,
    coverage,
    ends_sentence,
    load_transcripts,
    normalize_words,
    similarity,
    split_utterances,
)
from rough_cut_lib.timecode import InputError


class TakesTests(unittest.TestCase):
    def test_clip_stem_and_punctuation(self):
        self.assertEqual(clip_stem("C1284.MP4"), "C1284")
        self.assertEqual(clip_stem("C1284.mp4.json"), "C1284")
        self.assertEqual(clip_stem("Screen Recording at 13.22.41.mov"), "Screen Recording at 13.22.41")
        self.assertEqual(clip_stem(""), "")
        self.assertTrue(ends_sentence('over."'))
        self.assertTrue(ends_sentence("really?)"))
        self.assertFalse(ends_sentence("hello,"))

    def test_normalize_similarity_coverage(self):
        self.assertEqual(normalize_words("Sign-up / 'yes' it’s"), ["sign", "up", "yes", "it's"])
        self.assertEqual(similarity("", "hello"), 0.0)
        self.assertGreaterEqual(similarity("I use AI every single day", "I use AI every day"), 0.8)
        self.assertAlmostEqual(coverage("one two three four", "one two four"), 0.75)

    def test_fluency_and_utterances(self):
        def mk(items):
            return [(Fraction(a), Fraction(b), w) for a, b, w in items]

        clean = mk([(0, 1, "Hello"), (1, 2, "world"), (2, 3, "today.")])
        self.assertEqual(classify_fluency(clean), (True, ""))

        filler = mk([(0, 1, "Hello"), (1, 2, "uh"), (2, 3, "world.")])
        self.assertEqual(classify_fluency(filler), (False, "filler word"))

        rep = mk([(0, 1, "I"), (1, 2, "I"), (2, 3, "think"), (3, 4, "so.")])
        self.assertFalse(classify_fluency(rep)[0])
        self.assertIn("repetition", classify_fluency(rep)[1])

        that_that = mk([(0, 1, "I"), (1, 2, "know"), (2, 3, "that"), (3, 4, "that"), (4, 5, "works.")])
        self.assertEqual(classify_fluency(that_that), (True, ""))

        incomplete = mk([(0, 1, "This"), (1, 2, "never"), (2, 3, "ends")])
        self.assertEqual(classify_fluency(incomplete), (False, "incomplete sentence"))

        frag = mk([(0, 1, "and"), (1, 2, "then"), (2, 3, "this.")])
        self.assertFalse(classify_fluency(frag)[0])

        paused = mk([(0, 1, "First"), (1, 2, "part"), (4, 5, "second.")])
        self.assertEqual(classify_fluency(paused), (True, "mid-line pause (cuttable)"))

        # split_utterances splits on punctuation and > 0.8 s silence
        words = mk([(0, 1, "One"), (1, 2, "two."), (2, 3, "Three"), (5, 6, "four.")])
        utts = split_utterances(words)
        self.assertEqual(len(utts), 3)

        # bound_utterance caps > 1 s silence on outer words, keeps single word whole
        bloated = mk([(0, 5, "First"), (5, 6, "mid"), (6, 12, "last.")])
        self.assertEqual(bound_utterance(bloated), (Fraction(4), Fraction(7)))
        single = mk([(0, 5, "Solo.")])
        self.assertEqual(bound_utterance(single), (Fraction(0), Fraction(5)))

    def test_load_transcripts_whisperx_resolve_and_timeless(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan_file = root / "takeplan.json"
            plan_file.write_text('{"takes": []}', encoding="utf-8")
            (root / "other.json").write_text('{"clicks": []}', encoding="utf-8")
            (root / "C001.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {"start": 1.0, "end": 2.0, "words": [{"word": "100%"}, {"word": "real.", "start": 1.2, "end": 1.6}]},
                            {"start": 5.0, "end": 6.0, "words": [{"word": "2nd"}, {"word": "part.", "start": 5.3, "end": 5.8}]},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            tr, notes = load_transcripts([root], takeplan_path=plan_file)
            self.assertIn("C001", tr)
            self.assertEqual(len(notes), 1)  # skipped other.json, ignored takeplan.json
            words = tr["C001"]["words"]
            # First timeless word of seg 2 must inherit seg 2 start (5.0), not seg 1 end (1.6)
            self.assertEqual(words[0][0], Fraction(1))
            self.assertEqual(words[2][0], Fraction(5))

            # Explicit non-transcript file raises InputError
            with self.assertRaises(InputError):
                load_transcripts([root / "other.json"])

            # Resolve transcript format (50 fps clip)
            res_file = root / "transcripties-v0.json"
            res_file.write_text(
                json.dumps(
                    [
                        {
                            "name": "OBS1.mov",
                            "fps": 50,
                            "start_tc": "00:00:00:00",
                            "path": None,
                            "transcription": {
                                "segments": [
                                    {
                                        "words": [
                                            {"text": "Hello", "start": "00:00:01:00", "end": "00:00:01:25"}
                                        ]
                                    }
                                ]
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )
            tr2, _ = load_transcripts([res_file])
            self.assertEqual(tr2["OBS1"]["words"][0], (Fraction(1), Fraction(3, 2), "Hello"))


if __name__ == "__main__":
    unittest.main()
