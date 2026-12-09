"""Exact framerate, SMPTE timecode (including drop-frame), time parsing, and safe filenames.

Pure Python 3.9+ standard library. All arithmetic uses exact rational Fractions so frame
boundaries and NTSC framerates (23.976, 29.97, 59.94) never accumulate floating-point drift.
"""

from __future__ import annotations

import math
import re
from fractions import Fraction

NTSC = {n: Fraction(n * 1000, 1001) for n in (24, 30, 48, 60, 120)}
DF_FPS = (NTSC[30], NTSC[60])  # SMPTE drop-frame is only defined for 29.97 and 59.94 fps
WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class InputError(Exception):
    """Invalid input or unrecoverable I/O precondition; nothing has been written."""


def parse_fps(value, label: str = "--fps") -> Fraction:
    """Parse '25', 25.0, '29.97', or '30000/1001' into an exact Fraction.

    Common decimal NTSC approximations (23.976, 29.97, 47.952, 59.94, 119.88) are snapped
    to their exact 1000/1001 rational values.
    """
    if isinstance(value, bool) or value is None:
        raise InputError(f"{label}: invalid framerate ({value!r})")
    try:
        fps = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        raise InputError(f"{label}: invalid framerate ({value!r})") from None
    if not 1 <= fps <= 240:
        raise InputError(f"{label}: framerate {float(fps):g} is outside the supported range (1–240)")
    nominal = round(float(fps) * 1.001)
    if fps.denominator != 1 and nominal in NTSC and abs(float(fps) * 1.001 - nominal) < 0.005:
        fps = NTSC[nominal]
    return fps


def tc_to_frames(text: str, fps: Fraction) -> int:
    """Convert SMPTE timecode 'HH:MM:SS:FF' (or ';' for drop-frame) into an integer frame count.

    Raises ValueError for malformed timecodes, invalid drop-frame skipped frame numbers, or
    drop-frame used on a non-drop framerate.
    """
    match = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2})([:;])(\d{1,3})", str(text).strip())
    nominal = round(fps)
    if not match or int(match[2]) > 59 or int(match[3]) > 59 or int(match[5]) >= nominal:
        raise ValueError(f"{text!r}: not a valid timecode at {float(fps):g} fps")
    hours, minutes, seconds, sep, frame = (
        int(match[1]),
        int(match[2]),
        int(match[3]),
        match[4],
        int(match[5]),
    )
    total = ((hours * 60 + minutes) * 60 + seconds) * nominal + frame
    if sep == ";":
        if fps not in DF_FPS:
            raise ValueError(f"{text!r}: drop-frame (;) is only valid at 29.97 or 59.94 fps")
        drop = nominal // 15
        total_minutes = hours * 60 + minutes
        if seconds == 0 and minutes % 10 != 0 and frame < drop:
            raise ValueError(f"{text!r}: skipped drop-frame number does not exist")
        total -= drop * (total_minutes - total_minutes // 10)
    return total


def frames_to_tc(frame: int, fps: Fraction, drop_frame: bool = False) -> str:
    """Convert an integer frame count into 'HH:MM:SS:FF' (or 'HH:MM:SS;FF' for drop-frame)."""
    nominal = round(fps)
    f = max(0, int(frame))
    df = bool(drop_frame and fps in DF_FPS)
    if df:
        drop = nominal // 15
        ten_min_frames = nominal * 600 - drop * 9
        one_min_frames = nominal * 60 - drop
        tens, rem = divmod(f, ten_min_frames)
        f += drop * 9 * tens + (drop * ((rem - drop) // one_min_frames) if rem > drop else 0)
    secs, fr = divmod(f, nominal)
    return f"{secs // 3600:02d}:{secs // 60 % 60:02d}:{secs % 60:02d}{';' if df else ':'}{fr:02d}"


def parse_time(value, fps: Fraction) -> tuple[Fraction, bool]:
    """Parse a takeplan timestamp into (seconds_as_Fraction, is_smpte_timecode).

    Accepts:
      - SMPTE timecode 'HH:MM:SS:FF' or 'HH:MM:SS;FF' (interpreted at `fps`, relative to media start TC)
      - Numeric seconds (int/float) or string seconds / '[HH:]MM:SS.mmm' (from start of media file)
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid time: {value!r}")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"invalid time: {value!r}")
        return Fraction(str(value)), False
    text = str(value).strip()
    if text.count(":") == 3 or ";" in text:
        return Fraction(tc_to_frames(text, fps)) / fps, True
    match = re.fullmatch(r"(?:(?:(\d+):)?(\d{1,2}):)?(\d+(?:\.\d+)?)", text)
    if not match or (match[2] and float(match[3]) >= 60) or (match[1] and int(match[2]) >= 60):
        raise ValueError(f"unrecognized time format: {text!r}")
    hours = int(match[1] or 0)
    minutes = int(match[2] or 0)
    seconds = Fraction(match[3])
    return hours * 3600 + minutes * 60 + seconds, False


def safe_filename(name: str, fallback: str = "Rough Cut") -> str:
    """Sanitize a timeline name into a filename safe on macOS, Windows, and Linux (<= 180 bytes)."""
    cleaned = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', "-", str(name)).strip(" .")
    if cleaned.split(".")[0].rstrip(" ").upper() in WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    trimmed = cleaned.encode("utf-8")[:180].decode("utf-8", "ignore").rstrip(" .")
    return trimmed or fallback


def md_cell(text) -> str:
    """Format arbitrary text for a single-line Markdown table cell."""
    return re.sub(r"\s+", " ", str(text)).replace("|", "/").strip()


def seconds_to_frames(seconds: float, fps: Fraction, minimum: int = 0) -> int:
    """Scale a duration in seconds to integer timeline frames."""
    return max(minimum, round(seconds * float(fps)))
