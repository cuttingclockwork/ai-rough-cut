"""Transcript parsing, word normalization, utterance segmentation, and fluency classification.

Supports both WhisperX JSON (one file per clip, seconds from file start) and DaVinci Resolve
transcript export JSON (list of clip dicts with SMPTE word timestamps).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from difflib import SequenceMatcher
from fractions import Fraction
from pathlib import Path
from typing import Any

from .timecode import InputError, parse_fps, tc_to_frames

VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".mxf", ".mkv", ".avi", ".mts")
AUDIO_EXTS = (".wav", ".aif", ".aiff", ".mp3", ".m4a", ".aac", ".flac")
MEDIA_EXTS = VIDEO_EXTS + AUDIO_EXTS

EMPTY_WORDS = {"(...)", "(no audio)", ""}
WRAP_CHARS = "\"'“”‘’()[]"
FILLERS = {"uh", "um", "uhm", "umm", "er", "erm", "ehm", "hmm", "mm", "ah"}

SPLIT_PAUSE_SEC = Fraction(4, 5)   # 0.8 s silence starts a new utterance
MAX_PAUSE_SEC = Fraction(6, 5)     # > 1.2 s mid-utterance pause gets flagged (still usable)
MAX_WORD_SEC = Fraction(1)         # > 1.0 s single word usually has attached leading/trailing silence
MIN_SIMILAR = 0.6                  # SequenceMatcher word ratio to count as the same sentence
MIN_COVERAGE = 0.8                 # Minimum ordered share of planned words present in transcript


def clip_stem(name: Any) -> str:
    """Strip known media / .json extensions without damaging dots in timestamps ('at 13.22.41')."""
    text = str(name or "").strip()
    if not text:
        return ""
    path = Path(text)
    while path.suffix.lower() in (*MEDIA_EXTS, ".json") and path.stem:
        path = path.with_suffix("")
    return path.name


def strip_wrap(word: str) -> str:
    """Remove surrounding quotes and brackets: 'over.\"' -> 'over.'."""
    return str(word).strip().strip(WRAP_CHARS)


def ends_sentence(word: str) -> bool:
    """Return True when a word ends a sentence (. ? ! or ellipsis), ignoring outer quotes/brackets."""
    return strip_wrap(word).endswith((".", "?", "!", "…"))


def normalize_words(text: str) -> list[str]:
    """Normalize text into comparable lowercase word tokens (hyphens/slashes split words)."""
    lowered = str(text).lower().replace("’", "'").replace("‘", "'")
    spaced = re.sub(r"[\s\-‐‑–—/]+", " ", lowered)
    cleaned = re.sub(r"[^\w' ]", "", spaced)
    return [tok for tok in (w.strip("'") for w in cleaned.split()) if tok]


def word_tokens(words: Sequence[tuple[Fraction, Fraction, str]]) -> list[str]:
    """Flatten [(start, end, text), ...] into normalized tokens."""
    return [tok for _, _, text in words for tok in normalize_words(text)]


def similarity(text_a: str, text_b: str) -> float:
    """Return word-level SequenceMatcher ratio in [0.0, 1.0], or 0.0 if either side has no words."""
    tokens_a, tokens_b = normalize_words(text_a), normalize_words(text_b)
    if not tokens_a or not tokens_b:
        return 0.0
    matcher = SequenceMatcher(None, tokens_a, tokens_b, autojunk=False)
    return matcher.ratio()


def token_similarity(tokens_a: Sequence[str], tokens_b: Sequence[str]) -> float:
    """Fast token-list similarity returning 0.0 if empty."""
    if not tokens_a or not tokens_b:
        return 0.0
    matcher = SequenceMatcher(None, tokens_a, tokens_b, autojunk=False)
    if matcher.real_quick_ratio() < MIN_SIMILAR or matcher.quick_ratio() < MIN_SIMILAR:
        return 0.0
    return matcher.ratio()


def coverage(planned_text: str, spoken_text: str) -> float:
    """Share of normalized planned words that appear in order inside spoken_text."""
    planned = normalize_words(planned_text)
    if not planned:
        return 1.0
    matcher = SequenceMatcher(None, planned, normalize_words(spoken_text), autojunk=False)
    return sum(block.size for block in matcher.get_matching_blocks()) / len(planned)


def spoken_in_range(
    words: Sequence[tuple[Fraction, Fraction, str]],
    start_sec: Fraction,
    end_sec: Fraction,
) -> str:
    """Join words whose midpoint falls inside [start_sec, end_sec)."""
    return " ".join(w[2] for w in words if start_sec <= (w[0] + w[1]) / 2 < end_sec)


def bound_utterance(
    seg: Sequence[tuple[Fraction, Fraction, str]],
    max_word_sec: Fraction = MAX_WORD_SEC,
) -> tuple[Fraction, Fraction]:
    """Return (start_sec, end_sec) of a word sequence, capping bloated boundary silence.

    WhisperX and Resolve occasionally attach > 1 s of leading or trailing silence to the first
    or last word. Single-word segments stay intact because we cannot tell which side holds silence.
    """
    if len(seg) < 2:
        return seg[0][0], seg[0][1]
    start = max(seg[0][0], seg[0][1] - max_word_sec)
    end = min(seg[-1][1], seg[-1][0] + max_word_sec)
    return (start, end) if start <= end else (seg[0][0], seg[-1][1])


def split_utterances(
    words: Sequence[tuple[Fraction, Fraction, str]],
    split_pause: Fraction = SPLIT_PAUSE_SEC,
) -> list[list[tuple[Fraction, Fraction, str]]]:
    """Split sorted clip words into utterances on sentence punctuation or > split_pause silence."""
    result: list[list[tuple[Fraction, Fraction, str]]] = []
    current: list[tuple[Fraction, Fraction, str]] = []
    for word in words:
        if current and word[0] - current[-1][1] > split_pause:
            result.append(current)
            current = []
        current.append(word)
        if ends_sentence(word[2]):
            result.append(current)
            current = []
    if current:
        result.append(current)
    return result


def classify_fluency(
    seg: Sequence[tuple[Fraction, Fraction, str]],
    check_end: bool = True,
    max_pause: Fraction = MAX_PAUSE_SEC,
) -> tuple[bool, str]:
    """Classify an utterance as fluent or unusable.

    Returns:
      (True, "")                -> fluent take
      (True, "mid-line pause")  -> usable take with a cuttable internal pause
      (False, reason)           -> unusable (too short, filler, repetition, incomplete, fragment)
    """
    toks = word_tokens(seg)
    if len(toks) < 3:
        return False, "too short"
    if any(tok in FILLERS for tok in toks):
        return False, "filler word"
    for span in (1, 2, 3, 4):
        for i in range(len(toks) - 2 * span + 1):
            if toks[i : i + span] == toks[i + span : i + 2 * span] and not (
                span == 1 and toks[i] in {"that", "had"}
            ):
                phrase = " ".join(toks[i : i + span])
                return False, f'repetition ("{phrase}")'
    first_word, last_word = strip_wrap(seg[0][2]), strip_wrap(seg[-1][2])
    if check_end and (not last_word.endswith((".", "?", "!")) or last_word.endswith(("...", "…"))):
        return False, "incomplete sentence"
    if check_end and first_word[:1].islower():
        return False, "starts mid-sentence (restart fragment)"
    if any(seg[i + 1][0] - seg[i][1] > max_pause for i in range(len(seg) - 1)):
        return True, "mid-line pause (cuttable)"
    return True, ""


def _parse_words(
    segments: Sequence[Any],
    convert_time: Callable[[Any], Fraction],
    source_name: str,
) -> list[tuple[Fraction, Fraction, str]]:
    """Extract sorted [(start_sec, end_sec, text)] from transcript segments.

    WhisperX sometimes emits numbers/symbols without timestamps. The first timeless word in a
    segment inherits its segment start; later timeless words inherit the previous word's end.
    """
    words: list[tuple[Fraction, Fraction, str]] = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        in_segment = False
        for item in seg.get("words") or []:
            if not isinstance(item, dict):
                continue
            text = str(item.get("word", item.get("text", "")) or "").strip()
            if text.lower() in EMPTY_WORDS:
                continue
            try:
                start = convert_time(item["start"])
                end = convert_time(item["end"])
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                try:
                    start = end = words[-1][1] if in_segment else convert_time(seg["start"])
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    if not words:
                        continue
                    start = end = words[-1][1]
            if end < start:
                raise ValueError(f"{source_name}: word {text!r} ends before it starts")
            words.append((start, end, text))
            in_segment = True
    return sorted(words, key=lambda w: (w[0], w[1]))


def _parse_transcript_payload(data: Any, filename: str) -> dict[str, dict[str, Any]]:
    """Parse one JSON object/list into {clip_stem: {"words", "path", "start_tc"}}."""
    if isinstance(data, dict) and isinstance(data.get("segments"), list):
        return {
            clip_stem(filename): {
                "words": _parse_words(data["segments"], lambda t: Fraction(str(t)), filename),
                "path": None,
                "start_tc": None,
            }
        }
    if isinstance(data, list) and data and all(isinstance(c, dict) and "transcription" in c for c in data):
        parsed: dict[str, dict[str, Any]] = {}
        for clip in data:
            name = clip.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("clip entry missing name")
            cfps = parse_fps(clip.get("fps") or 25, f"{filename} ({name})")
            base = tc_to_frames(clip.get("start_tc") or "00:00:00:00", cfps)
            segments = (clip.get("transcription") or {}).get("segments") or []

            def _to_sec(val: Any, f: Fraction = cfps, b: int = base) -> Fraction:
                return Fraction(tc_to_frames(val, f) - b) / f

            parsed[clip_stem(name)] = {
                "words": _parse_words(segments, _to_sec, filename),
                "path": clip.get("path"),
                "start_tc": clip.get("start_tc"),
            }
        return parsed
    raise ValueError("unsupported transcript JSON structure")


def load_transcripts(
    paths: Sequence[str | Path],
    takeplan_path: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Load WhisperX JSON or Resolve transcript export files from files and/or directories.

    Non-transcript JSON files inside a directory (such as a takeplan or click log) are skipped
    with a note. Explicitly passed files that cannot be parsed raise InputError.
    """
    candidates: list[tuple[Path, bool]] = []
    resolved_plan = takeplan_path.resolve() if takeplan_path else None
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            for child in sorted(path.glob("*.json")):
                if child.name.startswith("."):
                    continue
                if resolved_plan and child.resolve() == resolved_plan:
                    continue
                candidates.append((child, True))
        elif path.is_file():
            candidates.append((path, False))
        else:
            raise InputError(f"--transcript {path}: file or directory does not exist")

    transcripts: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    for path, from_dir in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            loaded = _parse_transcript_payload(payload, path.name)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, InputError) as exc:
            if not from_dir:
                raise InputError(f"{path.name}: not a readable transcript ({exc})") from None
            notes.append(f"Skipped {path.name} in transcript folder: not a WhisperX or Resolve transcript JSON")
            continue
        for name in loaded:
            if name in transcripts:
                notes.append(f"{name}: found in multiple transcript files; keeping the last one ({path.name})")
        transcripts.update(loaded)

    if not transcripts:
        joined = ", ".join(str(p) for p in paths)
        raise InputError(f"No readable transcripts found in {joined}")
    return transcripts, notes
