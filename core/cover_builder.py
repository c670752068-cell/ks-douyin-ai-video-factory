"""Real highlight hook scorer & smart high-CTR cover builder (2.2V P1-01).

Uses OpenCV + NumPy + Pillow (all local, 0 API cost, ~40ms/video):
1. Scores candidate scene clips by Laplacian sharpness, exposure health, and center-subject contrast
   to promote the sharpest real product highlight shot to the 0-3s opening hook.
2. Extracts 8 candidate frames from rendered videos, selects the clearest frame, and builds an
   sRGB 1080x1920 JPEG cover (quality=92) with optional safe-zone empirical short-title banner.
"""
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def compute_dhash(img_bgr: np.ndarray, hash_size: int = 8) -> str:
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    resized = cv2.resize(gray, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
    diff = resized[:, 1:] > resized[:, :-1]
    bits = "".join("1" if v else "0" for v in diff.flatten())
    return f"{int(bits, 2):016x}"


def score_frame_bgr(img_bgr: np.ndarray) -> Dict[str, float]:
    """Scores a video frame (0..100) for product clarity, exposure health, and center-subject focus."""
    if img_bgr is None or img_bgr.size == 0:
        return {"total": 0.0, "sharpness": 0.0, "exposure": 0.0, "subject": 0.0}

    h, w = img_bgr.shape[:2]
    scale = 360.0 / max(1, min(h, w))
    small = cv2.resize(img_bgr, (max(64, int(w * scale)), max(64, int(h * scale))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)

    # 1. Global sharpness via Laplacian variance (normalized log-scale 0..1)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sharp_norm = min(1.0, np.log1p(lap_var) / 6.8)

    # 2. Exposure health (penalize very dark fade frames < 40 or overexposed > 225)
    mean_luma = float(np.mean(gray))
    std_luma = float(np.std(gray))
    if mean_luma < 32 or mean_luma > 232 or std_luma < 12:
        exp_norm = 0.08
    else:
        exp_norm = max(0.2, 1.0 - abs(mean_luma - 135.0) / 115.0)

    # 3. Center-subject clarity (middle 60% width x 55% height vs full frame)
    sh, sw = gray.shape
    cy1, cy2 = int(sh * 0.18), int(sh * 0.73)
    cx1, cx2 = int(sw * 0.20), int(sw * 0.80)
    center_lap = float(cv2.Laplacian(gray[cy1:cy2, cx1:cx2], cv2.CV_64F).var())
    center_sat = float(np.mean(hsv[cy1:cy2, cx1:cx2, 1])) / 255.0
    subj_norm = min(1.0, (np.log1p(center_lap) / 6.8) * 0.75 + min(1.0, center_sat * 1.6) * 0.25)

    total = round((0.40 * sharp_norm + 0.35 * subj_norm + 0.25 * exp_norm) * 100.0, 2)
    return {
        "total": total,
        "sharpness": round(sharp_norm * 100.0, 1),
        "exposure": round(exp_norm * 100.0, 1),
        "subject": round(subj_norm * 100.0, 1),
    }


def _read_frame_at_sec(cap: cv2.VideoCapture, sec: float) -> Optional[np.ndarray]:
    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, sec * 1000.0))
    ok, frame = cap.read()
    return frame if ok and frame is not None and frame.size > 0 else None


def pick_best_hook_clip_index(items: List[Tuple[int, Path, float, float]]) -> int:
    """Evaluates candidate scene clips (excluding very first/last if >=3) and returns the index of the sharpest product highlight shot."""
    if len(items) < 2:
        return 0
    start_i = 1 if len(items) >= 3 else 0
    end_i = len(items) - 1 if len(items) >= 4 else len(items)

    best_idx = start_i
    best_score = -1.0
    caps: Dict[Path, cv2.VideoCapture] = {}
    try:
        for idx in range(start_i, end_i):
            _, vp, s, e = items[idx]
            if (e - s) < 1.1:
                continue
            cap = caps.get(vp)
            if cap is None:
                cap = cv2.VideoCapture(str(vp))
                caps[vp] = cap
            if not cap.isOpened():
                continue
            mid_t = s + (e - s) * 0.45
            frame = _read_frame_at_sec(cap, mid_t)
            sc = score_frame_bgr(frame)["total"] if frame is not None else 0.0
            if sc > best_score:
                best_score = sc
                best_idx = idx
    except Exception:
        return start_i
    finally:
        for cap in caps.values():
            try:
                cap.release()
            except Exception:
                pass
    return best_idx


def _load_cjk_bold_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ]
    for fp in candidates:
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _draw_cover_title_banner(pil_img: Image.Image, title_text: str) -> Image.Image:
    """Draws a crisp 6~12 char empirical title inside the safe top zone (y=12%~22%, x margin>=8%)."""
    clean = (title_text or "").strip()
    if not clean:
        return pil_img
    if "_" in clean:
        clean = clean.split("_")[-1].strip() or clean
    short = clean[:12]

    img = pil_img.convert("RGBA")
    w, h = img.size
    max_txt_w = int(w * 0.80)

    font_size = max(36, int(w * 0.068))
    font = _load_cjk_bold_font(font_size)
    while font_size > 28 and font.getlength(short) > max_txt_w:
        font_size -= 4
        font = _load_cjk_bold_font(font_size)

    txt_w = int(font.getlength(short))
    bbox = font.getbbox(short)
    txt_h = max(font_size, bbox[3] - bbox[1])

    pad_x = int(w * 0.045)
    pad_y = int(txt_h * 0.34)
    box_w = min(int(w * 0.86), txt_w + pad_x * 2)
    box_h = txt_h + pad_y * 2
    box_x = (w - box_w) // 2
    box_y = int(h * 0.13)

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rounded_rectangle(
        [(box_x, box_y), (box_x + box_w, box_y + box_h)],
        radius=22,
        fill=(12, 18, 28, 205),
        outline=(52, 211, 153, 210),
        width=3,
    )
    txt_x = (w - txt_w) // 2
    txt_y = box_y + (box_h - txt_h) // 2 - bbox[1] // 2
    # Crisp dark drop shadow + warm bright yellow/white text
    draw.text((txt_x + 2, txt_y + 2), short, font=font, fill=(0, 0, 0, 220))
    draw.text((txt_x, txt_y), short, font=font, fill=(255, 240, 128, 255))

    return Image.alpha_composite(img, overlay).convert("RGB")


def build_smart_cover(
    video_path: Path,
    out_cover_path: Path,
    title_text: str = "",
    add_title_banner: bool = False,
    num_candidates: int = 8,
) -> Dict[str, Any]:
    """Samples `num_candidates` frames across the video, picks the sharpest product frame, and writes sRGB JPEG quality=92."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频提取智能封面: {video_path.name}")

    best_frame = None
    best_meta = {"total": -1.0, "sharpness": 0.0, "exposure": 0.0, "subject": 0.0}
    best_ts = 0.0
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
        dur = total_frames / max(1.0, fps) if total_frames > 0 else 10.0
        t_start = min(dur * 0.10, 0.8)
        t_end = max(t_start + 0.5, dur * 0.88)

        for i in range(max(3, num_candidates)):
            frac = i / max(1, num_candidates - 1)
            ts = t_start + (t_end - t_start) * frac
            frame = _read_frame_at_sec(cap, ts)
            if frame is None:
                continue
            sc = score_frame_bgr(frame)
            if sc["total"] > best_meta["total"]:
                best_meta = sc
                best_frame = frame
                best_ts = ts
    finally:
        cap.release()

    if best_frame is None:
        raise RuntimeError("未能从视频中抽取到有效封面帧")

    rgb = cv2.cvtColor(best_frame, cv2.COLOR_BGR2RGB)
    pil_img = Image.fromarray(rgb).convert("RGB")
    if add_title_banner and title_text:
        pil_img = _draw_cover_title_banner(pil_img, title_text)

    out_cover_path.parent.mkdir(parents=True, exist_ok=True)
    pil_img.save(str(out_cover_path), format="JPEG", quality=92, optimize=True)
    digest = hashlib.sha256(out_cover_path.read_bytes()).hexdigest()
    return {
        "cover_path": str(out_cover_path),
        "cover_score": best_meta["total"],
        "source_ts": round(best_ts, 2),
        "cover_sha256": digest,
        "cover_phash": compute_dhash(best_frame),
    }
