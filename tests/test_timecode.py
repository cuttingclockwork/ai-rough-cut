"""Tests for rough_cut_lib.timecode."""

from __future__ import annotations

import math
import sys
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rough_cut_lib.timecode import (
    NTSC,
    InputError,
    frames_to_tc,
    md_cell,
    parse_fps,
    parse_time,
    safe_filename,
    tc_to_frames,
)


class TimecodeTests(unittest.TestCase):
    def test_parse_fps_ntsc_and_integer(self):
        self.assertEqual(parse_fps(25), Fraction(25))
        self.assertEqual(parse_fps("23.976"), NTSC[24])
        self.assertEqual(parse_fps("29.97"), NTSC[30])
        self.assertEqual(parse_fps("59.94"), NTSC[60])
        self.assertEqual(parse_fps("30000/1001"), NTSC[30])
        with self.assertRaises(InputError):
            parse_fps("0")
        with self.assertRaises(InputError):
            parse_fps("500")
        with self.assertRaises(InputError):
            parse_fps(True)

    def test_drop_frame_roundtrip_and_invalid_skipped(self):
        fps = NTSC[30]
        for frame in (0, 1798, 1799, 1800, 1801, 17981, 17982, 107892):
            tc = frames_to_tc(frame, fps, drop_frame=True)
            self.assertIn(";", tc)
            self.assertEqual(tc_to_frames(tc, fps), frame)
        # 00:01:00;00 and 00:01:00;01 do not exist in 29.97 DF; 00:10:00;00 does
        with self.assertRaises(ValueError):
            tc_to_frames("00:01:00;00", fps)
        with self.assertRaises(ValueError):
            tc_to_frames("00:01:00;01", fps)
        self.assertEqual(tc_to_frames("00:10:00;00", fps), 17982)
        # Drop-frame on 25 fps must fail
        with self.assertRaises(ValueError):
            tc_to_frames("01:00:00;00", Fraction(25))

    def test_parse_time_formats(self):
        fps = Fraction(25)
        self.assertEqual(parse_time("01:00:02:10", fps), (Fraction(3602 * 25 + 10, 25), True))
        self.assertEqual(parse_time(12.5, fps), (Fraction(25, 2), False))
        self.assertEqual(parse_time("01:02.500", fps), (Fraction(125, 2), False))
        self.assertEqual(parse_time("01:02:03.25", fps), (Fraction(3723 * 4 + 1, 4), False))
        for bad in (True, None, -1.0, math.nan, math.inf, "01:75:00", "99:99:99:99"):
            with self.assertRaises(ValueError):
                parse_time(bad, fps)

    def test_safe_filename_windows_and_length(self):
        self.assertEqual(safe_filename("CON"), "_CON")
        self.assertEqual(safe_filename("CON .v1"), "_CON .v1")
        self.assertEqual(safe_filename("com1.otio"), "_com1.otio")
        self.assertEqual(safe_filename('a/b:c*d?"<>|'), "a-b-c-d-")
        long_name = "é" * 150  # 300 UTF-8 bytes
        out = safe_filename(long_name)
        self.assertLessEqual(len(out.encode("utf-8")), 180)
        self.assertEqual(safe_filename("..."), "Rough Cut")
        self.assertEqual(md_cell("a | b\nc"), "a / b c")


if __name__ == "__main__":
    unittest.main()
