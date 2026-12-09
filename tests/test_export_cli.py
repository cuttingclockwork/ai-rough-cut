"""End-to-end CLI, OTIO/FCPXML export, atomic write, and safety tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_rough_cut
from rough_cut_lib.export import atomic_write
from tests.test_media_and_cut import HAS_FFMPEG, make_test_clip


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class AtomicWriteTests(unittest.TestCase):
    def test_atomic_write_rollback_cleans_tmp_on_replace_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1, p2 = root / "a.otio", root / "b.md"
            with mock.patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                atomic_write({p1: "one", p2: "two"})
            self.assertEqual(list(root.iterdir()), [])

    def test_atomic_write_rollback_on_second_replace_restores_backups(self):
        """Review #2: failing on the 2nd target replace must restore existing files and leave no .tmp/.bak."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1, p2 = root / "a.otio", root / "b.md"
            p1.write_text("OLD_OTIO", encoding="utf-8")
            p2.write_text("OLD_MD", encoding="utf-8")

            real_replace = os.replace
            swap_calls = {"n": 0}

            def flaky_replace(src, dst):
                # Backup calls target .bak; target swap calls target a.otio then b.md
                if str(dst).endswith((".otio", ".md")) and str(src).endswith(".tmp"):
                    swap_calls["n"] += 1
                    if swap_calls["n"] == 2:
                        raise OSError("locked file")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=flaky_replace), self.assertRaises(OSError):
                atomic_write({p1: "NEW_OTIO", p2: "NEW_MD"})

            self.assertEqual(p1.read_text(encoding="utf-8"), "OLD_OTIO")
            self.assertEqual(p2.read_text(encoding="utf-8"), "OLD_MD")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["a.otio", "b.md"])

    def test_atomic_write_rollback_on_open_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = root / "a.otio"
            p2 = root / "missing_dir" / "b.md"
            with self.assertRaises(OSError):
                atomic_write({p1: "one", p2: "two"})
            self.assertEqual(list(root.iterdir()), [])

    def test_atomic_write_mixed_new_and_existing_backup_fail_stale_warn_and_restore_fail(self):
        """Review B5: mixed new+existing rollback, backup-phase failure, stale unlink warning, restore failure."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_replace = os.replace

            # (a) File 1 is NEW, File 2 EXISTS; failure on 2nd swap removes File 1 and restores File 2
            p1, p2 = root / "new.otio", root / "exist.md"
            p2.write_text("OLD_EXIST", encoding="utf-8")
            swaps = {"n": 0}

            def fail_2nd_swap(src, dst):
                if str(src).endswith(".tmp"):
                    swaps["n"] += 1
                    if swaps["n"] == 2:
                        raise OSError("locked 2nd target")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_2nd_swap), self.assertRaises(OSError):
                atomic_write({p1: "NEW_1", p2: "NEW_2"})
            self.assertFalse(p1.exists())
            self.assertEqual(p2.read_text(encoding="utf-8"), "OLD_EXIST")
            self.assertEqual([p.name for p in root.iterdir()], ["exist.md"])

            # (b) Failure during backup phase on 2nd existing file restores 1st backup cleanly
            p1.write_text("OLD_1", encoding="utf-8")
            baks = {"n": 0}

            def fail_2nd_backup(src, dst):
                if str(dst).endswith(".bak"):
                    baks["n"] += 1
                    if baks["n"] == 2:
                        raise OSError("backup denied")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_2nd_backup), self.assertRaises(OSError):
                atomic_write({p1: "NEW_1", p2: "NEW_2"})
            self.assertEqual(p1.read_text(encoding="utf-8"), "OLD_1")
            self.assertEqual(p2.read_text(encoding="utf-8"), "OLD_EXIST")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["exist.md", "new.otio"])

            # (c) Stale unlink failure after commit returns warning instead of raising
            stale = root / "old not-used.otio"
            stale.write_text("STALE", encoding="utf-8")
            real_unlink = Path.unlink

            def fail_stale_unlink(self_path, missing_ok=False):
                if self_path.name == "old not-used.otio":
                    raise OSError("in use")
                return real_unlink(self_path, missing_ok=missing_ok)

            with mock.patch.object(Path, "unlink", fail_stale_unlink):
                warnings = atomic_write({p1: "OK_1"}, remove_stale=[stale])
            self.assertEqual(p1.read_text(encoding="utf-8"), "OK_1")
            self.assertEqual(len(warnings), 1)
            self.assertIn(str(stale), warnings[0])
            stale.unlink()

            # (d) Restore failure during rollback raises OSError naming full leftover .bak & target paths (Review B5 + R5)
            def fail_swap_and_restore(src, dst):
                if str(src).endswith(".tmp"):
                    raise OSError("swap failed")
                if str(src).endswith(".bak"):
                    raise OSError("restore denied")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_swap_and_restore), self.assertRaises(OSError) as ctx:
                atomic_write({p1: "BAD"})
            self.assertIn(str(root / ".ai-rough-cut-"), str(ctx.exception))
            self.assertIn(".bak", str(ctx.exception))
            self.assertIn(str(p1), str(ctx.exception))
            self.assertIn("rollback incomplete", str(ctx.exception))

            # (e) BaseException (e.g. KeyboardInterrupt) during swap with failed restore logs WARNING to stderr (Review R5)
            p1.write_text("KEEP_KB", encoding="utf-8")

            def interrupt_swap_and_fail_restore(src, dst):
                if str(src).endswith(".tmp"):
                    raise KeyboardInterrupt()
                if str(src).endswith(".bak"):
                    raise OSError("restore denied on interrupt")
                return real_replace(src, dst)

            kb_err = io.StringIO()
            with (
                mock.patch("os.replace", side_effect=interrupt_swap_and_fail_restore),
                mock.patch.object(sys, "stderr", kb_err),
                self.assertRaises(KeyboardInterrupt),
            ):
                atomic_write({p1: "BAD_KB"})
            self.assertIn("WARNING: rollback incomplete", kb_err.getvalue())
            self.assertIn(str(root / ".ai-rough-cut-"), kb_err.getvalue())
            self.assertIn(str(p1), kb_err.getvalue())
            self.assertIn(".bak", kb_err.getvalue())


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not installed")
class EndToEndCLITests(unittest.TestCase):
    def _build_fixture(self, root: Path):
        media = root / "media"
        tr_dir = root / "transcripts"
        out = root / "out"
        media.mkdir()
        tr_dir.mkdir()
        out.mkdir()

        # Clip 1 (video + 2 audio streams, 6 s): speech 0.6..2.0 (line 1) and 3.5..5.0 (alt line 1)
        c1 = media / "C0001.mov"
        make_test_clip(
            c1, duration=6.0, fps="25", tone_ranges=((0.6, 2.0), (3.5, 5.0)),
            timecode="01:00:00:00", audio_streams=2, video=True,
        )
        # Clip 2 (audio-only WAV, 4 s): speech 0.5..2.0 (line 2)
        c2 = media / "VO001.wav"
        make_test_clip(
            c2, duration=4.0, fps="25", tone_ranges=((0.5, 2.0),),
            audio_streams=1, video=False,
        )
        # Clip 3 (video-only silent clip, 3 s)
        c3 = media / "BROLL.mov"
        make_test_clip(c3, duration=3.0, fps="25", audio_streams=0, video=True)

        (tr_dir / "C0001.json").write_text(
            json.dumps(
                {
                    "segments": [
                        {
                            "start": 0.6,
                            "end": 2.0,
                            "words": [
                                {"word": "Here", "start": 0.6, "end": 0.9},
                                {"word": "is", "start": 0.95, "end": 1.1},
                                {"word": "line", "start": 1.15, "end": 1.5},
                                {"word": "one.", "start": 1.55, "end": 2.0},
                            ],
                        },
                        {
                            "start": 3.5,
                            "end": 5.0,
                            "words": [
                                {"word": "Here", "start": 3.5, "end": 3.8},
                                {"word": "is", "start": 3.85, "end": 4.0},
                                {"word": "line", "start": 4.05, "end": 4.4},
                                {"word": "one.", "start": 4.45, "end": 5.0},
                            ],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        (tr_dir / "VO001.json").write_text(
            json.dumps(
                {
                    "segments": [
                        {
                            "start": 0.5,
                            "end": 2.0,
                            "words": [
                                {"word": "Second", "start": 0.5, "end": 1.0},
                                {"word": "voiceover", "start": 1.05, "end": 1.5},
                                {"word": "line.", "start": 1.55, "end": 2.0},
                            ],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        plan = root / "takeplan.json"
        plan.write_text(
            json.dumps(
                {
                    "version": "v1",
                    "takes": [
                        {
                            "line": 1,
                            "block": "Hook",
                            "clip": "C0001",
                            "start": "01:00:00:12",
                            "end": "01:00:02:05",
                            "text": "Here is line one.",
                        },
                        {
                            "line": 2,
                            "block": "Hook",
                            "clip": "VO001",
                            "start": 0.4,
                            "end": 2.2,
                            "text": "Second voiceover line.",
                        },
                        {
                            "line": 3,
                            "block": "Hook",
                            "clip": "BROLL",
                            "start": 0.5,
                            "end": 1.5,
                            "text": "",
                        },
                    ],
                    "doubts": [
                        {
                            "line": 1,
                            "alternative": {"clip": "C0001", "start": 3.4, "end": 5.1},
                            "reason": "Alternate take.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return media, tr_dir, out, plan, (c1, c2, c3)

    def test_single_timeline_default_and_separate_and_no_tight_cut(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            media, tr_dir, out, plan, origs = self._build_fixture(root)
            hashes_before = {p: _sha256(p) for p in origs}

            # 1. Default run: tight waveform cut ON, single timeline (chosen left, outtakes right)
            ai_rough_cut.main(
                [
                    str(plan),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--out", str(out),
                    "--name", "Demo Cut",
                    "--no-cache",
                ]
            )
            otio_path = out / "Demo Cut.otio"
            fcpxml_path = out / "Demo Cut.fcpxml"
            md_path = out / "Demo Cut.md"
            self.assertTrue(otio_path.is_file() and fcpxml_path.is_file() and md_path.is_file())
            self.assertFalse((out / "Demo Cut not-used.otio").exists())

            tl = json.loads(otio_path.read_text(encoding="utf-8"))
            self.assertEqual(tl["OTIO_SCHEMA"], "Timeline.1")
            self.assertEqual(tl["tracks"]["name"], "Demo Cut")
            ppro_meta = tl["tracks"]["metadata"]["PremierePro_OTIO"]
            self.assertEqual(ppro_meta["VideoResolution"], {"width": 160, "height": 90})
            self.assertEqual(ppro_meta["VideoFrameRate"], 25.0)
            v_children = tl["tracks"]["children"][0]["children"]
            a_children = tl["tracks"]["children"][1]["children"]
            # Audio-only clip VO001 must produce a Gap on V1 and a Clip on A1
            self.assertTrue(any(c["OTIO_SCHEMA"] == "Gap.1" for c in v_children))
            # Video-only clip BROLL must produce a Gap on A1
            self.assertTrue(any(c["OTIO_SCHEMA"] == "Gap.1" for c in a_children))
            # Markers must include Hook (BLUE), Check line 1 (RED), Not used (YELLOW), Line 1 (GREEN span)
            mk_names = [m["name"] for m in tl["tracks"]["markers"]]
            self.assertIn("Hook", mk_names)
            self.assertTrue(any(n.startswith("Check line 1") for n in mk_names))
            self.assertIn("Not used", mk_names)
            self.assertTrue(any(n.startswith("Line 1") for n in mk_names))
            # Multi-stream clip C0001 gets Channels metadata on A1
            a_c1 = next(c for c in a_children if c.get("name") == "C0001")
            self.assertIn("Channels", a_c1["metadata"]["Resolve_OTIO"])
            # Clip markers appear on outtake clips
            outtake_clip_markers = [m for c in v_children for m in c.get("markers", [])]
            self.assertTrue(any("Chosen" in m["name"] for m in outtake_clip_markers))
            self.assertTrue(any("AI doubt" in m["name"] for m in outtake_clip_markers))

            # FCPXML parses as valid XML
            xml_root = ET.fromstring(fcpxml_path.read_text(encoding="utf-8"))  # nosec B314
            self.assertEqual(xml_root.tag, "fcpxml")
            self.assertEqual(xml_root.attrib.get("version"), "1.10")

            # Refuses to overwrite without --overwrite
            with self.assertRaises(SystemExit):
                ai_rough_cut.main(
                    [
                        str(plan),
                        "--transcript", str(tr_dir),
                        "--media", str(media),
                        "--out", str(out),
                        "--name", "Demo Cut",
                        "--no-cache",
                    ]
                )

            # 2. Separate not-used + --otio-url + --no-tight-cut
            ai_rough_cut.main(
                [
                    str(plan),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--out", str(out),
                    "--name", "Demo Cut",
                    "--separate-not-used",
                    "--otio-url",
                    "--no-tight-cut",
                    "--overwrite",
                ]
            )
            nu_otio = out / "Demo Cut not-used.otio"
            self.assertTrue(nu_otio.is_file())
            tl_sep = json.loads(otio_path.read_text(encoding="utf-8"))
            first_clip = next(c for c in tl_sep["tracks"]["children"][0]["children"] if c["OTIO_SCHEMA"] == "Clip.2")
            self.assertTrue(first_clip["media_references"]["DEFAULT_MEDIA"]["target_url"].startswith("file://"))

            # 3. Switching back to single-timeline with --overwrite removes stale not-used files
            ai_rough_cut.main(
                [
                    str(plan),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--out", str(out),
                    "--name", "Demo Cut",
                    "--no-tight-cut",
                    "--overwrite",
                ]
            )
            self.assertFalse(nu_otio.exists())

            # Source media must be 100% untouched
            for p, old_hash in hashes_before.items():
                self.assertEqual(_sha256(p), old_hash)

    def test_invalid_inputs_write_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "out"
            out.mkdir()
            bad_plan = root / "bad.json"
            bad_plan.write_text('{"takes": []}', encoding="utf-8")
            tr = root / "t.json"
            tr.write_text('{"segments": []}', encoding="utf-8")
            with self.assertRaises(SystemExit):
                ai_rough_cut.main([str(bad_plan), "--transcript", str(tr), "--out", str(out)])
            self.assertEqual(list(out.iterdir()), [])
            with self.assertRaises(SystemExit):
                ai_rough_cut.main([str(bad_plan), "--transcript", str(tr), "--section-gap", "nan"])
            # Review #9: null or scalar JSON takeplan must exit cleanly (SystemExit, never TypeError)
            for payload in ("null", "5", '"hello"'):
                bad_plan.write_text(payload, encoding="utf-8")
                with self.assertRaises(SystemExit) as ctx:
                    ai_rough_cut.main([str(bad_plan), "--transcript", str(tr), "--out", str(out)])
                self.assertIn("JSON object", str(ctx.exception))
            self.assertEqual(list(out.iterdir()), [])

    def test_50fps_zero_tc_warning_and_exact_otio_numbers(self):
        """Review #3 & B8: mixed 25 fps + 50 fps clips default to native clip fps; takeplan 'fps' overrides."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            media, tr_dir, out = root / "media", root / "tr", root / "out"
            media.mkdir()
            tr_dir.mkdir()
            out.mkdir()
            sony = media / "SONY25.mov"
            make_test_clip(sony, duration=4.0, fps="25", tone_ranges=((1.0, 2.5),), timecode="01:00:00:00")
            obs = media / "OBS50.mov"
            make_test_clip(obs, duration=4.0, fps="50", tone_ranges=((1.0, 2.5),), timecode="00:00:00:00")
            # Unreadable extra file for outtakes (Review #10: must warn, not abort)
            (media / "BROKEN.mov").write_bytes(b"not a valid media file")
            (tr_dir / "BROKEN.json").write_text('{"segments": []}', encoding="utf-8")
            (tr_dir / "SONY25.json").write_text(
                json.dumps({"segments": [{"start": 1.0, "end": 2.4, "words": [{"word": "Cam.", "start": 1.0, "end": 2.0}]}]}),
                encoding="utf-8",
            )
            # UTF-8 BOM transcript (Review #14)
            (tr_dir / "OBS50.json").write_text(
                json.dumps({"segments": [{"start": 1.0, "end": 2.5, "words": [{"word": "Hi.", "start": 1.0, "end": 2.0}]}]}),
                encoding="utf-8-sig",
            )
            plan = root / "plan.json"
            # 1. No top-level "fps": SONY25 read at 25 fps (1.0..2.4 s = 35 f), OBS50 at native 50 fps (1.0..2.2 s = 60 f)
            plan.write_text(
                json.dumps(
                    {
                        "takes": [
                            {"line": 1, "clip": "SONY25", "start": "01:00:01:00", "end": "01:00:02:10", "text": "Cam."},
                            {"line": 2, "clip": "OBS50", "start": "00:00:01:00", "end": "00:00:02:10", "text": "Hi."},
                        ]
                    }
                ),
                encoding="utf-8-sig",
            )
            ai_rough_cut.main(
                [
                    str(plan),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--fps", "25",
                    "--name", "OBS Native",
                    "--out", str(out),
                    "--no-tight-cut",
                    "--no-cache",
                ]
            )
            md_nat = (out / "OBS Native.md").read_text(encoding="utf-8")
            self.assertIn("native 50 fps", md_nat)
            self.assertNotIn("SONY25: takeplan timecodes", md_nat)
            self.assertIn("BROKEN: media unreadable", md_nat)
            tl_nat = json.loads((out / "OBS Native.otio").read_text(encoding="utf-8"))
            c_sony, c_obs = tl_nat["tracks"]["children"][0]["children"][:2]
            self.assertEqual(c_sony["source_range"]["start_time"]["rate"], 25.0)
            self.assertEqual(c_sony["source_range"]["duration"]["value"], 35.0)
            self.assertEqual(c_obs["source_range"]["start_time"]["rate"], 50.0)
            self.assertEqual(c_obs["source_range"]["start_time"]["value"], 50.0)
            self.assertEqual(c_obs["source_range"]["duration"]["value"], 60.0)

            # 2. Explicit takeplan "fps": 25 overrides OBS50 -> 00:00:02:10 = 2.4 s = 70 f @ 50 fps + warning
            plan_ov = root / "plan_override.json"
            plan_ov.write_text(
                json.dumps(
                    {
                        "fps": 25,
                        "takes": [
                            {"line": 1, "clip": "OBS50", "start": "00:00:01:00", "end": "00:00:02:10", "text": "Hi."}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            ai_rough_cut.main(
                [
                    str(plan_ov),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--fps", "25",
                    "--name", "OBS Override",
                    "--out", str(out),
                    "--no-tight-cut",
                    "--no-cache",
                ]
            )
            md_ov = (out / "OBS Override.md").read_text(encoding="utf-8")
            self.assertIn("50 fps source", md_ov)
            tl_ov = json.loads((out / "OBS Override.otio").read_text(encoding="utf-8"))
            c0 = tl_ov["tracks"]["children"][0]["children"][0]
            self.assertEqual(c0["source_range"]["start_time"]["value"], 50.0)
            self.assertEqual(c0["source_range"]["duration"]["value"], 70.0)

            # 3. Review R3: OBS50 with FF >= 25 (e.g. 00:00:02:35) is unambiguously native 50 fps -> 0 fps note
            plan_unambig = root / "plan_unambig.json"
            plan_unambig.write_text(
                json.dumps(
                    {
                        "takes": [
                            {"line": 1, "clip": "OBS50", "start": "00:00:01:00", "end": "00:00:02:35", "text": "Hi."}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            ai_rough_cut.main(
                [
                    str(plan_unambig),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--fps", "25",
                    "--name", "OBS Unambig",
                    "--out", str(out),
                    "--no-tight-cut",
                    "--no-cache",
                ]
            )
            md_unambig = (out / "OBS Unambig.md").read_text(encoding="utf-8")
            self.assertNotIn("native 50 fps", md_unambig)

    def test_2997_drop_frame_and_separate_group_gap_zero_and_wav_first_fps(self):
        """Review #6, #7, #11 & missing 29.97 DF test."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            media, tr_dir, out = root / "media", root / "tr", root / "out"
            media.mkdir()
            tr_dir.mkdir()
            out.mkdir()
            # WAV first, then 29.97 DF video clip (Review #11: auto --fps must pick video clip's 29.97!)
            wav = media / "VO.wav"
            make_test_clip(wav, duration=3.0, fps="30000/1001", tone_ranges=((0.5, 1.5),), audio_streams=1, video=False)
            vid = media / "DFCLIP.mov"
            make_test_clip(
                vid, duration=6.0, fps="30000/1001", tone_ranges=((1.0, 2.0), (3.5, 4.5)),
                timecode="01:00:00;00", audio_streams=1, video=True,
            )
            (tr_dir / "VO.json").write_text(
                json.dumps({"segments": [{"start": 0.5, "end": 1.5, "words": [{"word": "Intro.", "start": 0.5, "end": 1.4}]}]}),
                encoding="utf-8",
            )
            (tr_dir / "DFCLIP.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {
                                "start": 1.0,
                                "end": 2.0,
                                "words": [
                                    {"word": "Drop", "start": 1.0, "end": 1.3},
                                    {"word": "frame", "start": 1.35, "end": 1.65},
                                    {"word": "line.", "start": 1.7, "end": 2.0},
                                ],
                            },
                            {
                                "start": 3.5,
                                "end": 4.5,
                                "words": [
                                    {"word": "Drop", "start": 3.5, "end": 3.8},
                                    {"word": "frame", "start": 3.85, "end": 4.15},
                                    {"word": "line.", "start": 4.2, "end": 4.5},
                                ],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            plan = root / "plan_df.json"
            plan.write_text(
                json.dumps(
                    {
                        "takes": [
                            {"line": 1, "clip": "VO", "start": 0.5, "end": 1.5, "text": "Intro."},
                            {"line": 2, "clip": "DFCLIP", "start": "01:00:01;00", "end": "01:00:02;00", "text": "Drop frame line."},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            # Review #6: --separate-not-used with --group-gap 0 must deduplicate marker frames
            ai_rough_cut.main(
                [
                    str(plan),
                    "--transcript", str(tr_dir),
                    "--media", str(media),
                    "--start", "01:00:00;00",
                    "--name", "DF Test",
                    "--out", str(out),
                    "--separate-not-used",
                    "--group-gap", "0",
                    "--no-tight-cut",
                    "--no-cache",
                ]
            )
            tl = json.loads((out / "DF Test.otio").read_text(encoding="utf-8"))
            self.assertAlmostEqual(tl["global_start_time"]["rate"], 30000 / 1001, places=4)
            self.assertEqual(tl["global_start_time"]["value"], 107892.0)
            v_clip = tl["tracks"]["children"][0]["children"][1]
            self.assertEqual(v_clip["source_range"]["start_time"]["value"], 107892.0 + 30.0)

            xml_root = ET.fromstring((out / "DF Test.fcpxml").read_text(encoding="utf-8"))  # nosec B314
            seq = xml_root.find(".//sequence")
            self.assertEqual(seq.attrib["tcFormat"], "DF")
            # 107892 / (30000/1001) = 107999892 / 30000 = 8999991/2500s
            self.assertEqual(seq.attrib["tcStart"], "8999991/2500s")

            nu = json.loads((out / "DF Test not-used.otio").read_text(encoding="utf-8"))
            nu_markers = nu["tracks"]["markers"]
            mk_frames = [m["marked_range"]["start_time"]["value"] for m in nu_markers]
            self.assertEqual(len(mk_frames), len(set(mk_frames)))
            # Review B6: separate not-used omits "Not used" marker so Line 2 starts unshifted at frame 0
            self.assertFalse(any(m["name"] == "Not used" for m in nu_markers))
            line_mk = next(m for m in nu_markers if m["name"].startswith("Line 2"))
            self.assertEqual(line_mk["marked_range"]["start_time"]["value"], 0.0)
            v_dur = sum(c["source_range"]["duration"]["value"] for c in nu["tracks"]["children"][0]["children"])
            self.assertEqual(line_mk["marked_range"]["duration"]["value"], v_dur)

            # Review #7: separate mode with no outtakes must NOT delete stale not-used without --overwrite
            stale_nu = out / "NoOut not-used.otio"
            stale_nu.write_text("KEEP", encoding="utf-8")
            plan_vo = root / "plan_vo.json"
            plan_vo.write_text(
                json.dumps({"takes": [{"line": 1, "clip": "VO", "start": 0.5, "end": 1.5, "text": "Intro."}]}),
                encoding="utf-8",
            )
            ai_rough_cut.main(
                [
                    str(plan_vo),
                    "--transcript", str(tr_dir / "VO.json"),
                    "--media", str(media),
                    "--name", "NoOut",
                    "--out", str(out),
                    "--separate-not-used",
                    "--no-tight-cut",
                ]
            )
            self.assertTrue(stale_nu.exists())

    def test_cli_cp1252_stdout_with_non_ascii_name_and_cleanup_warning_exit_zero(self):
        """Review #15 & B5: cp1252 redirected stdout with non-ASCII name and stale cleanup warning exit 0."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            media, tr_dir, out = root / "media", root / "tr", root / "out"
            media.mkdir()
            tr_dir.mkdir()
            out.mkdir()
            clip = media / "café_✓.mov"
            make_test_clip(clip, duration=3.0, fps="25", tone_ranges=((0.5, 1.5),))
            (tr_dir / "café_✓.json").write_text(
                json.dumps({"segments": [{"start": 0.5, "end": 1.5, "words": [{"word": "Hi.", "start": 0.5, "end": 1.4}]}]}),
                encoding="utf-8",
            )
            plan = root / "plan.json"
            plan.write_text(
                json.dumps({"takes": [{"line": 1, "clip": "café_✓", "start": 0.5, "end": 1.5, "text": "Hi."}]}),
                encoding="utf-8",
            )
            out_buf = io.BytesIO()
            err_buf = io.StringIO()
            cp_stdout = io.TextIOWrapper(out_buf, encoding="cp1252", errors="strict")
            real_atomic = ai_rough_cut.atomic_write

            def warn_atomic(files, stale):
                real_atomic(files, stale)
                return ["Could not remove stale demo.otio (locked)"]

            with (
                mock.patch.object(sys, "stdout", cp_stdout),
                mock.patch.object(sys, "stderr", err_buf),
                mock.patch.object(ai_rough_cut, "atomic_write", side_effect=warn_atomic),
            ):
                ai_rough_cut.main(
                    [
                        str(plan),
                        "--transcript", str(tr_dir),
                        "--media", str(media),
                        "--name", "Café ✓ Cut",
                        "--out", str(out),
                        "--no-tight-cut",
                    ]
                )
            cp_stdout.flush()
            stdout_txt = out_buf.getvalue().decode("cp1252")
            self.assertIn("Written:", stdout_txt)
            self.assertIn("Warning: Could not remove stale demo.otio", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
