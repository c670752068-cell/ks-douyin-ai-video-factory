"""3.3V HappyWan & Wan 3.0 Video 云端 AI 视频生成模块（阿里 Token Plan / DashScope 异步接口）。

核心能力：
1. 自动支持两种输入形态（亦可混放）：
   - 商品图片（jpg/jpeg/png/webp/bmp）→ 编码为高精度 reference_image，多图合拍或单图生成全新带货视频；
   - 本地参考视频（mp4/mov 等）→ 自动转码紧凑参考片段 reference_video（若原片过大或服务端校验不通过，自动无缝降级为提取 4 张关键帧 reference_image），生成高原创二创视频；
2. 结合 3 层提示词体系（赛道底座 + 项目要点.txt/专属卖点 + 目标平台调性），先用千问视觉分析参考素材自动生成带货分镜脚本与爆款标题，再提交 HappyWan / Wan3.0-Video 异步生成；
3. 支持随时中断停止（stop_check）、自动轮询状态与下载成片到暂存 MP4。
"""
from __future__ import annotations

import base64
import io
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from PIL import Image

from .asr_llm import (
    parse_product_meta_from_filename,
    resolve_project_brief,
    resolve_prompt_profile,
)
from .budget_guard import HardQuotaCircuitError, classify_api_error
from .config import resolve_alibaba_base_url
from .ffmpeg_utils import get_ffmpeg_path, probe_media

SUPPORTED_AI_VIDEO_MODELS = {
    "happywan": {"label": "HappyWan", "max_duration": 45},
    "wan3.0-video": {"label": "Wan 3.0 Video", "max_duration": 30},
}

_VALID_RESOLUTIONS = ("480P", "720P", "1080P")
_VALID_RATIOS = ("9:16", "16:9", "1:1", "adaptive")


def resolve_video_synth_api_root(api_key: str, configured_url: str = "auto") -> str:
    """将兼容 OpenAI 的 base_url 转换为阿里原生异步视频生成 `/api/v1` 根地址。"""
    compat = resolve_alibaba_base_url(api_key, configured_url).rstrip("/")
    for suffix in ("/compatible-mode/v1", "/compatible-mode", "/api/v1", "/v1"):
        if compat.endswith(suffix):
            compat = compat[: -len(suffix)]
            break
    return compat.rstrip("/") + "/api/v1"


def normalize_video_gen_params(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """校验并规整 HappyWan / Wan 3.0 生成参数，防止越界报错。"""
    model = str(cfg.get("ai_video_model") or "happywan").strip()
    if model not in SUPPORTED_AI_VIDEO_MODELS:
        model = "happywan"
    max_dur = SUPPORTED_AI_VIDEO_MODELS[model]["max_duration"]

    raw_dur = cfg.get("ai_video_duration", 10)
    try:
        dur = int(raw_dur)
    except Exception:
        dur = 10
    if dur != -1:
        dur = max(2, min(max_dur, dur))

    res = str(cfg.get("ai_video_resolution") or "720P").strip().upper()
    if res not in _VALID_RESOLUTIONS:
        res = "720P"

    ratio = str(cfg.get("ai_video_ratio") or "9:16").strip()
    if ratio not in _VALID_RATIOS:
        ratio = "9:16"

    return {
        "model": model,
        "duration": dur,
        "resolution": res,
        "ratio": ratio,
        "audio": bool(cfg.get("ai_video_audio", True)),
        "prompt_extend": bool(cfg.get("ai_video_prompt_extend", True)),
    }


def encode_image_data_uri(img_path: Path, max_side: int = 1280, quality: int = 86) -> str:
    """将本地图片规范缩放为 sRGB JPEG Data URI，控制体积同时保留商品细节。"""
    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        if max(w, h) > max_side:
            scale = max_side / float(max(w, h))
            rgb = rgb.resize((max(64, int(w * scale)), max(64, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"


def encode_video_ref_data_uri(
    video_path: Path,
    work_dir: Path,
    *,
    max_sec: float = 8.0,
    max_bytes: int = 4_500_000,
) -> Optional[str]:
    """将本地参考视频压缩为紧凑的 480p H.264 MP4 Data URI，便于直接作为 reference_video 上传。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = work_dir / f"_ref_clip_{video_path.stem[:20]}.mp4"
    info = probe_media(video_path)
    dur = float(info.get("duration") or 6.0)
    clip_dur = max(2.0, min(max_sec, dur))
    start_s = 0.0 if dur <= clip_dur + 1.0 else min(1.0, max(0.0, (dur - clip_dur) * 0.15))

    ffmpeg = get_ffmpeg_path()
    cmd = [
        ffmpeg,
        "-y",
        "-ss",
        f"{start_s:.2f}",
        "-i",
        str(video_path),
        "-t",
        f"{clip_dur:.2f}",
        "-vf",
        "scale='min(480,iw)':'min(854,ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-r",
        "24",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-an",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, capture_output=True, timeout=60, creationflags=creationflags)
    if proc.returncode != 0 or not out_mp4.is_file():
        return None
    raw = out_mp4.read_bytes()
    if not raw or len(raw) > max_bytes:
        return None
    return "data:video/mp4;base64," + base64.b64encode(raw).decode("ascii")


def extract_video_keyframe_data_uris(video_path: Path, work_dir: Path, count: int = 4) -> List[str]:
    """从本地视频均匀抽取关键帧并编码为 JPEG Data URI（作为图/视双保险参考素材）。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    info = probe_media(video_path)
    dur = max(1.5, float(info.get("duration") or 6.0))
    ffmpeg = get_ffmpeg_path()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    uris: List[str] = []
    n = max(1, min(6, count))
    for i in range(n):
        ts = dur * (0.12 + 0.76 * (i / max(1, n - 1))) if n > 1 else dur * 0.35
        frame_p = work_dir / f"_ref_kf_{i}.jpg"
        cmd = [
            ffmpeg,
            "-y",
            "-ss",
            f"{ts:.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(frame_p),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=creationflags)
        if proc.returncode == 0 and frame_p.is_file() and frame_p.stat().st_size > 1000:
            try:
                uris.append(encode_image_data_uri(frame_p, max_side=1280, quality=85))
            except Exception:
                pass
    return uris


def _extract_video_url_from_task(data: Dict[str, Any]) -> str:
    """兼容多种返回字段结构，提取最终成片 MP4 下载链接。"""
    out = data.get("output") or {}
    for k in ("video_url", "url"):
        val = out.get(k)
        if isinstance(val, str) and val.startswith("http"):
            return val
    results = out.get("results")
    if isinstance(results, list):
        for item in results:
            if isinstance(item, dict):
                for k in ("video_url", "url"):
                    val = item.get(k)
                    if isinstance(val, str) and val.startswith("http"):
                        return val
    choices = out.get("choices")
    if isinstance(choices, list):
        for ch in choices:
            msg = (ch or {}).get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        val = part.get("video") or part.get("video_url") or part.get("url")
                        if isinstance(val, str) and val.startswith("http"):
                            return val
    return ""


def build_ecommerce_video_prompt(
    *,
    primary_media: Path,
    group_name: Optional[str],
    media_kind: str,
    image_uris: List[str],
    has_ref_video: bool,
    cfg: Dict[str, Any],
    work_folder: Optional[Path] = None,
    variant_idx: int = 1,
) -> Dict[str, Any]:
    """基于 3 层提示词体系 + 参考素材画面，生成高质量中文电商视频生成提示词、标题与话题标签。"""
    p_meta = parse_product_meta_from_filename(primary_media, group_name)
    product_name = p_meta.get("product_name") or (group_name or primary_media.stem or "精选好物")
    niche_profile = resolve_prompt_profile(cfg, p_meta, primary_media)
    brief_text, brief_source = resolve_project_brief(cfg, primary_media, work_folder=work_folder)
    params = normalize_video_gen_params(cfg)

    style_map = {
        "seed_grass": "真实生活种草安利感，自然光手持实拍质感，亲切可信",
        "pain_point": "痛点对比实测感，开场特写直击痛点随后展示爽快使用效果",
        "calm_review": "高质感细节测评风格，稳定运镜微距展现材质工艺与细节",
        "promo_excited": "高能节奏快切带货感，画面明亮诱人、突出超值实用氛围",
    }
    style_desc = style_map.get(str(cfg.get("copy_style") or "seed_grass"), style_map["seed_grass"])

    ref_hint_parts: List[str] = []
    if image_uris:
        ref_hint_parts.append(f"严格保持图1{f'至图{len(image_uris)}' if len(image_uris) > 1 else ''}中商品的外观、颜色、形状与包装细节完全一致")
    if has_ref_video:
        ref_hint_parts.append("参考视频1的景别节奏与真实商品使用动作，重新拍摄更具吸引力的全新镜头")
    ref_hint = "；".join(ref_hint_parts) or f"真实展示商品「{product_name}」的外观与使用场景"

    audio_hint = (
        "同步生成自然接地气的中文女声带货口播与轻快舒缓环境音效（不要嘈杂噪音）"
        if params["audio"]
        else "纯画面展示，无需人声旁白"
    )
    dur_hint = f"{params['duration']}秒" if params["duration"] > 0 else "10~15秒"

    fallback_prompt = (
        f"竖屏电商带货实拍短视频（{dur_hint}），主角商品为「{product_name}」。"
        f"{ref_hint}。{style_desc}。"
        f"分镜节奏：前2秒高颜值近景特写吸睛，中段多角度展示商品材质细节与真实日常使用过程，尾段呈现满意使用体验。"
        + (f"重点突出以下卖点：{brief_text[:220]}。" if brief_text else "")
        + f"{audio_hint}。画面干净通透，无任何水印文字、无乱码字幕。"
    )
    fallback_title = f"{product_name}实拍太好用了，日常必备宝藏好物"[:34]
    fallback_tags = [f"#{product_name}", "#好物推荐", "#实用好物"]

    api_key = (cfg.get("dashscope_api_key") or "").strip()
    if not api_key:
        return {
            "prompt": fallback_prompt,
            "title": fallback_title,
            "hashtags": fallback_tags,
            "product_meta": p_meta,
            "prompt_profile_label": niche_profile.get("label", "通用百货"),
            "project_brief_source": brief_source,
            "llm_used": "template",
        }

    try:
        from openai import OpenAI

        base_url = resolve_alibaba_base_url(api_key, cfg.get("dashscope_base_url", "auto"))
        model = str(cfg.get("qwen_vl_model") or cfg.get("qwen_model") or "qwen3.8-flash").strip()
        client = OpenAI(api_key=api_key, base_url=base_url, timeout=45.0)

        sys_prompt = (
            "你是顶级抖音/快手/淘宝带货短视频导演，擅长为阿里 HappyWan / Wan 3.0 视频生成模型撰写高转化中文分镜提示词。\n"
            "必须严格遵守：\n"
            "1. 只能忠实呈现参考图/素材中实际可见的商品外观、颜色、结构，绝不编造不存在的功能或虚假医疗/极限词；\n"
            "2. 明确要求画面中【不要生成任何屏幕花字、水印、乱码字幕】；\n"
            "3. 如果是第2个及以上变体，变换开场景别、光线氛围和切入角度确保高原创度；\n"
            "4. 只输出严格 JSON：{\"video_prompt\":\"120~260字中文详细分镜与口播提示词\",\"title\":\"14~28字高点击电商标题\",\"hashtags\":[\"#标签1\",\"#标签2\",\"#标签3\"]}"
        )
        user_text = (
            f"商品名线索：{product_name}\n"
            f"品类赛道：{niche_profile.get('label', '通用百货')}\n"
            f"风格要求：{style_desc}\n"
            f"目标时长：{dur_hint} | 画面比例：{params['ratio']} | 音频要求：{audio_hint}\n"
            f"参考素材类型：{media_kind}（图片{len(image_uris)}张" + (" + 参考视频1段" if has_ref_video else "") + "）\n"
            f"变体编号：第 {variant_idx} 条\n"
            + (f"项目专属要点（优先遵守）：{brief_text[:400]}\n" if brief_text else "")
            + f"参考要求：{ref_hint}"
        )

        content_parts: List[Dict[str, Any]] = []
        for u in image_uris[:3]:
            content_parts.append({"type": "image_url", "image_url": {"url": u}})
        content_parts.append({"type": "text", "text": user_text})

        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": content_parts},
            ],
            temperature=0.7,
            max_tokens=700,
        )
        raw_txt = (resp.choices[0].message.content or "").strip()
        m = re.search(r"\{.*\}", raw_txt, re.S)
        parsed = json.loads(m.group(0)) if m else json.loads(raw_txt)
        vp = str(parsed.get("video_prompt") or "").strip()
        title = str(parsed.get("title") or "").strip()
        tags = parsed.get("hashtags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split() if t.strip()]
        clean_tags = [t if str(t).startswith("#") else f"#{t}" for t in tags if str(t).strip()][:5]
        return {
            "prompt": vp or fallback_prompt,
            "title": title or fallback_title,
            "hashtags": clean_tags or fallback_tags,
            "product_meta": p_meta,
            "prompt_profile_label": niche_profile.get("label", "通用百货"),
            "project_brief_source": brief_source,
            "llm_used": f"{model}→{params['model']}",
        }
    except Exception:
        return {
            "prompt": fallback_prompt,
            "title": fallback_title,
            "hashtags": fallback_tags,
            "product_meta": p_meta,
            "prompt_profile_label": niche_profile.get("label", "通用百货"),
            "project_brief_source": brief_source,
            "llm_used": params["model"],
        }


def _submit_and_poll_task(
    *,
    api_root: str,
    api_key: str,
    model: str,
    prompt: str,
    media_items: List[Dict[str, str]],
    params: Dict[str, Any],
    stop_check: Callable[[], bool],
    log: Callable[[str], None],
    timeout_sec: int = 600,
) -> Tuple[str, str, Dict[str, Any]]:
    """提交异步视频生成任务并轮询至 SUCCEEDED，返回 (task_id, video_url, raw_output)。"""
    submit_url = f"{api_root}/services/aigc/video-generation/video-synthesis"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "X-DashScope-Async": "enable",
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {
        "model": model,
        "input": {
            "prompt": prompt,
        },
        "parameters": {
            "resolution": params["resolution"],
            "ratio": params["ratio"],
            "duration": params["duration"],
            "watermark": False,
            "prompt_extend": params["prompt_extend"],
            "audio": params["audio"],
        },
    }
    if media_items:
        payload["input"]["media"] = media_items

    with httpx.Client(timeout=60.0) as client:
        r = client.post(submit_url, headers=headers, json=payload)
        if r.status_code in (401, 403):
            raise HardQuotaCircuitError(f"阿里千问 API 认证失败（HTTP {r.status_code}）：{r.text[:180]}")
        if r.status_code == 429 and ("quota" in r.text.lower() or "insufficient" in r.text.lower()):
            raise HardQuotaCircuitError(f"阿里 Token Plan 额度不足（HTTP 429）：{r.text[:180]}")
        if r.status_code != 200:
            raise RuntimeError(f"提交 {model} 任务失败（HTTP {r.status_code}）：{r.text[:260]}")
        sub_data = r.json()
        task_id = str((sub_data.get("output") or {}).get("task_id") or "").strip()
        if not task_id:
            raise RuntimeError(f"{model} 未返回 task_id：{r.text[:260]}")

        log(f"🎬 [{model}] 已提交云端生成任务 {task_id[:12]}…（{params['resolution']} · {params['ratio']} · {params['duration']}s）")
        poll_url = f"{api_root}/tasks/{task_id}"
        poll_headers = {"Authorization": f"Bearer {api_key}"}

        t0 = time.time()
        last_log_t = t0
        while True:
            if stop_check():
                raise InterruptedError("用户请求停止")
            elapsed = time.time() - t0
            if elapsed > timeout_sec:
                raise RuntimeError(f"{model} 云端生成超时（>{timeout_sec}s，task_id={task_id}）")

            time.sleep(3.5)
            pr = client.get(poll_url, headers=poll_headers)
            if pr.status_code != 200:
                if pr.status_code in (401, 403):
                    raise HardQuotaCircuitError(f"查询任务鉴权失败（HTTP {pr.status_code}）")
                continue

            pdata = pr.json()
            out = pdata.get("output") or {}
            status = str(out.get("task_status") or "").upper()
            if status == "SUCCEEDED":
                video_url = _extract_video_url_from_task(pdata)
                if not video_url:
                    raise RuntimeError(f"{model} 返回成功但未找到视频链接：{str(out)[:260]}")
                return task_id, video_url, out
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                code = str(out.get("code") or "")
                msg = str(out.get("message") or str(out))
                err_txt = f"{code}: {msg}" if code else msg
                if classify_api_error(RuntimeError(err_txt)) in ("OPEN_QUOTA_CIRCUIT", "PAUSE_CREDENTIAL"):
                    raise HardQuotaCircuitError(f"{model} 额度或凭证异常：{err_txt[:220]}")
                raise RuntimeError(f"{model} 任务失败（{err_txt[:260]}）")

            if time.time() - last_log_t >= 18:
                log(f"⏳ [{model}] 生成中（{status or 'RUNNING'} · 已等待 {int(elapsed)}s）…")
                last_log_t = time.time()


def download_generated_video(video_url: str, dst_mp4: Path) -> Path:
    """下载云端生成的成品 MP4 到本地暂存路径并校验文件完整。"""
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        with client.stream("GET", video_url) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"下载生成视频失败（HTTP {resp.status_code}）")
            with open(dst_mp4, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
    if not dst_mp4.is_file() or dst_mp4.stat().st_size < 4096:
        raise RuntimeError("下载到的生成视频文件为空或损坏")
    return dst_mp4


def generate_ai_video_for_unit(
    *,
    images: List[Path],
    videos: List[Path],
    primary_media: Path,
    group_name: Optional[str],
    work_dir: Path,
    staged_mp4: Path,
    cfg: Dict[str, Any],
    work_folder: Optional[Path] = None,
    variant_idx: int = 1,
    stop_check: Optional[Callable[[], bool]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """根据素材自动识别图生视频 / 视频参考二创 / 图视融合，调用 HappyWan 或 Wan 3.0 生成成品 MP4。"""
    _stop = stop_check if callable(stop_check) else (lambda: False)
    _log = log if callable(log) else (lambda _m: None)

    api_key = (cfg.get("dashscope_api_key") or "").strip()
    if not api_key:
        raise HardQuotaCircuitError("请先在「设置」页填写阿里千问 / Token Plan API Key（sk-sp-...）")

    params = normalize_video_gen_params(cfg)
    api_root = resolve_video_synth_api_root(api_key, cfg.get("dashscope_base_url", "auto"))

    # 1) 编码参考图片（最多取 6 张）
    image_uris: List[str] = []
    for ip in images[:6]:
        try:
            image_uris.append(encode_image_data_uri(ip, max_side=1280, quality=86))
        except Exception as e:
            _log(f"⚠️ 跳过异常参考图片 {ip.name}: {str(e)[:80]}")

    # 2) 如果有本地参考视频：先尝试编码紧凑 reference_video，同时准备关键帧兜底
    ref_video_uri: Optional[str] = None
    kf_uris: List[str] = []
    if videos:
        ref_vid = videos[0]
        ref_video_uri = encode_video_ref_data_uri(ref_vid, work_dir / "ref_vid", max_sec=8.0)
        if not image_uris:
            kf_uris = extract_video_keyframe_data_uris(ref_vid, work_dir / "ref_kf", count=3)

    if videos and images:
        media_kind = "图+视频融合二创"
    elif videos:
        media_kind = "参考视频AI二创"
    else:
        media_kind = f"商品图生视频({len(image_uris)}张图)"

    # 3) 生成精准带货分镜提示词 + 标题 + 话题标签
    prompt_info = build_ecommerce_video_prompt(
        primary_media=primary_media,
        group_name=group_name,
        media_kind=media_kind,
        image_uris=image_uris or kf_uris,
        has_ref_video=bool(ref_video_uri),
        cfg=cfg,
        work_folder=work_folder,
        variant_idx=variant_idx,
    )

    media_items: List[Dict[str, str]] = [{"type": "reference_image", "url": u} for u in image_uris]
    if ref_video_uri:
        media_items.append({"type": "reference_video", "url": ref_video_uri})
    elif kf_uris:
        media_items.extend({"type": "reference_image", "url": u} for u in kf_uris)

    if not media_items:
        raise RuntimeError("未能读取有效的参考图片或视频素材")

    # 4) 提交并轮询（若 reference_video 偶发无法校验，自动降级为关键帧 reference_image 重试一次）
    try:
        task_id, video_url, _out = _submit_and_poll_task(
            api_root=api_root,
            api_key=api_key,
            model=params["model"],
            prompt=prompt_info["prompt"],
            media_items=media_items,
            params=params,
            stop_check=_stop,
            log=_log,
        )
    except RuntimeError as first_err:
        if ref_video_uri and videos and ("inspect media" in str(first_err).lower() or "media" in str(first_err).lower()):
            _log(f"⚠️ 参考视频直传校验未通过，自动改用视频关键帧作为参考图重试：{str(first_err)[:90]}")
            fallback_kfs = kf_uris or extract_video_keyframe_data_uris(videos[0], work_dir / "ref_kf_fb", count=4)
            fb_media = [{"type": "reference_image", "url": u} for u in (image_uris + fallback_kfs)[:6]]
            task_id, video_url, _out = _submit_and_poll_task(
                api_root=api_root,
                api_key=api_key,
                model=params["model"],
                prompt=prompt_info["prompt"],
                media_items=fb_media,
                params=params,
                stop_check=_stop,
                log=_log,
            )
        else:
            raise

    if _stop():
        raise InterruptedError("用户请求停止")

    _log(f"⬇️ [{params['model']}] 云端生成成功，正在下载成品视频…")
    download_generated_video(video_url, staged_mp4)
    actual_dur = round(float(probe_media(staged_mp4).get("duration") or max(2, params["duration"])), 2)

    return {
        "task_id": task_id,
        "model": params["model"],
        "resolution": params["resolution"],
        "ratio": params["ratio"],
        "duration": actual_dur,
        "media_kind": media_kind,
        "prompt": prompt_info["prompt"],
        "title": prompt_info["title"],
        "hashtags": prompt_info["hashtags"],
        "product_meta": prompt_info["product_meta"],
        "prompt_profile_label": prompt_info["prompt_profile_label"],
        "project_brief_source": prompt_info["project_brief_source"],
        "llm_used": prompt_info["llm_used"],
        "video_url": video_url,
    }
