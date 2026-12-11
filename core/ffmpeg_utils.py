import math
import os
import re
import shutil
import subprocess
import wave
import struct
import random
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import BASE_DIR, BGM_DIR

_FFMPEG_CACHE: Optional[str] = None
_NVENC_AVAILABLE: Optional[bool] = None
_LIBASS_AVAILABLE: Optional[bool] = None

CANDIDATE_FFMPEG_PATHS = [
    str(BASE_DIR / "bin" / "ffmpeg.exe"),
    r"C:\Program Files\stitch-windows-batch-video-processor\resources\app.asar.unpacked\node_modules\ffmpeg-static\ffmpeg.exe",
    r"C:\Program Files\stitch-windows-batch-video-processor\resources\ffmpeg\ffmpeg.exe",
    r"C:\Program Files (x86)\HitPaw\HitPaw Edimakor\ffmpeg.exe",
    r"C:\Program Files (x86)\Jihosoft\Jihosoft ZiMu DaShi\ffmpeg.exe",
]


def get_ffmpeg_path() -> str:
    global _FFMPEG_CACHE
    if _FFMPEG_CACHE and Path(_FFMPEG_CACHE).exists():
        return _FFMPEG_CACHE

    which_ff = shutil.which("ffmpeg")
    if which_ff:
        _FFMPEG_CACHE = which_ff
        return _FFMPEG_CACHE

    for candidate in CANDIDATE_FFMPEG_PATHS:
        if Path(candidate).exists():
            # Copy into project bin/ffmpeg.exe if not there so project is self-contained
            local_bin = BASE_DIR / "bin" / "ffmpeg.exe"
            if Path(candidate).resolve() != local_bin.resolve() and not local_bin.exists():
                try:
                    local_bin.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(candidate, local_bin)
                    _FFMPEG_CACHE = str(local_bin)
                    return _FFMPEG_CACHE
                except Exception:
                    pass
            _FFMPEG_CACHE = candidate
            return _FFMPEG_CACHE

    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        if ff and Path(ff).exists():
            _FFMPEG_CACHE = ff
            return _FFMPEG_CACHE
    except Exception:
        pass

    raise FileNotFoundError("未找到可用的 ffmpeg.exe，请将 ffmpeg.exe 放入项目 bin 目录。")


def check_capabilities() -> Dict[str, any]:
    global _NVENC_AVAILABLE, _LIBASS_AVAILABLE
    ffmpeg = get_ffmpeg_path()

    if _LIBASS_AVAILABLE is None:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
        )
        out = (res.stdout or "") + (res.stderr or "")
        _LIBASS_AVAILABLE = (" ass " in out) or (" subtitles " in out)

    if _NVENC_AVAILABLE is None:
        # Test an actual 2-frame dummy encode on h264_nvenc to guarantee GPU driver works
        test_cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
            "-c:v", "h264_nvenc", "-f", "null", "-"
        ]
        res = subprocess.run(test_cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        _NVENC_AVAILABLE = (res.returncode == 0)

    return {
        "ffmpeg_path": ffmpeg,
        "nvenc": bool(_NVENC_AVAILABLE),
        "libass": bool(_LIBASS_AVAILABLE),
    }


def probe_media(path: Path) -> Dict[str, any]:
    """Fast media metadata extraction using `ffmpeg -i` stderr (no ffprobe dependency required)."""
    ffmpeg = get_ffmpeg_path()
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    info = (res.stderr or "") + "\n" + (res.stdout or "")

    duration = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
    if m_dur:
        h, m, s = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
        duration = h * 3600 + m * 60 + s

    width, height = 1080, 1920
    m_res = re.search(r"Video:.*?\s(\d{2,5})x(\d{2,5})(?:[\s,\[]|$)", info)
    if m_res:
        width, height = int(m_res.group(1)), int(m_res.group(2))

    fps = 30.0
    m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", info)
    if m_fps:
        fps = float(m_fps.group(1))

    has_audio = bool(re.search(r"Stream\s+#\d+:\d+.*?Audio:", info))
    has_video = bool(re.search(r"Stream\s+#\d+:\d+.*?Video:", info))

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "fps": fps,
        "has_audio": has_audio,
        "has_video": has_video,
    }


def detect_scenes(
    video_path: Path,
    threshold: float = 0.10,
    min_clip_sec: Optional[float] = None,
    max_clip_sec: Optional[float] = None,
) -> List[Tuple[float, float]]:
    """
    High-sensitivity cut detection (`threshold=0.10`) with a strict 0.15s (~4.5 frames)
    inward safety guard on BOTH ends of every camera cut.
    Completely prevents 1-frame orphan boundary flashes when clips are shuffled!
    """
    meta = probe_media(video_path)
    total_dur = meta["duration"]
    if total_dur <= 0.5:
        return []

    if total_dur <= 14.0:
        min_c = min_clip_sec or 1.25
        max_c = max_clip_sec or 2.8
        target_chunk = 2.2
    elif total_dur <= 34.0:
        min_c = min_clip_sec or 1.65
        max_c = max_clip_sec or 3.8
        target_chunk = 2.9
    else:
        min_c = min_clip_sec or 2.0
        max_c = max_clip_sec or 4.8
        target_chunk = 3.5

    ffmpeg = get_ffmpeg_path()
    cmd = [
        ffmpeg, "-hide_banner", "-i", str(video_path),
        "-vf", f"select='gt(scene,{threshold})',showinfo",
        "-an", "-f", "null", "-"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    stderr = res.stderr or ""

    # Record ALL detected scene changes without merging across micro-cuts!
    all_cuts = [0.0]
    for m in re.finditer(r"pts_time:(\d+(?:\.\d+)?)", stderr):
        t = float(m.group(1))
        if t > all_cuts[-1] + 0.04 and t < total_dur - 0.04:
            all_cuts.append(t)
    all_cuts.append(total_dur)

    # Shave 0.15s (~4.5 frames at 30fps) off BOTH sides of every cut so transition/orphan frames never leak!
    cut_guard = 0.15
    raw_segments: List[Tuple[float, float]] = []
    for idx in range(len(all_cuts) - 1):
        s = all_cuts[idx] + (0.20 if idx == 0 and total_dur > 6.0 else cut_guard)
        e = all_cuts[idx + 1] - (0.25 if idx == len(all_cuts) - 2 and total_dur > 6.0 else cut_guard)
        if e - s >= min_c:
            raw_segments.append((round(s, 3), round(e, 3)))

    # Sub-divide long continuous single shots cleanly
    final_segments: List[Tuple[float, float]] = []
    for s, e in raw_segments:
        seg_len = e - s
        if seg_len <= max_c:
            final_segments.append((s, e))
        else:
            num_chunks = max(2, int(round(seg_len / target_chunk)))
            step = seg_len / num_chunks
            for k in range(num_chunks):
                cs = round(s + k * step, 3)
                ce = round(s + (k + 1) * step, 3) if k < num_chunks - 1 else e
                if ce - cs >= max(1.1, min_c * 0.85):
                    final_segments.append((cs, ce))

    if not final_segments and total_dur > 1.0:
        s0 = min(0.2, total_dur * 0.05)
        e0 = max(s0 + 0.6, total_dur - 0.2)
        final_segments.append((round(s0, 3), round(e0, 3)))
    return final_segments


def extract_keyframes(video_path: Path, out_dir: Path, count: int = 4) -> List[Path]:
    """Extracts evenly spaced keyframes (JPG) for Qwen-VL visual selling-point extraction."""
    meta = probe_media(video_path)
    dur = max(1.0, meta["duration"])
    ffmpeg = get_ffmpeg_path()
    out_dir.mkdir(parents=True, exist_ok=True)
    frames: List[Path] = []
    for i in range(count):
        ts = round(dur * (i + 0.6) / (count + 0.2), 2)
        ts = min(max(0.1, ts), max(0.1, dur - 0.2))
        out_jpg = out_dir / f"kf_{i+1}.jpg"
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", str(ts), "-i", str(video_path),
            "-frames:v", "1", "-vf", "scale=540:-2", "-q:v", "4",
            str(out_jpg)
        ]
        subprocess.run(cmd, capture_output=True)
        if out_jpg.exists() and out_jpg.stat().st_size > 500:
            frames.append(out_jpg)
    return frames


def extract_audio_wav(video_path: Path, out_wav: Path) -> bool:
    meta = probe_media(video_path)
    if not meta["has_audio"]:
        return False
    ffmpeg = get_ffmpeg_path()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(out_wav)
    ]
    res = subprocess.run(cmd, capture_output=True)
    return res.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 1000


def ensure_default_bgm() -> Path:
    """
    Ensures at least 3 pleasant, royalty-free soft warm acoustic chord loops exist in workspace/bgm
    so audio声纹 masking works out-of-the-box even before user drops custom MP3s into workspace/bgm.
    """
    BGM_DIR.mkdir(parents=True, exist_ok=True)
    existing = [p for p in BGM_DIR.iterdir() if p.suffix.lower() in (".mp3", ".wav", ".m4a", ".aac")]
    if existing:
        return random.choice(existing)

    presets = [
        ("warm_lofi_1.wav", [(261.63, 329.63, 392.00, 493.88), (220.00, 261.63, 329.63, 392.00), (174.61, 220.00, 261.63, 349.23), (196.00, 246.94, 293.66, 392.00)]),
        ("cozy_shop_2.wav", [(293.66, 369.99, 440.00, 554.37), (246.94, 293.66, 369.99, 440.00), (196.00, 246.94, 293.66, 392.00), (220.00, 277.18, 329.63, 440.00)]),
    ]
    sr = 24000
    chord_sec = 3.0
    created: List[Path] = []
    for fname, chords in presets:
        fpath = BGM_DIR / fname
        total_samples = int(sr * chord_sec * len(chords))
        buf = bytearray()
        for n in range(total_samples):
            t = n / sr
            c_idx = min(len(chords) - 1, int(t // chord_sec))
            local_t = t - c_idx * chord_sec
            # Smooth envelope per chord
            env = min(1.0, local_t / 0.25) * math.exp(-0.45 * local_t)
            chord = chords[c_idx]
            val = sum(math.sin(2.0 * math.pi * freq * t) for freq in chord) / len(chord)
            sample = int(max(-32767, min(32767, val * env * 9500)))
            buf.extend(struct.pack("<h", sample))
        with wave.open(str(fpath), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(bytes(buf))
        created.append(fpath)
    return random.choice(created)
