import asyncio
import base64
import hashlib
import math
import random
import re
import struct
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .budget_guard import HardQuotaCircuitError, budget_guard, classify_api_error, estimate_micro_yuan
from .config import VOICES_DIR, load_config, resolve_alibaba_base_url, save_config
from .ffmpeg_utils import get_ffmpeg_path, probe_media

# 5 Influencer Personas powered by Alibaba Qwen-Audio-3.0-TTS-Plus (`instruction` free-style voice control!)
QWEN3_INFLUENCER_PERSONAS: Dict[str, Tuple[str, str]] = {
    "girl_excited": (
        "longanlingxin",
        "用抖音和快手年轻活泼好物分享女博主的真实随口聊天语气，充满发现宝藏的惊喜感和闺蜜安利感染力，带真实呼吸感和生活化情绪起伏，语速轻快不拖沓",
    ),
    "crisp_tech": (
        "longanlingxin",
        "用抖音爆款好物测评女博主（类似爽快思思风格）干脆利落、爽朗有网感的口吻，重点卖点重音突出，节奏明快很有说服力",
    ),
    "dongbei_sister": (
        "longanlingxin",
        "用热情爽朗、接地气的北方年轻女生给老铁分享省钱实用好物的唠嗑口吻，真诚实在、感染力极强，语速轻快自然",
    ),
    "cozy_vlog": (
        "longanlingxin",
        "用甜美松弛、亲切自然的居家女生卧室好物开箱分享语气，像和好姐妹面对面聊天一样真实温柔，语速自然流畅",
    ),
    "sunny_guy": (
        "longanlufeng",
        "用阳光开朗、实在接地气的年轻数码家居测评男博主口吻，像朋友真诚推荐便宜好用的东西，语速干脆流利",
    ),
}

KUAISHOU_EDGE_VOICES = [
    "zh-CN-XiaoyiNeural",
    "zh-CN-XiaoxiaoNeural",
    "zh-CN-liaoning-XiaobeiNeural",
    "zh-CN-YunxiNeural",
]

SUBTITLE_STYLE_PRESETS = [
    {
        "name": "classic_white",
        "font": "Microsoft YaHei",
        "fontsize": 64,
        "primary": "&H00FFFFFF",
        "outline_color": "&H00000000",
        "back_color": "&H64000000",
        "border_style": 1,
        "outline": 4.2,
        "shadow": 2.0,
    },
    {
        "name": "ks_warm_yellow",
        "font": "Microsoft YaHei",
        "fontsize": 64,
        "primary": "&H0038EBFF",
        "outline_color": "&H00000000",
        "back_color": "&H70000000",
        "border_style": 1,
        "outline": 4.5,
        "shadow": 2.0,
    },
    {
        "name": "cream_clean",
        "font": "SimHei",
        "fontsize": 62,
        "primary": "&H00D8F6FF",
        "outline_color": "&H00101010",
        "back_color": "&H64000000",
        "border_style": 1,
        "outline": 4.0,
        "shadow": 1.8,
    },
]


def _format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    cs = int(round((s - int(s)) * 100))
    if cs >= 100:
        cs = 99
    return f"{h}:{m:02d}:{int(s):02d}.{cs:02d}"


def _measure_text_px(text: str, font_size: int = 60) -> float:
    try:
        from PIL import ImageFont
        for fp in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
            if Path(fp).is_file():
                return float(ImageFont.truetype(fp, font_size).getlength(text))
    except Exception:
        pass
    return float(sum(font_size if ord(c) > 127 else font_size * 0.56 for c in text))


def _split_by_pixel_width(text: str, font_size: int = 60, max_width_px: float = 840.0) -> List[str]:
    """2.2V P1-02: Guarantees EVERY subtitle clause fits strictly within 80% of 1080px canvas (0 accidental 2-line wrap!)."""
    if _measure_text_px(text, font_size) <= max_width_px or len(text) <= 4:
        return [text]
    # Split cleanly near balanced pixel midpoint
    best_cut = max(2, len(text) // 2)
    left = text[:best_cut].strip()
    right = text[best_cut:].strip()
    out: List[str] = []
    if left:
        out.extend(_split_by_pixel_width(left, font_size, max_width_px))
    if right:
        out.extend(_split_by_pixel_width(right, font_size, max_width_px))
    return out


def _split_into_single_line_clauses(line: str, max_chars: int = 12, font_size: int = 60, max_width_px: float = 840.0) -> List[str]:
    clean = line.strip().rstrip("。，、；,.!！？?～~")
    if not clean:
        return []
    if len(clean) <= max_chars and _measure_text_px(clean, font_size) <= max_width_px:
        return [clean]

    raw_parts = [p.strip() for p in re.split(r"[，；：,;！？!?]+", clean) if p.strip()]
    clauses: List[str] = []
    for part in raw_parts:
        if len(part) <= max_chars and _measure_text_px(part, font_size) <= max_width_px:
            clauses.append(part)
        else:
            sub_parts = [sp.strip() for sp in re.split(r"[、\s]+", part) if sp.strip()]
            buf = ""
            for sp in sub_parts:
                cand = f"{buf}、{sp}" if buf else sp
                if len(cand) <= max_chars and _measure_text_px(cand, font_size) <= max_width_px:
                    buf = cand
                else:
                    if buf:
                        clauses.extend(_split_by_pixel_width(buf, font_size, max_width_px))
                    if len(sp) <= max_chars and _measure_text_px(sp, font_size) <= max_width_px:
                        buf = sp
                    else:
                        pieces = _split_by_pixel_width(sp, font_size, max_width_px)
                        clauses.extend(pieces[:-1])
                        buf = pieces[-1] if pieces else ""
            if buf:
                clauses.extend(_split_by_pixel_width(buf, font_size, max_width_px))
    return clauses or _split_by_pixel_width(clean, font_size, max_width_px)


def _parse_rate_to_float(rate_str: str) -> float:
    m = re.match(r"^([+\-]?\d+(?:\.\d+)?)%$", (rate_str or "+13%").strip())
    if m:
        return max(0.7, min(1.6, 1.0 + float(m.group(1)) / 100.0))
    return 1.13


def _synth_qwen3_tts_plus(
    full_text: str,
    api_key: str,
    configured_base_url: str,
    persona_key: str,
    out_audio: Path,
    rng: random.Random,
    preferred_personas: Optional[List[str]] = None,
) -> List[Tuple[float, float, str]]:
    """
    2.2V P1-02: Calls Alibaba flagship `qwen-audio-3.0-tts-plus`.
    Tries SSE streaming with `word_timestamp_enabled=True` first to capture exact millisecond word timestamps,
    seamlessly falling back to standard HTTP synthesis + RMS breath-valley alignment if endpoint returns non-SSE.
    """
    compat_base = resolve_alibaba_base_url(api_key, configured_base_url)
    host_root = compat_base.split("/compatible-mode")[0].rstrip("/")
    synth_url = f"{host_root}/api/v1/services/audio/tts/SpeechSynthesizer"

    if persona_key == "auto_match":
        valid_pref = [p for p in (preferred_personas or []) if p in QWEN3_INFLUENCER_PERSONAS]
        pool = valid_pref or ["girl_excited", "crisp_tech", "dongbei_sister", "cozy_vlog"]
        p_choice = rng.choice(pool)
    else:
        p_choice = persona_key if persona_key in QWEN3_INFLUENCER_PERSONAS else "girl_excited"

    voice_id, instruction_txt = QWEN3_INFLUENCER_PERSONAS[p_choice]

    # Attempt 1: SSE stream with word-level millisecond timestamps
    sse_headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-DashScope-SSE": "enable",
    }
    sse_payload = {
        "model": "qwen-audio-3.0-tts-plus",
        "input": {
            "text": full_text,
            "voice": voice_id,
            "instruction": instruction_txt,
            "word_timestamp_enabled": True,
        },
        "parameters": {"format": "wav"},
    }
    try:
        word_events: List[Tuple[float, float, str]] = []
        audio_chunks: List[bytes] = []
        final_url = ""
        with httpx.stream("POST", synth_url, headers=sse_headers, json=sse_payload, timeout=45.0) as r_sse:
            if r_sse.status_code == 200 and "event-stream" in (r_sse.headers.get("content-type") or "").lower():
                import json as _json
                for line in r_sse.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw_ev = line[5:].strip()
                    if not raw_ev or raw_ev == "[DONE]":
                        continue
                    try:
                        ev = _json.loads(raw_ev)
                    except Exception:
                        continue
                    out_obj = ev.get("output") or {}
                    a_obj = out_obj.get("audio") or {}
                    if a_obj.get("data"):
                        try:
                            audio_chunks.append(base64.b64decode(a_obj["data"]))
                        except Exception:
                            pass
                    if a_obj.get("url"):
                        final_url = a_obj["url"]
                    sent = out_obj.get("sentence") or {}
                    for w in sent.get("words") or []:
                        bt = float(w.get("begin_time", 0)) / 1000.0
                        et = float(w.get("end_time", 0)) / 1000.0
                        wt = str(w.get("text") or "").strip()
                        if wt and et > bt:
                            word_events.append((bt, et, wt))
                if final_url:
                    dl = httpx.get(final_url, timeout=30.0)
                    dl.raise_for_status()
                    out_audio.write_bytes(dl.content)
                    return word_events
                if audio_chunks and sum(len(c) for c in audio_chunks) > 4000:
                    out_audio.write_bytes(b"".join(audio_chunks))
                    return word_events
    except Exception:
        pass

    # Attempt 2: Standard HTTP synthesis (guaranteed compatible with Token Plan & Pay-As-You-Go)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "qwen-audio-3.0-tts-plus",
        "input": {
            "text": full_text,
            "voice": voice_id,
            "instruction": instruction_txt,
        },
    }
    resp = httpx.post(synth_url, headers=headers, json=payload, timeout=45.0)
    if resp.status_code != 200:
        raise RuntimeError(f"Qwen3-TTS 请求失败 ({resp.status_code}): {resp.text[:220]}")
    data = resp.json()
    audio_info = data.get("output", {}).get("audio", {})
    audio_url = audio_info.get("url", "")
    b64_data = audio_info.get("data", "")
    if audio_url:
        dl = httpx.get(audio_url, timeout=30.0)
        dl.raise_for_status()
        out_audio.write_bytes(dl.content)
    elif b64_data:
        out_audio.write_bytes(base64.b64decode(b64_data))
    else:
        raise RuntimeError(f"Qwen3-TTS 未返回音频地址: {resp.text[:200]}")
    return []


def extract_clean_reference_voice(media_path: Path, out_wav: Path, duration_sec: float = 8.5) -> Path:
    """Extracts a clean 8.5-second 16kHz mono vocal reference clip from any MP4/WAV for 1:1 voice cloning."""
    ffmpeg = get_ffmpeg_path()
    meta = probe_media(media_path)
    start_s = 1.0 if meta["duration"] > 11.0 else 0.2
    dur_s = min(duration_sec, max(3.5, meta["duration"] - start_s - 0.3))
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{start_s:.2f}", "-t", f"{dur_s:.2f}",
        "-i", str(media_path),
        "-vn", "-ac", "1", "-ar", "16000",
        "-af", "highpass=f=85,lowpass=f=7600",
        "-c:a", "pcm_s16le", str(out_wav),
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not out_wav.exists():
        raise RuntimeError("提取参考人声样本失败，请确认原视频包含人声音频。")
    return out_wav


def _synth_siliconflow_zero_shot_clone(
    full_text: str,
    sf_api_key: str,
    ref_media_path: Path,
    speed_ratio: float,
    work_dir: Path,
    out_mp3: Path,
) -> None:
    """
    1:1 Zero-Shot Voice Cloning via SiliconFlow `FunAudioLLM/CosyVoice2-0.5B` Base64 upload (~¥0.01/video).
    """
    ref_wav = work_dir / "clone_ref.wav"
    extract_clean_reference_voice(ref_media_path, ref_wav, duration_sec=8.5)
    file_hash = hashlib.md5(ref_wav.read_bytes()).hexdigest()[:12]

    cfg = load_config()
    cache: Dict[str, str] = dict(cfg.get("cloned_voice_cache") or {})
    voice_uri = cache.get(file_hash, "")

    headers = {
        "Authorization": f"Bearer {sf_api_key}",
        "Content-Type": "application/json",
    }

    if not voice_uri:
        b64_audio = "data:audio/wav;base64," + base64.b64encode(ref_wav.read_bytes()).decode("ascii")
        up_resp = httpx.post(
            "https://api.siliconflow.cn/v1/uploads/audio/voice",
            headers=headers,
            json={
                "model": "FunAudioLLM/CosyVoice2-0.5B",
                "customName": f"ks_{file_hash}",
                "text": "今天来给大家分享一个我刚买到的超实用日常宝藏好物，真的特别惊喜。",
                "audio": b64_audio,
            },
            timeout=35.0,
        )
        if up_resp.status_code != 200:
            raise RuntimeError(f"上传克隆声音样本失败: {up_resp.text[:200]}")
        voice_uri = up_resp.json().get("uri", "")
        if not voice_uri:
            raise RuntimeError(f"克隆未返回音色URI: {up_resp.text[:200]}")
        cache[file_hash] = voice_uri
        save_config({"cloned_voice_cache": cache})

    tts_resp = httpx.post(
        "https://api.siliconflow.cn/v1/audio/speech",
        headers=headers,
        json={
            "model": "FunAudioLLM/CosyVoice2-0.5B",
            "input": full_text,
            "voice": voice_uri,
            "response_format": "mp3",
            "speed": round(max(0.8, min(1.4, speed_ratio)), 2),
        },
        timeout=45.0,
    )
    if tts_resp.status_code != 200:
        raise RuntimeError(f"克隆语音合成失败: {tts_resp.text[:200]}")
    out_mp3.write_bytes(tts_resp.content)


async def _synth_full_edge_with_word_boundaries(
    full_text: str,
    voice: str,
    rate: str,
    out_mp3: Path,
) -> List[Tuple[float, float, str]]:
    import edge_tts

    comm = edge_tts.Communicate(text=full_text, voice=voice, rate=rate, boundary="WordBoundary")
    audio_buf = bytearray()
    word_events: List[Tuple[float, float, str]] = []

    async for chunk in comm.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            audio_buf.extend(chunk["data"])
        elif ctype in ("WordBoundary", "SentenceBoundary"):
            s_sec = chunk["offset"] / 10_000_000.0
            d_sec = chunk["duration"] / 10_000_000.0
            w_txt = chunk.get("text", "")
            if w_txt:
                word_events.append((s_sec, s_sec + d_sec, w_txt))

    if not audio_buf:
        raise RuntimeError("Edge-TTS 未返回音频数据。")
    out_mp3.write_bytes(bytes(audio_buf))
    return word_events


def _synth_full_cosyvoice(full_text: str, api_key: str, model: str, voice: str, speed_ratio: float, out_mp3: Path) -> None:
    import dashscope
    from dashscope.audio.tts_v2 import SpeechSynthesizer

    dashscope.api_key = api_key
    try:
        synthesizer = SpeechSynthesizer(model=model, voice=voice, speech_rate=speed_ratio)
    except TypeError:
        synthesizer = SpeechSynthesizer(model=model, voice=voice)
    audio_bytes = synthesizer.call(full_text)
    if not audio_bytes:
        raise RuntimeError("阿里云百炼 CosyVoice 返回空音频。")
    out_mp3.write_bytes(audio_bytes)


def _synth_full_doubao(
    full_text: str,
    appid: str,
    access_token: str,
    voice_type: str,
    cluster: str,
    speed_ratio: float,
    out_mp3: Path,
) -> None:
    payload = {
        "app": {"appid": appid, "token": access_token, "cluster": cluster or "volcano_tts"},
        "user": {"uid": "ks_video_factory_user"},
        "audio": {
            "voice_type": voice_type,
            "encoding": "mp3",
            "speed_ratio": round(speed_ratio, 2),
            "volume_ratio": 1.0,
            "pitch_ratio": 1.0,
        },
        "request": {
            "reqid": str(uuid.uuid4()),
            "text": full_text,
            "text_type": "plain",
            "operation": "query",
        },
    }
    headers = {"Authorization": f"Bearer;{access_token}", "Content-Type": "application/json"}
    resp = httpx.post("https://openspeech.bytedance.com/api/v1/tts", headers=headers, json=payload, timeout=30.0)
    data = resp.json()
    if resp.status_code != 200 or not data.get("data"):
        raise RuntimeError(f"豆包语音合成失败: {data.get('message') or resp.text[:180]}")
    out_mp3.write_bytes(base64.b64decode(data["data"]))


def _align_clauses_via_breath_valleys(
    clauses: List[str],
    wav_path: Path,
    total_dur: float,
) -> List[Tuple[float, float, str]]:
    """
    Acoustic RMS Breath-Valley Alignment:
    Reads the clean 16-bit mono WAV envelope in 20ms windows and snaps every clause boundary
    directly into the speaker's actual human breath pauses!
    """
    if not clauses:
        return []
    if len(clauses) == 1:
        return [(0.04, max(0.3, total_dur - 0.02), clauses[0])]

    rms_env: List[float] = []
    win_sec = 0.02
    try:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            win_frames = max(1, int(sr * win_sec))
            while True:
                raw = wf.readframes(win_frames)
                if not raw:
                    break
                cnt = len(raw) // 2
                if cnt <= 0:
                    break
                samples = struct.unpack(f"<{cnt}h", raw[: cnt * 2])
                mean_sq = sum(s * s for s in samples) / cnt
                rms_env.append(math.sqrt(mean_sq))
    except Exception:
        rms_env = []

    weights = [max(1.5, len(re.sub(r"[^\w\u4e00-\u9fff]", "", c)) + 0.85) for c in clauses]
    w_sum = sum(weights)

    # Initial proportional split times
    split_times = [0.04]
    acc = 0.0
    usable = max(0.5, total_dur - 0.08)
    for w in weights[:-1]:
        acc += w
        split_times.append(0.04 + usable * (acc / w_sum))
    split_times.append(total_dur)

    # Snap internal split points [1 .. K-1] to lowest RMS breath valley within ±0.48s
    if len(rms_env) > 20:
        n_bins = len(rms_env)
        for k in range(1, len(split_times) - 1):
            est_t = split_times[k]
            prev_t = split_times[k - 1] + 0.32
            next_max_t = split_times[k + 1] - 0.32
            lo_t = max(prev_t, est_t - 0.48)
            hi_t = min(next_max_t, est_t + 0.48)
            if hi_t > lo_t + 0.04:
                lo_bin = max(0, min(n_bins - 1, int(lo_t / win_sec)))
                hi_bin = max(lo_bin, min(n_bins - 1, int(hi_t / win_sec)))
                # Find local minimum penalized slightly by distance from est_t so it doesn't jump across words
                best_b = lo_bin
                best_score = 1e18
                max_rms = max(1.0, max(rms_env[lo_bin : hi_bin + 1]))
                for b in range(lo_bin, hi_bin + 1):
                    dist_pen = abs((b * win_sec) - est_t) * 0.22 * max_rms
                    score = rms_env[b] + dist_pen
                    if score < best_score:
                        best_score = score
                        best_b = b
                split_times[k] = round(best_b * win_sec, 3)

    events: List[Tuple[float, float, str]] = []
    for i, c in enumerate(clauses):
        s_t = split_times[i]
        e_t = (split_times[i + 1] - 0.025) if i < len(clauses) - 1 else min(total_dur + 0.08, split_times[i + 1] + 0.04)
        events.append((max(0.0, s_t), max(s_t + 0.14, e_t), c))
    return events


def _align_clauses_to_word_events(
    clauses: List[str],
    word_events: List[Tuple[float, float, str]],
    wav_path: Path,
    total_dur: float,
) -> List[Tuple[float, float, str]]:
    if len(word_events) < 3:
        return _align_clauses_via_breath_valleys(clauses, wav_path, total_dur)

    char_times: List[Tuple[str, float, float]] = []
    for ws, we, wtxt in word_events:
        clean_w = re.sub(r"[^\w\u4e00-\u9fff]", "", wtxt)
        if not clean_w:
            continue
        c_dur = max(0.01, (we - ws) / len(clean_w))
        for idx, ch in enumerate(clean_w):
            char_times.append((ch, ws + idx * c_dur, ws + (idx + 1) * c_dur))

    if len(char_times) < 3:
        return _align_clauses_via_breath_valleys(clauses, wav_path, total_dur)

    aligned = []
    ptr = 0
    n_chars = len(char_times)
    for clause in clauses:
        pure_c = re.sub(r"[^\w\u4e00-\u9fff]", "", clause)
        c_len = max(1, len(pure_c))
        start_idx = min(ptr, n_chars - 1)
        end_idx = min(n_chars - 1, start_idx + c_len - 1)
        s_t = char_times[start_idx][1]
        e_t = char_times[end_idx][2]
        ptr = min(n_chars, start_idx + c_len)
        aligned.append((s_t, max(s_t + 0.16, e_t), clause))

    final_events: List[Tuple[float, float, str]] = []
    for i, (s_t, e_t, txt) in enumerate(aligned):
        if i < len(aligned) - 1:
            next_s = aligned[i + 1][0]
            e_clean = min(next_s - 0.025, e_t + 0.10)
            if e_clean <= s_t + 0.12:
                e_clean = max(s_t + 0.12, next_s - 0.02)
        else:
            e_clean = min(total_dur + 0.08, e_t + 0.14)
        final_events.append((max(0.0, s_t), max(s_t + 0.12, e_clean), txt))
    return final_events


def synthesize_script_and_subtitles(
    script_lines: List[str],
    work_dir: Path,
    cfg: Dict[str, Any],
    rng: Optional[random.Random] = None,
    margin_v_override: Optional[int] = None,
    source_video_for_clone: Optional[Path] = None,
    preferred_personas: Optional[List[str]] = None,
) -> Tuple[Path, float, Path]:
    r = rng or random.Random()
    work_dir.mkdir(parents=True, exist_ok=True)

    clauses: List[str] = []
    for ln in script_lines:
        if ln and ln.strip():
            clauses.extend(_split_into_single_line_clauses(ln, max_chars=14))
    if not clauses:
        clauses = ["快看看这个超实用的宝藏好物", "入手真的一点不踩雷"]

    spoken_parts: List[str] = []
    for i, c in enumerate(clauses):
        if i == 0 and any(k in c for k in ("吗", "呢", "谁还", "怎么", "难道")):
            spoken_parts.append(c + "？")
        elif i in (0, len(clauses) - 1):
            spoken_parts.append(c + "！")
        else:
            spoken_parts.append(c + "，")
    full_paragraph = "".join(spoken_parts)

    tts_provider = cfg.get("tts_provider", "qwen3_tts")
    rate_str = cfg.get("tts_rate", "+13%")
    speed_float = _parse_rate_to_float(rate_str)

    raw_audio = work_dir / "voice_full_raw"
    word_events: List[Tuple[float, float, str]] = []
    synth_ok = False
    actual_provider = "edge"

    # 0. Alibaba Flagship Qwen-Audio-3.0-TTS-Plus (with pre-call budget reservation & circuit breaker!)
    if tts_provider == "qwen3_tts":
        ali_key = (cfg.get("dashscope_api_key") or "").strip()
        if ali_key and not budget_guard.check_circuit():
            tts_req_id = f"tts_{uuid.uuid4().hex[:10]}"
            billed_chars = sum(2 if ord(ch) > 127 else 1 for ch in full_paragraph)
            upper_micro = estimate_micro_yuan(0, 0, billed_chars + 16)
            resv = budget_guard.reserve(
                request_id=tts_req_id,
                creative=work_dir.name,
                upper_micro=upper_micro,
                stage="qwen3_tts",
                daily_yuan=float(cfg.get("daily_budget_yuan", 60.0)),
                per_creative_yuan=float(cfg.get("per_video_limit_yuan", 0.30)),
            )
            if resv == "RESERVED":
                try:
                    raw_audio = work_dir / "voice_full.wav"
                    word_events = _synth_qwen3_tts_plus(
                        full_text=full_paragraph,
                        api_key=ali_key,
                        configured_base_url=cfg.get("dashscope_base_url", "auto"),
                        persona_key=cfg.get("qwen3_persona", "girl_excited"),
                        out_audio=raw_audio,
                        rng=r,
                        preferred_personas=preferred_personas,
                    )
                    budget_guard.settle(tts_req_id, estimate_micro_yuan(0, 0, billed_chars))
                    synth_ok = True
                    actual_provider = "qwen3_tts"
                except Exception as e:
                    if classify_api_error(e) in ("OPEN_QUOTA_CIRCUIT", "PAUSE_CREDENTIAL"):
                        budget_guard.trip_circuit(str(e)[:150])
                    print(f"[TTS] Qwen3-TTS fallback notice: {e}")
                    synth_ok = False

    # 1. 1:1 Zero-Shot Influencer Voice Cloning (CosyVoice2-0.5B Base64)
    if not synth_ok and tts_provider == "clone_cosy2":
        sf_key = (cfg.get("siliconflow_api_key") or "").strip()
        if sf_key:
            VOICES_DIR.mkdir(parents=True, exist_ok=True)
            bank_files = [p for p in VOICES_DIR.iterdir() if p.suffix.lower() in (".wav", ".mp3", ".mp4", ".m4a")]
            clone_mode = cfg.get("clone_source", "voice_bank")
            ref_target: Optional[Path] = None
            if clone_mode == "current_video" and source_video_for_clone and source_video_for_clone.exists():
                ref_target = source_video_for_clone
            elif bank_files:
                ref_target = r.choice(bank_files)
            elif source_video_for_clone and source_video_for_clone.exists():
                ref_target = source_video_for_clone

            if ref_target is not None:
                raw_audio = work_dir / "voice_full.mp3"
                _synth_siliconflow_zero_shot_clone(
                    full_text=full_paragraph,
                    sf_api_key=sf_key,
                    ref_media_path=ref_target,
                    speed_ratio=speed_float,
                    work_dir=work_dir,
                    out_mp3=raw_audio,
                )
                synth_ok = True
                actual_provider = "clone_cosy2"

    # 2. ByteDance Volcengine Doubao Hot Voices
    if not synth_ok and tts_provider == "doubao":
        appid = (cfg.get("doubao_appid") or "").strip()
        token = (cfg.get("doubao_access_token") or "").strip()
        if appid and token:
            raw_audio = work_dir / "voice_full.mp3"
            _synth_full_doubao(
                full_text=full_paragraph,
                appid=appid,
                access_token=token,
                voice_type=cfg.get("doubao_voice", "zh_female_shuangkuaisisi_emo_v2_mars_bigtts"),
                cluster=cfg.get("doubao_cluster", "volcano_tts"),
                speed_ratio=speed_float,
                out_mp3=raw_audio,
            )
            synth_ok = True
            actual_provider = "doubao"

    # 3. Alibaba Bailian Standard CosyVoice v2
    if not synth_ok and tts_provider == "cosyvoice":
        tts_key = (cfg.get("bailian_tts_api_key") or cfg.get("dashscope_api_key") or "").strip()
        if tts_key and not tts_key.startswith("sk-sp-"):
            try:
                raw_audio = work_dir / "voice_full.mp3"
                _synth_full_cosyvoice(
                    full_text=full_paragraph,
                    api_key=tts_key,
                    model=cfg.get("cosyvoice_model", "cosyvoice-v2"),
                    voice=cfg.get("cosyvoice_voice", "longanhuan"),
                    speed_ratio=speed_float,
                    out_mp3=raw_audio,
                )
                synth_ok = True
                actual_provider = "cosyvoice"
            except Exception:
                synth_ok = False

    # 4. Fallback: Full-Flow Continuous Edge-TTS
    if not synth_ok:
        raw_audio = work_dir / "voice_full.mp3"
        edge_voice_cfg = cfg.get("edge_voice", "zh-CN-XiaoyiNeural")
        chosen_voice = r.choice(KUAISHOU_EDGE_VOICES) if edge_voice_cfg == "random_ks" else edge_voice_cfg
        word_events = asyncio.run(
            _synth_full_edge_with_word_boundaries(full_paragraph, chosen_voice, rate_str, raw_audio)
        )

    # Convert to clean 44.1kHz mono WAV (2.1V Fix F11: ONLY apply atempo when actual_provider == qwen3_tts!)
    ffmpeg = get_ffmpeg_path()
    merged_wav = work_dir / "voice_merged.wav"
    af_filters = ["aresample=44100", "aformat=sample_fmts=s16:channel_layouts=mono"]
    applied_tempo = 1.0
    if actual_provider == "qwen3_tts" and abs(speed_float - 1.0) >= 0.04:
        applied_tempo = round(1.0 + (speed_float - 1.0) * 0.55, 3)
        applied_tempo = max(0.85, min(1.25, applied_tempo))
        af_filters.insert(0, f"atempo={applied_tempo}")

    if word_events and abs(applied_tempo - 1.0) > 1e-3:
        word_events = [(bt / applied_tempo, et / applied_tempo, wt) for bt, et, wt in word_events]

    res = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(raw_audio),
            "-af", ",".join(af_filters),
            str(merged_wav),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    if res.returncode != 0 or not merged_wav.exists():
        raise RuntimeError(f"语音格式转换失败: {(res.stderr or '')[-400:]}")

    total_dur = probe_media(merged_wav)["duration"]
    aligned_events = _align_clauses_to_word_events(clauses, word_events, merged_wav, total_dur)

    style_cfg = cfg.get("subtitle_style", "random_clean")
    if style_cfg == "random_clean":
        st = r.choice(SUBTITLE_STYLE_PRESETS)
    else:
        matched = [p for p in SUBTITLE_STYLE_PRESETS if p["name"] == style_cfg]
        st = matched[0] if matched else SUBTITLE_STYLE_PRESETS[0]

    margin_v = margin_v_override if margin_v_override is not None else r.randint(355, 405)
    out_w = int(cfg.get("target_width", 1080))
    out_h = int(cfg.get("target_height", 1920))

    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {out_w}",
        f"PlayResY: {out_h}",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{st['font']},{st['fontsize']},{st['primary']},&H000000FF,{st['outline_color']},{st['back_color']},"
        f"-1,0,0,0,100,100,1.5,0,{st['border_style']},{st['outline']},{st['shadow']},2,60,60,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for s_t, e_t, clause_txt in aligned_events:
        ass_lines.append(
            f"Dialogue: 0,{_format_ass_time(s_t)},{_format_ass_time(e_t)},Default,,0,0,0,,{clause_txt}"
        )

    ass_path = work_dir / "sub.ass"
    ass_path.write_text("\n".join(ass_lines), encoding="utf-8-sig")

    return merged_wav, total_dur, ass_path
