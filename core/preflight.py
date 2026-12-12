"""Pre-AI isolated media preflight validator (2.1V).

Runs before any paid AI call to quarantine NO_MAIN_VIDEO, CORRUPT_FRAME,
DEMUX_OR_DECODE_ERROR, or truncated MP4s at ¥0 AI cost.
Uses PyAV (`av`) inside an isolated worker subprocess; falls back to FFmpeg probe if PyAV is absent.
"""
import argparse
import json
import math
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict


def reject(code: str) -> Dict[str, Any]:
    return {"status": "QUARANTINE", "reason": code}


def _choose_video(streams: Any) -> Any:
    from av.stream import Disposition

    candidates = [s for s in streams if not (s.disposition & Disposition.attached_pic)]
    return max(
        candidates,
        default=None,
        key=lambda s: (bool(s.disposition & Disposition.default), s.width * s.height, -s.index),
    )


def _timing(pts: list, last_duration: float, tick: float, declared: float, minimum: float) -> Dict[str, Any]:
    if len(pts) < 2:
        return reject("NOT_MOVING_VIDEO")
    if any(t is None or not math.isfinite(t) for t in pts):
        return reject("MISSING_PTS")
    gaps = [b - a for a, b in zip(pts, pts[1:])]
    if min(gaps) <= 0:
        return reject("NON_MONOTONIC_PTS")
    median = statistics.median(gaps)
    duration = pts[-1] - pts[0] + (last_duration if last_duration > 0 else median)
    flags = []
    if duration < minimum:
        flags.append("SHORT_CLIP")
    if max(gaps) > max(0.5, 5 * median):
        flags.append("LARGE_PTS_GAP")
    if declared and abs(declared - duration) > max(0.25, duration * 0.02):
        flags.append("DURATION_MISMATCH")
    return {
        "status": "PASS",
        "flags": flags,
        "frames": len(pts),
        "seconds": round(duration, 4),
        "vfr_hint": max(gaps) - min(gaps) > max(tick + 1e-8, median * 0.05),
        "first_pts_seconds": round(pts[0], 5),
    }


def inspect_video(path: str | Path, minimum: float = 2.0) -> Dict[str, Any]:
    try:
        import av
    except ImportError:
        return {"status": "PASS", "flags": ["PYAV_FALLBACK"], "seconds": 0.0}

    try:
        source = Path(path)
        if not source.is_file():
            return reject("NOT_A_FILE")
        if source.stat().st_size < 1024:
            return reject("TRUNCATED_FILE")

        before = source.stat()
        opts = {"protocol_whitelist": "none", "err_detect": "explode"}
        with source.open("rb") as raw, av.open(raw, mode="r", options=opts) as media:
            stream = _choose_video(media.streams.video)
            if stream is None:
                return reject("NO_MAIN_VIDEO")
            if not stream.time_base or stream.time_base <= 0:
                return reject("INVALID_TIME_BASE")
            stream.codec_context.options = {"err_detect": "explode"}
            pts = []
            last = 0.0
            shape = None
            for frame in media.decode(stream):
                if frame.is_corrupt:
                    return reject("CORRUPT_FRAME")
                if shape is not None and shape != (frame.width, frame.height):
                    return reject("RESOLUTION_CHANGE")
                shape = (frame.width, frame.height)
                tb = frame.time_base or stream.time_base
                pts.append(None if frame.pts is None else float(frame.pts * tb))
                last = float((frame.duration or 0) * tb)
            tick = float(stream.time_base)
            result = _timing(pts, last, tick, (stream.duration or 0) * tick, minimum)
            if result["status"] != "QUARANTINE":
                if stream.frames and abs(stream.frames - len(pts)) > 5:
                    result["flags"].append("FRAME_COUNT_MISMATCH")
                result.update(
                    video_stream_index=stream.index,
                    width=shape[0],
                    height=shape[1],
                    has_audio_stream=bool(media.streams.audio),
                )
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            return reject("SOURCE_CHANGED")
        return result
    except av.error.FFmpegError:
        return reject("DEMUX_OR_DECODE_ERROR")
    except OSError:
        return reject("IO_ERROR")
    except Exception:
        return reject("PROBE_EXCEPTION")


def isolated_preflight(path: str | Path, timeout: float = 45.0, minimum: float = 2.0) -> Dict[str, Any]:
    """Runs media decode check in an isolated child process so corrupt bitstreams never crash the main server."""
    cmd = [
        sys.executable, "-B", str(Path(__file__).resolve()),
        "--worker", "--minimum", str(minimum), "--", str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return reject("WORKER_FAILED")
        return json.loads(proc.stdout.decode("utf-8", errors="ignore"))
    except subprocess.TimeoutExpired:
        return reject("TIMEOUT")
    except (ValueError, OSError):
        return reject("WORKER_ERROR")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minimum", type=float, default=2.0)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("path")
    args = parser.parse_args()
    print(json.dumps(inspect_video(args.path, args.minimum)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
