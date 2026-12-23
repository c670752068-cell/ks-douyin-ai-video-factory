import math
import random
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .cover_builder import pick_best_hook_clip_index
from .ffmpeg_utils import check_capabilities, ensure_default_bgm, get_ffmpeg_path, probe_media


def _ceil_even(val: float) -> int:
    n = int(math.ceil(val))
    return n if n % 2 == 0 else n + 1


def compute_rotation_crop_geometry(
    out_w: int,
    out_h: int,
    angle_deg: float,
    crop_bottom_pct: float,
    extra_zoom: float = 1.0,
) -> Tuple[int, int, int, int, float]:
    """
    Exact rotated-rectangle inscribed crop solver.
    Guarantees 0 black pixels on all 4 corners for any angle_deg while cropping
    `crop_bottom_pct` off the bottom of the original video (removing old burned-in subtitles).

    Returns: (scaled_w, scaled_h, crop_x, crop_y, angle_rad)
    """
    rad = angle_deg * math.pi / 180.0
    alpha = abs(rad)
    cos_a = math.cos(alpha)
    sin_a = math.sin(alpha)

    half_w = out_w / 2.0
    half_h = out_h / 2.0

    # First ensure scale S is large enough both for rotation corners AND bottom subtitle removal.
    # Let dy >= 0 be the upward offset of the crop window center inside the scaled canvas.
    # Minimal top margin required for rotated top corners:
    #   half_h_scaled - dy >= half_w * sin_a + half_h * cos_a + pad
    # Desired bottom cut fraction of original height:
    #   bottom_cut / H_scaled = ((half_h_scaled - half_h) + dy) / (2 * half_h_scaled) >= crop_bottom_pct
    pad = 8.0
    cb = max(0.0, min(0.28, crop_bottom_pct))

    # From the two constraints:
    #   half_h_scaled + dy >= 2 * cb * half_h_scaled + half_h  (bottom cut)
    #   half_h_scaled - dy >= half_w * sin_a + half_h * cos_a + pad  (top corner no-black)
    # Adding both eliminates dy:
    #   2 * (1 - cb) * half_h_scaled >= half_h * (1 + cos_a) + half_w * sin_a + pad
    min_half_h_for_y = (half_h * (1.0 + cos_a) + half_w * sin_a + pad) / max(0.2, 2.0 * (1.0 - cb))

    # Pick dy to put all extra vertical margin at the bottom (maximizing old subtitle removal while keeping top safe)
    # Wait: dy = half_h_scaled - (half_w * sin_a + half_h * cos_a + pad)
    # Then also check horizontal rotated corner requirement:
    #   half_w_scaled >= half_w * cos_a + (half_h + dy) * sin_a + pad
    # Since aspect ratio is preserved (half_w_scaled / half_w = half_h_scaled / half_h = S):
    s_y = min_half_h_for_y / half_h
    s = max(1.02, s_y) * max(1.0, extra_zoom)

    # Iteratively refine S (2 steps) so horizontal constraint with dy also holds strictly
    for _ in range(3):
        hh_s = half_h * s
        max_safe_dy = max(0.0, hh_s - (half_w * sin_a + half_h * cos_a + pad))
        # Target dy needed for cb: dy = (2*cb - 1)*hh_s + half_h
        needed_dy = max(0.0, (2.0 * cb - 1.0) * hh_s + half_h)
        dy = min(max_safe_dy, needed_dy)
        req_hw_s = half_w * cos_a + (half_h + dy) * sin_a + pad
        s_x = req_hw_s / half_w
        if s_x > s:
            s = s_x * 1.005

    sw = _ceil_even(out_w * s)
    sh = _ceil_even(out_h * s)

    max_safe_dy = max(0.0, (sh / 2.0) - (half_w * sin_a + half_h * cos_a + pad))
    needed_dy = max(0.0, (2.0 * cb - 1.0) * (sh / 2.0) + half_h)
    dy_px = int(min(max_safe_dy, needed_dy))

    crop_x = max(0, (sw - out_w) // 2)
    crop_y = max(0, (sh - out_h) // 2 - dy_px)
    if crop_y + out_h > sh:
        crop_y = max(0, sh - out_h)

    return sw, sh, crop_x, crop_y, rad


def select_and_order_clips(
    clip_pool: List[Tuple[Path, float, float]],
    target_duration: float,
    shuffle_scenes: bool = True,
    cross_video_priority: bool = True,
    rng: Optional[random.Random] = None,
) -> List[Tuple[Path, float, float]]:
    """
    Selects and orders scene clips so:
    1. In cross-video mode, consecutive clips come from DIFFERENT source videos.
    2. In single-video mode, a mid-video highlight shot is promoted to the opening 3s hook,
       and original adjacent shots are broken apart to defeat temporal sequence matching.
    3. Total raw footage closely matches `target_duration` (within natural 0.88x~1.18x speed).
    """
    r = rng or random.Random()
    if not clip_pool:
        raise ValueError("片段池为空，无法组装视频。")

    by_video: Dict[Path, List[Tuple[int, Path, float, float]]] = {}
    for idx, (vp, s, e) in enumerate(clip_pool):
        by_video.setdefault(vp, []).append((idx, vp, s, e))

    ordered_candidates: List[Tuple[int, Path, float, float]] = []

    if len(by_video) > 1 and cross_video_priority:
        # Multi-video cross-pool round-robin with shuffled buckets
        vid_keys = list(by_video.keys())
        r.shuffle(vid_keys)
        buckets = []
        for vk in vid_keys:
            b = list(by_video[vk])
            if shuffle_scenes:
                r.shuffle(b)
            buckets.append(b)
        max_len = max(len(b) for b in buckets)
        for col in range(max_len):
            r.shuffle(buckets)
            for b in buckets:
                if col < len(b):
                    ordered_candidates.append(b[col])
    else:
        # Single-video skeleton reshuffle (2.2V P1-01: real sharpness+subject highlight scorer picks opening 0-3s hook!)
        items = list(next(iter(by_video.values())))
        if shuffle_scenes and len(items) >= 3:
            hook_idx = pick_best_hook_clip_index(items)
            hook_item = items[hook_idx]
            rest = [it for k, it in enumerate(items) if k != hook_idx]
            # Try up to 12 shuffles to minimize adjacent original indices
            best_perm = rest
            best_adj = 999
            for _ in range(12):
                cand = list(rest)
                r.shuffle(cand)
                full = [hook_item] + cand
                adj = sum(1 for a, b in zip(full, full[1:]) if b[0] == a[0] + 1)
                if adj < best_adj:
                    best_adj = adj
                    best_perm = cand
                    if adj == 0:
                        break
            ordered_candidates = [hook_item] + best_perm
        else:
            ordered_candidates = items

    selected: List[Tuple[Path, float, float]] = []
    acc = 0.0
    pass_num = 0
    while acc < target_duration * 0.95 and pass_num < 6:
        pool_iter = list(ordered_candidates)
        if pass_num > 0:
            r.shuffle(pool_iter)
        for _, vp, s, e in pool_iter:
            dur = e - s
            if dur < 0.9:
                continue
            # Avoid immediate duplicate clip back-to-back
            if selected and selected[-1][0] == vp and abs(selected[-1][1] - s) < 0.1 and len(pool_iter) > 1:
                continue
            # If adding full clip overshoots target by a lot, trim clip tail cleanly
            remaining = target_duration * 1.06 - acc
            if remaining < dur and acc + 1.1 >= target_duration * 0.92:
                trimmed_e = round(s + max(1.0, remaining), 3)
                selected.append((vp, s, min(e, trimmed_e)))
                acc += min(e, trimmed_e) - s
                break
            selected.append((vp, s, e))
            acc += dur
            if acc >= target_duration * 1.04:
                break
        pass_num += 1

    return selected


def render_dedup_video(
    selected_clips: List[Tuple[Path, float, float]],
    voice_audio_path: Path,
    voice_duration: float,
    ass_subtitle_path: Optional[Path],
    output_mp4_path: Path,
    work_dir: Path,
    cfg: Dict[str, Any],
    rng: Optional[random.Random] = None,
    layout_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Renders final vertical MP4 using FFmpeg (+ NVIDIA RTX h264_nvenc when available).
    Applies:
      - Random slight rotation (±1.4°..2.4°) + exact math no-black-bar zoom + bottom old-subtitle crop
      - Optional soft bottom subtitle-zone blur shield (double insurance against high-positioned old captions)
      - Alternating clip zoom level (1.00x / 1.05x) to break keyframe perceptual hashes
      - Subtle color temperature / contrast / saturation / gamma jitter + micro film noise
      - Fresh TTS voiceover + soft low-volume BGM + ASS burned subtitles + stripped EXIF/MD5 metadata
    """
    r = rng or random.Random()
    caps = check_capabilities()
    ffmpeg = caps["ffmpeg_path"]
    work_dir.mkdir(parents=True, exist_ok=True)
    output_mp4_path.parent.mkdir(parents=True, exist_ok=True)

    out_w = int(cfg.get("target_width", 1080))
    out_h = int(cfg.get("target_height", 1920))
    target_dur = round(max(3.0, voice_duration + 0.35), 3)

    raw_total = sum(max(0.2, e - s) for _, s, e in selected_clips)
    speed_factor = raw_total / target_dur
    # Keep speed factor within natural bounds
    speed_factor = max(0.75, min(1.35, speed_factor))
    pts_mult = 1.0 / speed_factor

    # Randomize per-video visual fingerprint parameters
    rot_min = float(cfg.get("rotate_min_deg", 1.4))
    rot_max = float(cfg.get("rotate_max_deg", 2.4))
    if rot_max <= 0.05:
        angle_deg = 0.0
    else:
        mag = r.uniform(min(rot_min, rot_max), max(rot_min, rot_max))
        angle_deg = mag * (1.0 if r.random() < 0.5 else -1.0)

    crop_bottom_pct = float(cfg.get("crop_bottom_pct", 0.23))
    smart_layout = bool(cfg.get("enable_smart_layout", True)) and bool(layout_info)
    protect_bottom_product = bool(
        (smart_layout and layout_info.get("product_at_bottom", False))
        or cfg.get("ecommerce_track") == "footwear"
    )
    if protect_bottom_product:
        # Keep 95% of height so shoes/slippers/floor products at bottom of frame are never chopped off!
        crop_bottom_pct = min(crop_bottom_pct, 0.05)
    cj = float(cfg.get("color_jitter_strength", 0.5))
    brightness = round(r.uniform(-0.025, 0.025) * cj, 4)
    contrast = round(1.0 + r.uniform(-0.04, 0.05) * cj, 4)
    saturation = round(1.0 + r.uniform(-0.05, 0.08) * cj, 4)
    gamma = round(1.0 + r.uniform(-0.03, 0.04) * cj, 4)
    hue_deg = round(r.uniform(-3.2, 3.2) * cj, 2)
    noise_level = int(cfg.get("noise_strength", 3))
    out_fps = r.choice([29.97, 30.0, 30.5]) if cfg.get("platform_preset") == "douyin" else 30.0

    cmd: List[str] = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]

    # Pass each unique source video ONCE (-i) and slice with frame-exact `trim` filter!
    # Eliminates 100% of H.264 GOP keyframe-seek black frames and boundary orphan flashes!
    unique_videos: List[Path] = []
    vid_to_input_idx: Dict[Path, int] = {}
    clip_usage_counts: Dict[Path, int] = {}
    for vp, _, _ in selected_clips:
        if vp not in vid_to_input_idx:
            vid_to_input_idx[vp] = len(unique_videos)
            unique_videos.append(vp)
        clip_usage_counts[vp] = clip_usage_counts.get(vp, 0) + 1

    for uvp in unique_videos:
        cmd.extend(["-i", str(uvp)])

    k_clips = len(selected_clips)
    n_vid_inputs = len(unique_videos)

    # Voiceover input
    cmd.extend(["-i", str(voice_audio_path)])
    voice_idx = n_vid_inputs

    # Optional BGM input
    enable_bgm = bool(cfg.get("enable_bgm", True))
    bgm_idx: Optional[int] = None
    if enable_bgm:
        bgm_path = ensure_default_bgm()
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        bgm_idx = n_vid_inputs + 1

    filter_parts: List[str] = []
    concat_inputs: List[str] = []

    # Split any source stream used by multiple clips so FFmpeg filtergraph feeds each trim branch cleanly
    vid_branch_cursor: Dict[Path, int] = {uvp: 0 for uvp in unique_videos}
    for uvp in unique_videos:
        in_idx = vid_to_input_idx[uvp]
        cnt = clip_usage_counts[uvp]
        if cnt > 1:
            outs = "".join(f"[src_{in_idx}_{b}]" for b in range(cnt))
            filter_parts.append(f"[{in_idx}:v]split={cnt}{outs}")

    allow_hflip = bool(cfg.get("allow_horizontal_flip", False))
    # Consistent framing across cuts (no jarring odd/even crop jump!) with +2% extra safety margin
    sw, sh, cx, cy, rad = compute_rotation_crop_geometry(
        out_w=out_w,
        out_h=out_h,
        angle_deg=angle_deg,
        crop_bottom_pct=crop_bottom_pct,
        extra_zoom=1.02,
    )

    for i, (vp, s, e) in enumerate(selected_clips):
        in_idx = vid_to_input_idx[vp]
        if clip_usage_counts[vp] > 1:
            b_idx = vid_branch_cursor[vp]
            vid_branch_cursor[vp] += 1
            src_label = f"[src_{in_idx}_{b_idx}]"
        else:
            src_label = f"[{in_idx}:v]"

        chain = [
            f"trim=start={s:.3f}:end={e:.3f}",
            f"setpts={pts_mult:.5f}*(PTS-STARTPTS)",
            f"scale={sw}:{sh}:force_original_aspect_ratio=increase",
            f"crop={sw}:{sh}",
            "setsar=1",
        ]
        if allow_hflip and r.random() < 0.5:
            chain.append("hflip")
        if abs(angle_deg) > 0.05:
            chain.append(f"rotate={rad:.6f}:ow={sw}:oh={sh}:c=black")
        chain.append(f"crop={out_w}:{out_h}:{cx}:{cy}")
        chain.append(f"fps={out_fps}")
        chain.append("format=yuv420p")

        filter_parts.append(f"{src_label}" + ",".join(chain) + f"[v{i}]")
        concat_inputs.append(f"[v{i}]")

    # Concatenate all transformed clips
    post_chain: List[str] = [
        f"eq=brightness={brightness}:contrast={contrast}:saturation={saturation}:gamma={gamma}",
    ]
    if abs(hue_deg) > 0.1:
        post_chain.append(f"hue=h={hue_deg}")
    if noise_level > 0:
        post_chain.append(f"noise=alls={noise_level}:allf=t")

    # Copy ASS subtitle into work_dir/sub.ass and run with cwd=work_dir so Windows drive colons never break libass
    local_ass = work_dir / "sub.ass"
    has_ass = bool(cfg.get("burn_subtitles", True) and ass_subtitle_path and ass_subtitle_path.exists() and caps["libass"])
    if has_ass and ass_subtitle_path.resolve() != local_ass.resolve():
        local_ass.write_bytes(ass_subtitle_path.read_bytes())

    blur_shield = bool(cfg.get("enable_bottom_blur_shield", True))
    if protect_bottom_product and blur_shield and layout_info and layout_info.get("has_old_subtitle", True):
        # Localized frosted blur band centered directly over the original subtitle band (protects product above & below!)
        old_y_pct = float(layout_info.get("old_subtitle_y_pct", 0.78))
        # Account for slight 5% bottom crop shift
        mapped_y = int(out_h * min(0.90, old_y_pct / max(0.75, (1.0 - crop_bottom_pct))))
        band_h = 250  # Covers 2-line original captions cleanly
        band_y = max(int(out_h * 0.55), min(out_h - band_h, mapped_y - band_h // 2))
        band_y = (band_y // 2) * 2
        ass_tail = ",ass=sub.ass" if has_ass else ""
        filter_parts.append(
            "".join(concat_inputs) + f"concat=n={k_clips}:v=1:a=0[vcat];"
            f"[vcat]" + ",".join(post_chain) + ",split=2[vmain][vband];"
            f"[vband]crop={out_w}:{band_h}:0:{band_y},gblur=sigma=36:steps=3[vblur];"
            f"[vmain][vblur]overlay=0:{band_y}{ass_tail}[vout]"
        )
    elif blur_shield:
        shield_h = max(60, (int(out_h * 0.095) // 2) * 2)
        shield_y = out_h - shield_h
        ass_tail = ",ass=sub.ass" if has_ass else ""
        filter_parts.append(
            "".join(concat_inputs) + f"concat=n={k_clips}:v=1:a=0[vcat];"
            f"[vcat]" + ",".join(post_chain) + ",split=2[vmain][vbtm];"
            f"[vbtm]crop={out_w}:{shield_h}:0:{shield_y},gblur=sigma=32:steps=3[vblur];"
            f"[vmain][vblur]overlay=0:{shield_y}{ass_tail}[vout]"
        )
    else:
        if has_ass:
            post_chain.append("ass=sub.ass")
        filter_parts.append(
            "".join(concat_inputs) + f"concat=n={k_clips}:v=1:a=0[vcat];"
            f"[vcat]" + ",".join(post_chain) + "[vout]"
        )

    # Audio chain (2.2V P1-02): -16 LUFS broadcast-balanced voice + BGM ducked ~16-18dB underneath so specs stay crystal clear
    bgm_vol = float(cfg.get("bgm_volume", 0.06))
    if bgm_idx is not None:
        filter_parts.append(
            f"[{voice_idx}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[avoice];"
            f"[{bgm_idx}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={bgm_vol:.3f}[abgm];"
            f"[avoice][abgm]amix=inputs=2:duration=first:dropout_transition=1:normalize=0[aout]"
        )
    else:
        filter_parts.append(
            f"[{voice_idx}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )

    filter_complex = ";".join(filter_parts)

    cmd.extend(["-filter_complex", filter_complex, "-map", "[vout]", "-map", "[aout]"])
    cmd.extend(["-t", f"{target_dur:.3f}", "-map_metadata", "-1"])

    if caps["nvenc"]:
        cmd.extend([
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-rc", "vbr",
            "-cq", "23",
            "-b:v", "4500k",
            "-maxrate", "7000k",
            "-pix_fmt", "yuv420p",
        ])
    else:
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-pix_fmt", "yuv420p",
        ])

    cmd.extend(["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(output_mp4_path)])

    res = subprocess.run(
        cmd,
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=max(90, int(target_dur * 8)),
    )
    used_encoder = "h264_nvenc" if caps["nvenc"] else "libx264"
    if res.returncode != 0:
        # Automatic fallback to libx264 ONLY if NVENC encoder initialization/session limit failed
        if caps["nvenc"] and "h264_nvenc" in cmd:
            idx_cv = cmd.index("h264_nvenc")
            fallback_cmd = cmd[: idx_cv - 1] + [
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(output_mp4_path)
            ]
            res2 = subprocess.run(
                fallback_cmd,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=max(120, int(target_dur * 10)),
            )
            if res2.returncode == 0:
                used_encoder = "libx264"
            else:
                raise RuntimeError(f"FFmpeg 渲染失败: {(res2.stderr or res.stderr or '')[-800:]}")
        else:
            raise RuntimeError(f"FFmpeg 渲染失败: {(res.stderr or '')[-800:]}")

    # 2.1V Fix F08: Verify rendered output actually has valid video+audio streams and return REAL probed duration!
    out_meta = probe_media(output_mp4_path)
    if not out_meta.get("has_video") or not out_meta.get("has_audio") or out_meta.get("duration", 0.0) < 0.8:
        raise RuntimeError(f"成品视频验收未通过（缺音视频流或时长异常）: {out_meta}")

    return {
        "angle_deg": round(angle_deg, 2),
        "speed_factor": round(speed_factor, 3),
        "duration": round(float(out_meta["duration"]), 2),
        "encoder": used_encoder,
        "clips_used": k_clips,
    }
