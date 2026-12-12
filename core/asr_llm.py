import base64
import json
import os
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from .budget_guard import HardQuotaCircuitError, budget_guard, classify_api_error, estimate_micro_yuan
from .config import resolve_alibaba_base_url
from .ffmpeg_utils import extract_audio_wav, extract_keyframes

_WHISPER_MODEL = None
_WHISPER_SIZE_LOADED = None

STYLE_PERSONA_MAP = {
    "seed_grass": "【闺蜜种草安利风】语气像闺蜜淘到便宜实用好货忍不住分享，亲切自然有生活感",
    "promo_excited": "【高能爆款促销风】开头前2秒直接亮性价比反差亮点，节奏紧凑有感染力，让人想马上入手",
    "pain_point": "【实在老铁实测风】不整虚的，从日常使用痛点切入，直接展示它到底多实用好使，接地气有信任感",
    "calm_review": "【质感品质好物风】温和沉稳有质感，细致讲清做工材质与贴心细节，客观不浮夸",
}

TRACK_HINT_MAP = {
    "general": "日常百货实用好物，突出一物多用、省心顺手、性价比高",
    "footwear": "鞋靴/棉拖/穿搭类，突出上脚轻盈舒服、软乎回弹、百搭耐穿（注意画面底部商品完整性）",
    "beauty": "美妆个护类，突出温和肤感、颜值质感、日常打理方便（避免医疗功效词）",
    "digital": "数码小家电/桌面配件，突出功能设计巧思、稳固耐用、提升桌面幸福感",
    "kitchen": "厨房居家美食工具，突出顺手省力、干净好收纳、居家刚需",
    "clothing": "服装穿搭服饰，突出版型显瘦百搭、面料舒服亲肤、日常好搭",
}

KUAISHOU_PERSONA_HOOKS = [
    "【省钱平替反问风】开头用性价比反差提问留人，语气像闺蜜淘到便宜好货忍不住分享",
    "【实在老铁实测风】不整虚的，直接上来展示它到底多实用、解决啥痛点，接地气有信任感",
    "【高颜值惊喜种草风】刚拆快递就被颜值和质感惊艳到，口语活泼自然",
    "【居家日常刚需风】从日常居家生活场景切入，自然带出舒服好用的真实体验",
    "【后悔没早买分享风】用生活化聊天口吻讲拿到手试了一下真香，节奏紧凑不拖泥带水",
    "【快节奏卖点直给风】前2秒直接亮核心亮点，每句话一个实在卖点，干脆利落",
]


def sanitize_filename(name: str, max_len: int = 48) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", name).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned[:max_len] or "好物视频").strip("._ ")


def parse_product_meta_from_filename(video_path: Path, parent_group: Optional[str] = None) -> Dict[str, str]:
    stem = video_path.stem
    product_id = ""
    # 2.1V Fix F01: Real e-commerce SKU/Item IDs are >= 6 digits; never mistake 001/012 sequence numbers for product IDs!
    m_id = re.match(r"^(\d{6,20})[_\-\s]+(.+)$", stem)
    if m_id:
        product_id = m_id.group(1)
        rest = m_id.group(2)
    else:
        rest = stem

    hashtags = re.findall(r"#([^\s#_❗!？?，,。～~😍🐷]+)", rest)
    clean_desc = re.sub(r"#[^\s#_]+", " ", rest)
    clean_desc = re.sub(r"[_\-]+", " ", clean_desc).strip()

    if parent_group and parent_group not in ("input", "videos"):
        product_name = parent_group
    elif hashtags:
        generic = {
            "好物分享", "日常好物分享", "平价实用好物", "实用主义好物", "神奇好物",
            "快手好物", "居家好物", "种草", "可爱到犯规", "晒晒今天穿的鞋",
        }
        specific = [h for h in hashtags if h not in generic and len(h) <= 10]
        product_name = specific[0] if specific else (clean_desc[:10] or "实用好物")
    else:
        product_name = clean_desc[:12] if clean_desc else "实用好物"

    # Strip emoji from product_name used in file prefix for maximum publisher software compatibility
    clean_pname = re.sub(r"[^\w\u4e00-\u9fff\-]", "", product_name)[:14] or "好物"
    product_prefix = f"{product_id}_{clean_pname}" if product_id else clean_pname
    return {
        "product_id": product_id,
        "product_name": clean_pname,
        "product_prefix": sanitize_filename(product_prefix),
        "raw_hint": f"{clean_desc} {' '.join(hashtags)}".strip()[:220],
    }


def transcribe_local_whisper(video_path: Path, work_dir: Path, model_size: str = "base") -> str:
    global _WHISPER_MODEL, _WHISPER_SIZE_LOADED
    wav_path = work_dir / "orig_audio.wav"
    if not extract_audio_wav(video_path, wav_path):
        return ""
    try:
        from faster_whisper import WhisperModel
        if _WHISPER_MODEL is None or _WHISPER_SIZE_LOADED != model_size:
            try:
                _WHISPER_MODEL = WhisperModel(model_size, device="cuda", compute_type="float16")
            except Exception:
                _WHISPER_MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
            _WHISPER_SIZE_LOADED = model_size
        segments, _ = _WHISPER_MODEL.transcribe(str(wav_path), language="zh", beam_size=2, vad_filter=True)
        texts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
        return "，".join(texts)
    except Exception:
        return ""


def _parse_json_lenient(raw_txt: str) -> Optional[Dict[str, Any]]:
    """Resilient JSON extractor that tolerates markdown fences, trailing commas, and unquoted #hashtags."""
    if not raw_txt:
        return None
    txt = raw_txt.strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt)
    m = re.search(r"\{[\s\S]*\}", txt)
    if not m:
        return None
    cand = m.group(0)

    # Attempt 1: strict JSON
    try:
        obj = json.loads(cand)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Attempt 2: repair common LLM JSON quirks (unquoted #hashtags, trailing commas, smart quotes, raw newlines)
    repaired = cand
    repaired = re.sub(r'([\[,]\s*)(#[^\s,\]"\'\uFF0C]+)', r'\1"\2"', repaired)
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    repaired = repaired.replace("\r\n", "\\n").replace("\n", " ")
    try:
        obj = json.loads(repaired)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Attempt 3: regex field extraction for title / hashtags / script_lines
    title_m = re.search(r'"title"\s*:\s*"([^"]+)"', cand)
    lines_m = re.search(r'"script_lines"\s*:\s*\[([\s\S]*?)\]', cand)
    tags_m = re.search(r'"hashtags"\s*:\s*\[([\s\S]*?)\]', cand)
    if title_m or lines_m:
        lines: List[str] = []
        if lines_m:
            lines = [x.strip() for x in re.findall(r'"([^"]+)"', lines_m.group(1)) if x.strip()]
        tags: List[str] = []
        if tags_m:
            tags = [x.strip().strip('"\'') for x in re.split(r"[,，]", tags_m.group(1)) if x.strip().strip('"\'')]
        return {
            "title": title_m.group(1).strip() if title_m else "",
            "hashtags": tags,
            "script_lines": lines,
        }
    return None


def _call_chat_with_fallback(
    client: Any,
    candidate_models: List[str],
    messages: List[Dict[str, Any]],
    max_tokens: int = 500,
    temperature: float = 0.7,
    json_mode: bool = False,
) -> Tuple[str, str, int, int]:
    """Returns (text, model_used, prompt_tokens, completion_tokens). Trips circuit immediately on 429 quota / 401 / 403!"""
    circuit_msg = budget_guard.check_circuit()
    if circuit_msg:
        raise HardQuotaCircuitError(f"熔断保护生效中（已停止重复扣费请求）：{circuit_msg}")

    last_err = None
    seen = []
    for m in candidate_models:
        if not m or m in seen:
            continue
        seen.append(m)
        kwargs: Dict[str, Any] = {
            "model": m,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "extra_body": {"enable_thinking": False},
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = client.chat.completions.create(**kwargs)
            txt = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
            c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
            if txt:
                return txt, m, p_tok, c_tok
        except Exception as e1:
            act = classify_api_error(e1)
            if act in ("OPEN_QUOTA_CIRCUIT", "PAUSE_CREDENTIAL"):
                budget_guard.trip_circuit(str(e1)[:160])
                raise HardQuotaCircuitError(f"API 额度耗尽或密钥鉴权失败，已立即熔断（0次无效重试）：{str(e1)[:150]}") from e1
            # Only retry without optional kwargs on parameter errors, never on quota/auth errors!
            try:
                resp = client.chat.completions.create(
                    model=m,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                txt = (resp.choices[0].message.content or "").strip()
                usage = getattr(resp, "usage", None)
                p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
                if txt:
                    return txt, m, p_tok, c_tok
            except Exception as e2:
                act2 = classify_api_error(e2)
                if act2 in ("OPEN_QUOTA_CIRCUIT", "PAUSE_CREDENTIAL"):
                    budget_guard.trip_circuit(str(e2)[:160])
                    raise HardQuotaCircuitError(f"API 额度耗尽或密钥鉴权失败，已立即熔断：{str(e2)[:150]}") from e2
                last_err = e2
    raise RuntimeError(f"模型调用失败 ({seen}): {last_err}")


def analyze_video_with_qwen_vl(
    video_path: Path,
    work_dir: Path,
    dashscope_api_key: str,
    cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Extracts 4 keyframes and uses Alibaba Qwen multimodal model (e.g. qwen3.8-flash / qwen3.7-plus / qwen-vl-plus)
    to extract BOTH:
      1. Accurate product selling points & original caption meaning
      2. Spatial layout (`product_at_bottom`, `has_old_subtitle`, `old_subtitle_y_pct`) so shoes/floor items
         are never chopped off while old burned-in captions are cleanly blurred/cropped!
    """
    default_layout = {
        "summary": "",
        "has_old_subtitle": True,
        "old_subtitle_y_pct": 0.78,
        "product_at_bottom": False,
        "vl_model_used": "",
    }
    if not dashscope_api_key:
        return default_layout

    frames = extract_keyframes(video_path, work_dir / "keyframes", count=4)
    if not frames:
        return default_layout

    # Stitch 4 keyframes into a single compact 2x2 grid (~45KB) so Qwen-VL responds in ~1.5s!
    from PIL import Image
    imgs = [Image.open(fp).convert("RGB").resize((360, 640)) for fp in frames[:4]]
    while len(imgs) < 4:
        imgs.append(imgs[-1])
    grid = Image.new("RGB", (720, 1280))
    grid.paste(imgs[0], (0, 0))
    grid.paste(imgs[1], (360, 0))
    grid.paste(imgs[2], (0, 640))
    grid.paste(imgs[3], (360, 640))
    grid_path = work_dir / "keyframes" / "grid_2x2.jpg"
    grid.save(str(grid_path), format="JPEG", quality=78)
    b64 = base64.b64encode(grid_path.read_bytes()).decode("ascii")

    from openai import OpenAI
    base_url = resolve_alibaba_base_url(dashscope_api_key, cfg.get("dashscope_base_url", "auto"))
    client = OpenAI(api_key=dashscope_api_key, base_url=base_url, timeout=18.0)

    content_blocks: List[Dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        {
            "type": "text",
            "text": (
                "这是同一款带货短视频按左上、右上、左下、右下拼接的4张关键帧。请分析每个单格画面并严格只输出如下 JSON（不要解释）：\n"
                "{\n"
                '  "summary": "80字内概括商品名称、外观材质特点与展示的真实卖点",\n'
                '  "has_old_subtitle": true或false(单格画面中下部是否有原视频自带的中文硬字幕),\n'
                '  "old_subtitle_y_pct": 0.78(单格画面内原字幕中心距离该单格顶部的高度比例0.0~1.0),\n'
                '  "product_at_bottom": true或false(单格画面底部78%~95%区域是否有核心商品如穿在脚上的鞋子/拖鞋；桌面中上部小摆件填false，鞋子/拖鞋填true)\n'
                "}"
            ),
        },
    ]

    candidates = [
        cfg.get("qwen_vl_model", "qwen3.8-flash"),
        "qwen3.8-flash",
        "qwen3.7-plus",
    ]
    raw_txt, used_m, _, _ = _call_chat_with_fallback(
        client,
        candidates,
        [{"role": "user", "content": content_blocks}],
        max_tokens=320,
        temperature=0.2,
        json_mode=True,
    )

    data = _parse_json_lenient(raw_txt)
    if data:
        try:
            y_pct = float(data.get("old_subtitle_y_pct", 0.78))
            y_pct = max(0.55, min(0.92, y_pct))
            return {
                "summary": str(data.get("summary", "")).strip(),
                "has_old_subtitle": bool(data.get("has_old_subtitle", True)),
                "old_subtitle_y_pct": y_pct,
                "product_at_bottom": bool(data.get("product_at_bottom", False)),
                "vl_model_used": used_m,
            }
        except Exception:
            pass

    default_layout["summary"] = raw_txt[:180]
    default_layout["vl_model_used"] = used_m
    return default_layout


def generate_kuaishou_copy(
    product_meta: Dict[str, str],
    visual_summary: str,
    orig_transcript: str,
    target_sec: float,
    cfg: Dict[str, Any],
    variant_idx: int = 1,
    rng: Optional[random.Random] = None,
) -> Dict[str, Any]:
    """
    Adapts script length seamlessly from 8~10s short videos (3~4 snappy lines)
    up to 45s detailed review videos (8~10 lines), powered by Alibaba Qwen or DeepSeek.
    """
    r = rng or random.Random()
    style_key = str(cfg.get("copy_style") or "").strip()
    if style_key in STYLE_PERSONA_MAP:
        persona = STYLE_PERSONA_MAP[style_key]
    else:
        persona = KUAISHOU_PERSONA_HOOKS[(variant_idx + r.randint(0, 99)) % len(KUAISHOU_PERSONA_HOOKS)]
    track_key = str(cfg.get("ecommerce_track") or "general").strip()
    track_hint = TRACK_HINT_MAP.get(track_key, TRACK_HINT_MAP["general"])

    # Support 7s~42s adaptive duration (e.g. 10s source video -> ~9s punchy 3-line script!)
    target_clamped = max(6.8, min(42.0, target_sec))
    target_chars = max(24, int(round(target_clamped * 4.2)))
    num_lines = max(2, min(11, int(round(target_chars / 12.5))))

    provider = cfg.get("llm_provider", "qwen")
    dashscope_key = (cfg.get("dashscope_api_key") or "").strip()
    deepseek_key = (cfg.get("deepseek_api_key") or "").strip()

    use_ali = (provider == "qwen" and dashscope_key) or (not deepseek_key and dashscope_key)
    use_ds = (provider == "deepseek" and deepseek_key) or (not dashscope_key and deepseek_key)

    if provider != "offline" and (use_ali or use_ds):
        from openai import OpenAI
        if use_ali:
            base_url = resolve_alibaba_base_url(dashscope_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=dashscope_key, base_url=base_url, timeout=35.0)
            candidates = [
                cfg.get("qwen_model", "qwen3.7-plus"),
                "qwen3.8-flash",
                "qwen3.7-plus",
                "qwen-plus",
            ]
        else:
            base_url = cfg.get("deepseek_base_url", "https://api.deepseek.com")
            client = OpenAI(api_key=deepseek_key, base_url=base_url, timeout=35.0)
            candidates = [cfg.get("deepseek_model", "deepseek-chat"), "deepseek-chat"]

        sys_prompt = (
            "你是快手和抖音千万级好物带货短视频金牌口播编导。请根据商品真实信息创作一条100%过原创查重、听起来像真人闺蜜/老铁随口安利的种草口播稿和短标题。\n"
            "严格要求：\n"
            "1. 【去机器感核心】必须用连贯、有呼吸感的生活大白话（适当带“说实话、你看、哇塞、真的、呀、呢”等自然口语词），严禁写成四字/七字电报体或说明书排比句！\n"
            "2. 与原文案用词差异度大于65%（重做吸睛开头钩子），但商品外观和真实功能必须100%一致；\n"
            "3. 严禁出现违禁极限词（如：全网第一、最便宜、绝对、国家级、顶级、100%）；\n"
            f"4. 本条视频目标时长约 {target_clamped:.1f} 秒！全文总字数严格控制在 {target_chars} 字左右，按自然说话气口拆成 {num_lines} 句单行短句（每句 9~14 个字，前后句之间语气要连贯顺畅！）；\n"
            "5. 只输出合法 JSON：\n"
            '{"title": "12到20字吸睛短标题(不含话题和表情)", "hashtags": ["#话题1", "#话题2", "#话题3"], "script_lines": ["连贯口语短句1", "连贯口语短句2"]}'
        )
        user_prompt = (
            f"【风格角度】：{persona}\n"
            f"【类目赛道侧重】：{track_hint}\n"
            f"【商品名称与原标题提示】：{product_meta.get('raw_hint') or product_meta.get('product_name')}\n"
            f"【AI视觉看片提取的真实卖点】：{visual_summary or '实物细节展示'}\n"
            f"【原音频参考(严禁照抄原句)】：{orig_transcript or '请依据画面卖点与商品提示创作'}\n"
            f"【裂变批次种子】：V{variant_idx}-{r.randint(1000,9999)}"
        )

        for attempt in range(2):
            raw_txt, used_m, p_tok, c_tok = _call_chat_with_fallback(
                client,
                candidates,
                [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=550,
                temperature=0.80 if attempt == 0 else 0.45,
                json_mode=True,
            )
            parsed = _parse_json_lenient(raw_txt)
            if parsed:
                lines = [str(x).strip() for x in parsed.get("script_lines", []) if str(x).strip()]
                title = sanitize_filename(str(parsed.get("title", "")).strip(), max_len=26)
                tags = [str(t).strip() for t in parsed.get("hashtags", []) if str(t).strip()]
                tags = [t if t.startswith("#") else f"#{t}" for t in tags][:4]
                if lines and title:
                    return {
                        "title": title,
                        "hashtags": tags or [f"#{product_meta.get('product_name', '好物')}", "#快手好物推荐", "#平价实用好物"],
                        "script_lines": lines,
                        "llm_used": used_m,
                        "prompt_tokens": p_tok,
                        "completion_tokens": c_tok,
                    }

    # Offline fallback (adapts line count to short 10s vs long 40s videos!)
    pname = product_meta.get("product_name", "实用好物")
    pool_lines = [
        f"刚拿到手的这个{pname}，真的太让人惊喜了",
        "颜值在线不说，做工和质感也特别扎实",
        "细节设计特别贴心，日常用起来顺手又舒服",
        "关键价格还特别实在，性价比直接拉满了",
        "平时家里备上一个，幸福感一下子就上来了",
        "喜欢的姐妹趁划算赶紧安排，真不踩雷",
    ]
    chosen_lines = pool_lines[: max(2, min(len(pool_lines), num_lines))]
    return {
        "title": sanitize_filename(f"颜值高又实用的{pname}入手太值了", max_len=26),
        "hashtags": [f"#{pname}", "#快手好物推荐", "#日常好物分享"],
        "script_lines": chosen_lines,
        "llm_used": "offline-template",
    }


    # 2.1V Single-Call Multimodal Vision + Copywriting (cuts LLM round-trips by 50% & reserves micro-yuan budget!)
def analyze_and_write_copy_once(
    video_path: Path,
    work_dir: Path,
    product_meta: Dict[str, str],
    orig_transcript: str,
    target_sec: float,
    cfg: Dict[str, Any],
    creative_id: str,
    variant_idx: int = 1,
    rng: Optional[random.Random] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Combines Qwen-VL 2x2 keyframe visual inspection AND colloquial e-commerce script/title generation
    into ONE single structured multimodal API call with pre-call micro-yuan budget reservation!
    """
    r = rng or random.Random()
    dashscope_key = (cfg.get("dashscope_api_key") or "").strip()
    provider = cfg.get("llm_provider", "qwen")

    default_layout: Dict[str, Any] = {
        "summary": "",
        "has_old_subtitle": True,
        "old_subtitle_y_pct": 0.78,
        "product_at_bottom": cfg.get("ecommerce_track") == "footwear",
        "vl_model_used": "",
    }

    if provider == "qwen" and dashscope_key and cfg.get("enable_qwen_vl", True):
        frames = extract_keyframes(video_path, work_dir / "keyframes", count=4)
        if frames:
            import uuid as _uuid
            from PIL import Image
            from openai import OpenAI

            imgs = [Image.open(fp).convert("RGB").resize((360, 640)) for fp in frames[:4]]
            while len(imgs) < 4:
                imgs.append(imgs[-1])
            grid = Image.new("RGB", (720, 1280))
            grid.paste(imgs[0], (0, 0))
            grid.paste(imgs[1], (360, 0))
            grid.paste(imgs[2], (0, 640))
            grid.paste(imgs[3], (360, 640))
            grid_path = work_dir / "keyframes" / "grid_2x2.jpg"
            grid.save(str(grid_path), format="JPEG", quality=78)
            b64 = base64.b64encode(grid_path.read_bytes()).decode("ascii")

            req_id = f"vl_copy_{creative_id}_{_uuid.uuid4().hex[:8]}"
            upper_micro = estimate_micro_yuan(input_tokens=3000, output_tokens=700, billed_characters=0)
            resv = budget_guard.reserve(
                request_id=req_id,
                creative=creative_id,
                upper_micro=upper_micro,
                stage="vl_copy_once",
                daily_yuan=float(cfg.get("daily_budget_yuan", 60.0)),
                per_creative_yuan=float(cfg.get("per_video_limit_yuan", 0.30)),
            )
            if resv != "RESERVED":
                raise HardQuotaCircuitError(f"预算护栏拦截({resv})：已达到单条或每日预算上限，停止调用云端大模型")

            target_clamped = max(6.8, min(42.0, target_sec))
            target_chars = max(24, int(round(target_clamped * 3.9)))
            num_lines = max(2, min(11, int(round(target_chars / 11.5))))
            style_key = str(cfg.get("copy_style") or "").strip()
            persona = STYLE_PERSONA_MAP.get(style_key) or KUAISHOU_PERSONA_HOOKS[(variant_idx + r.randint(0, 99)) % len(KUAISHOU_PERSONA_HOOKS)]
            track_hint = TRACK_HINT_MAP.get(str(cfg.get("ecommerce_track") or "general").strip(), TRACK_HINT_MAP["general"])

            base_url = resolve_alibaba_base_url(dashscope_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=dashscope_key, base_url=base_url, timeout=24.0)
            prompt_txt = (
                "这是同一款带货短视频按左上、右上、左下、右下拼接的4张关键帧。请一次完成看片布局分析与爆款口播文案创作，严格只输出合法 JSON：\n"
                f"【风格角度】：{persona}\n"
                f"【类目侧重】：{track_hint}\n"
                f"【商品提示】：{product_meta.get('raw_hint') or product_meta.get('product_name')}\n"
                f"【原音频参考(禁照抄)】：{orig_transcript or '依据画面真实细节创作'}\n"
                f"【时长要求】：目标约 {target_clamped:.1f} 秒，总字数约 {target_chars} 字，按自然说话气口拆成 {num_lines} 句单行短句（每句 8~12 字，口语自然，严禁极限违禁词和编造画面未展示的参数）。\n"
                "JSON 格式：\n"
                "{\n"
                '  "summary": "60字内概括画面里真实的商品名称与外观细节",\n'
                '  "has_old_subtitle": true或false,\n'
                '  "old_subtitle_y_pct": 0.78,\n'
                '  "product_at_bottom": true或false(底部78%~95%是否有核心商品如穿在脚上的鞋/拖鞋),\n'
                '  "title": "8到18字吸睛实证短标题(不含话题和表情)",\n'
                '  "hashtags": ["#精准商品名", "#实用好物"],\n'
                '  "script_lines": ["自然口语短句1", "自然口语短句2"]\n'
                "}"
            )
            raw_txt, used_m, p_tok, c_tok = _call_chat_with_fallback(
                client,
                [cfg.get("qwen_vl_model", "qwen3.8-flash"), "qwen3.8-flash", "qwen3.7-plus"],
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            {"type": "text", "text": prompt_txt},
                        ],
                    }
                ],
                max_tokens=680,
                temperature=0.45,
                json_mode=True,
            )
            actual_micro = estimate_micro_yuan(p_tok or 1800, c_tok or 360, 0)
            budget_guard.settle(req_id, actual_micro)

            parsed = _parse_json_lenient(raw_txt)
            if parsed:
                y_pct = max(0.55, min(0.92, float(parsed.get("old_subtitle_y_pct", 0.78) or 0.78)))
                layout = {
                    "summary": str(parsed.get("summary", "")).strip(),
                    "has_old_subtitle": bool(parsed.get("has_old_subtitle", True)),
                    "old_subtitle_y_pct": y_pct,
                    "product_at_bottom": bool(parsed.get("product_at_bottom", False)),
                    "vl_model_used": used_m,
                }
                lines = [str(x).strip() for x in parsed.get("script_lines", []) if str(x).strip()]
                title = sanitize_filename(str(parsed.get("title", "")).strip(), max_len=26)
                tags = [str(t).strip() for t in parsed.get("hashtags", []) if str(t).strip()]
                tags = [t if t.startswith("#") else f"#{t}" for t in tags][:3]
                if lines and title:
                    return layout, {
                        "title": title,
                        "hashtags": tags or [f"#{product_meta.get('product_name', '好物')}", "#平价实用好物"],
                        "script_lines": lines,
                        "llm_used": f"{used_m}(单次合体)",
                    }

    # Fallback path (e.g. DeepSeek text mode or VL disabled)
    layout = default_layout
    if cfg.get("enable_qwen_vl", True) and dashscope_key:
        try:
            layout = analyze_video_with_qwen_vl(video_path, work_dir / "vl_probe", dashscope_key, cfg)
        except HardQuotaCircuitError:
            raise
        except Exception:
            pass
    copy_data = generate_kuaishou_copy(
        product_meta=product_meta,
        visual_summary=layout.get("summary", ""),
        orig_transcript=orig_transcript,
        target_sec=target_sec,
        cfg=cfg,
        variant_idx=variant_idx,
        rng=r,
    )
    return layout, copy_data


def test_api_connections(cfg: Dict[str, Any]) -> Dict[str, str]:
    results: Dict[str, str] = {}
    from openai import OpenAI
    budget_guard.reset_circuit()

    ali_key = (cfg.get("dashscope_api_key") or "").strip()
    if ali_key:
        try:
            base_url = resolve_alibaba_base_url(ali_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=ali_key, base_url=base_url, timeout=15.0)
            txt, used_m, _, _ = _call_chat_with_fallback(
                client,
                [cfg.get("qwen_model", "qwen3.8-flash"), "qwen3.8-flash"],
                [{"role": "user", "content": "回复OK"}],
                max_tokens=12,
                temperature=0.1,
            )
            results["dashscope"] = f"✅ 阿里接口连接成功 (模型: {used_m} | 节点: {base_url.split('//')[-1].split('/')[0]})"
        except Exception as e:
            results["dashscope"] = f"❌ 连接失败: {str(e)[:120]}"
    else:
        results["dashscope"] = "未填写阿里密钥"

    ds_key = (cfg.get("deepseek_api_key") or "").strip()
    if ds_key:
        try:
            client = OpenAI(
                api_key=ds_key,
                base_url=cfg.get("deepseek_base_url", "https://api.deepseek.com"),
                timeout=15.0,
            )
            r = client.chat.completions.create(
                model=cfg.get("deepseek_model", "deepseek-chat"),
                messages=[{"role": "user", "content": "回复OK"}],
                max_tokens=10,
            )
            results["deepseek"] = f"✅ DeepSeek连接成功 ({(r.choices[0].message.content or '').strip()})"
        except Exception as e:
            results["deepseek"] = f"❌ 连接失败: {str(e)[:120]}"
    else:
        results["deepseek"] = "未填写(当前全套使用阿里即可)"

    return results
