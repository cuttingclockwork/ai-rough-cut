"""Media inspection (ffprobe) and waveform speech detection (ffmpeg) with atomic caching.

Never modifies source files. All subprocess calls use argument lists (never shell=True),
resolved absolute file paths, explicit UTF-8 decoding, and timeouts.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from .takes import MEDIA_EXTS
from .timecode import InputError, parse_fps

SAMPLE_RATE = 48000
SUBFRAME_HZ = 100  # 10 ms exact grid (480 samples @ 48 kHz) for non-integer framerates (NTSC)
SUBFRAME_SAMPLES = SAMPLE_RATE // SUBFRAME_HZ
CACHE_SCHEMA = "rms48k-hp80-v1"

SPEECH_ABOVE_FLOOR_DB = 12.0
BELOW_PEAK_DB = 30.0
SILENT_DB = -100.0
SILENCE_DBFS = -40.0       # Pause norm: silence threshold in the mix
REF_MIX_LUFS = -16.0       # Pause norm: reference clip loudness in the mix
DIGITAL_SILENCE_LUFS = -60.0

TIMEOUT_PROBE = 120
TIMEOUT_MEASURE = 1800


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _find_tool(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise InputError(
            f"{name} was not found on PATH. Install FFmpeg (https://ffmpeg.org) and try again."
        )
    return exe


def _run_tool(cmd: Sequence[str], timeout: int, context: str) -> subprocess.CompletedProcess:
    exe = _find_tool(cmd[0])
    try:
        return subprocess.run(  # nosec B603
            [exe, *cmd[1:]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise InputError(
            f"{cmd[0]} timed out after {timeout} s while reading {context}. Check drive availability."
        ) from None
    except OSError as exc:
        raise InputError(f"Could not run {cmd[0]} on {context} ({exc})") from None


def probe_media(path: Path) -> dict[str, Any]:
    """Run ffprobe on a media file and return normalized stream and timecode metadata."""
    resolved = path.resolve()
    result = _run_tool(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(resolved),
        ],
        TIMEOUT_PROBE,
        path.name,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()[:300]
        raise InputError(f"ffprobe could not read {path.name}: {detail or 'unknown error'}")
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise InputError(f"ffprobe returned unreadable JSON for {path.name} ({exc})") from None
    if not isinstance(data, dict):
        raise InputError(f"ffprobe returned unexpected data for {path.name}")

    streams = [s for s in data.get("streams") or [] if isinstance(s, dict)]
    video = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    fps: Fraction | None = None
    for key in ("r_frame_rate", "avg_frame_rate") if video else ():
        try:
            fps = parse_fps(video[key], f"{path.name} {key}")
            break
        except (KeyError, InputError):
            continue
    if not video and not audio_streams:
        raise InputError(f"{path.name}: no usable video or audio stream found")

    duration: Fraction | None = None
    for source in (data.get("format") or {}, video or {}, *(audio_streams[:1])):
        try:
            cand = Fraction(str(source["duration"]))
        except (KeyError, ValueError, ZeroDivisionError):
            continue
        if cand > 0:
            duration = cand
            break
    if not duration or duration <= 0:
        raise InputError(f"ffprobe reported no positive duration for {path.name}")

    tag_dicts = [
        (video or {}).get("tags") or {},
        (data.get("format") or {}).get("tags") or {},
        *(s.get("tags") or {} for s in streams),
    ]
    timecode = next(
        (
            val.strip()
            for tags in tag_dicts
            if isinstance(tags, dict)
            for key, val in tags.items()
            if str(key).lower() == "timecode" and isinstance(val, str) and val.strip()
        ),
        None,
    )
    a0 = audio_streams[0] if audio_streams else {}
    return {
        "fps": fps,
        "has_video_stream": bool(video),
        "duration": duration,
        "tc": timecode,
        "width": _int((video or {}).get("width")),
        "height": _int((video or {}).get("height")),
        "audio_streams": len(audio_streams),
        "audio_channels": [_int(a.get("channels")) or 2 for a in audio_streams],
        "channels": _int(a0.get("channels")) or 2,
        "sample_rate": _int(a0.get("sample_rate")) or SAMPLE_RATE,
    }


def find_media_file(
    stem_name: str,
    hint_path: str | None,
    media_dirs: Sequence[str | Path],
) -> Path | None:
    """Find the original source media file by transcript path or by stem inside media_dirs."""
    if hint_path:
        candidate = Path(hint_path)
        if candidate.is_file():
            return candidate
    for folder in media_dirs:
        base = Path(folder)
        for ext in MEDIA_EXTS:
            for candidate in (base / f"{stem_name}{ext}", base / f"{stem_name}{ext.upper()}"):
                if candidate.is_file():
                    return candidate
    return None


def default_cache_dir() -> Path:
    """Default per-user cache folder (avoids shared /tmp on multi-user systems)."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ai-rough-cut"
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "ai-rough-cut" / "Cache"
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "ai-rough-cut"


def _cache_path(cache_dir: Path, src: Path, tag: str, ext: str) -> Path | None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        st = src.stat()
    except OSError:
        return None
    digest = hashlib.sha1(  # nosec B324
        f"{src.resolve()}|{st.st_mtime_ns}|{st.st_size}|{tag}".encode(),
        usedforsecurity=False,
    ).hexdigest()[:10]
    safe_stem = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in src.stem)[:48] or "clip"
    return cache_dir / f"{safe_stem}-{digest}{ext}"


def _read_cache(path: Path, validator):
    try:
        return validator(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _write_cache(path: Path, text: str) -> None:
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _validate_float(text: str) -> float:
    val = float(text)
    if not math.isfinite(val):
        raise ValueError(val)
    return val


def _validate_levels(text: str) -> list[float]:
    data = json.loads(text)
    if not isinstance(data, list):
        raise TypeError("not a list")
    return [_validate_float(x) for x in data]


def _extract_rms_samples(src: Path, audio_stream: int, n_samples: int) -> list[float]:
    """Run ffmpeg astats at 48 kHz mono + 80 Hz highpass and return RMS dB per n_samples chunk."""
    af = (
        f"aresample={SAMPLE_RATE},"
        f"aformat=sample_rates={SAMPLE_RATE}:channel_layouts=mono,"
        f"highpass=f=80,"
        f"asetnsamples=n={n_samples}:p=0,"
        f"astats=metadata=1:reset=1,"
        f"ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-"
    )
    result = _run_tool(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(src.resolve()),
            "-map",
            f"0:a:{audio_stream - 1}",
            "-af",
            af,
            "-f",
            "null",
            "-",
        ],
        TIMEOUT_MEASURE,
        src.name,
    )
    if result.returncode != 0:
        raise InputError(f"ffmpeg could not measure audio waveform of {src.name}:\n{result.stderr[-600:]}")
    levels: list[float] = []
    for line in result.stdout.splitlines():
        if line.startswith("lavfi.astats.Overall.RMS_level="):
            try:
                value = float(line.split("=", 1)[1])
            except ValueError:
                value = SILENT_DB
            levels.append(round(max(SILENT_DB, value), 1) if math.isfinite(value) else SILENT_DB)
    return levels


def _resample_subframes_to_fps(sub_levels: Sequence[float], fps: Fraction) -> list[float]:
    """Map exact 10 ms RMS bins onto timeline frames with zero cumulative drift for NTSC fps."""
    if not sub_levels:
        return []
    total_sec = Fraction(len(sub_levels), SUBFRAME_HZ)
    total_frames = math.ceil(total_sec * fps)
    out: list[float] = []
    for frame_idx in range(total_frames):
        t0 = Fraction(frame_idx) / fps
        t1 = Fraction(frame_idx + 1) / fps
        i0 = max(0, min(len(sub_levels) - 1, math.floor(t0 * SUBFRAME_HZ)))
        i1 = max(i0 + 1, min(len(sub_levels), math.ceil(t1 * SUBFRAME_HZ)))
        # Energy-weighted RMS average across overlapping 10 ms bins
        power = sum(10.0 ** (db / 10.0) for db in sub_levels[i0:i1]) / (i1 - i0)
        db = 10.0 * math.log10(power) if power > 0 else SILENT_DB
        out.append(round(max(SILENT_DB, db), 1))
    return out


def measure_envelope(
    path: Path,
    fps: Fraction,
    audio_stream: int = 1,
    cache_dir: Path | None = None,
) -> list[float]:
    """Return per-timeline-frame RMS level in dB for the chosen 1-based audio stream.

    Uses exact integer sample framing when 48000 / fps is an integer (24, 25, 30, 50, 60 fps),
    and zero-drift 10 ms subframe resampling for fractional NTSC framerates (23.976, 29.97, 59.94).
    """
    src = Path(path)
    tag = f"{CACHE_SCHEMA}-env-a{audio_stream}-{fps.numerator}d{fps.denominator}"
    cache = _cache_path(cache_dir, src, tag, ".json") if cache_dir else None
    if cache is not None:
        cached = _read_cache(cache, _validate_levels)
        if cached is not None:
            return cached

    exact_ratio = Fraction(SAMPLE_RATE) / fps
    if exact_ratio.denominator == 1:
        levels = _extract_rms_samples(src, audio_stream, int(exact_ratio))
    else:
        sub = _extract_rms_samples(src, audio_stream, SUBFRAME_SAMPLES)
        levels = _resample_subframes_to_fps(sub, fps)

    if cache is not None:
        _write_cache(cache, json.dumps(levels))
    return levels


def measure_loudness(
    path: Path,
    audio_stream: int = 1,
    cache_dir: Path | None = None,
) -> float:
    """Measure integrated EBU R128 loudness (LUFS) of the chosen 1-based audio stream."""
    src = Path(path)
    tag = f"{CACHE_SCHEMA}-lufs-a{audio_stream}"
    cache = _cache_path(cache_dir, src, tag, ".lufs") if cache_dir else None
    if cache is not None:
        cached = _read_cache(cache, _validate_float)
        if cached is not None:
            return cached

    result = _run_tool(
        [
            "ffmpeg",
            "-nostats",
            "-i",
            str(src.resolve()),
            "-map",
            f"0:a:{audio_stream - 1}",
            "-af",
            "ebur128",
            "-f",
            "null",
            "-",
        ],
        TIMEOUT_MEASURE,
        src.name,
    )
    lines = [line for line in result.stderr.splitlines() if line.strip().startswith("I:") and "LUFS" in line]
    if result.returncode != 0 or not lines:
        raise InputError(f"ffmpeg could not measure loudness of {src.name}:\n{result.stderr[-600:]}")
    try:
        lufs = float(lines[-1].split()[1])
    except (IndexError, ValueError):
        raise InputError(f"ffmpeg returned unreadable loudness for {src.name}: {lines[-1].strip()}") from None
    lufs = lufs if math.isfinite(lufs) else -70.0
    if cache is not None:
        _write_cache(cache, str(lufs))
    return lufs


def speech_mask(
    levels: Sequence[float],
    threshold: float | None = None,
    dip_frames: int = 2,
) -> list[bool]:
    """Convert per-frame RMS levels into a speech boolean mask, bridging short dips (<= dip_frames)."""
    if not levels:
        return []
    if threshold is None:
        ordered = sorted(levels)
        floor = ordered[len(ordered) // 10]
        peak = ordered[len(ordered) * 95 // 100]
        threshold = max(floor + SPEECH_ABOVE_FLOOR_DB, peak - BELOW_PEAK_DB)
    raw = [db > threshold for db in levels]
    mask = list(raw)
    i = 0
    n = len(raw)
    while i < n:
        if not raw[i]:
            j = i
            while j < n and not raw[j]:
                j += 1
            if 0 < i and j < n and j - i <= dip_frames:
                for k in range(i, j):
                    mask[k] = True
            i = j
        else:
            i += 1
    return mask


def compute_threshold(lufs: float, silence_dbfs: float = SILENCE_DBFS, ref_lufs: float = REF_MIX_LUFS) -> float | None:
    """Compute the pause-norm speech threshold in dB, or None (use relative fallback) on digital silence."""
    if lufs <= DIGITAL_SILENCE_LUFS:
        return None
    return lufs + (silence_dbfs - ref_lufs)
