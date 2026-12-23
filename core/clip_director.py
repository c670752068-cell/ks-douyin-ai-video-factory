"""AI 剪辑导演：看完同一商品的全部镜头，一次编排多条不同的带货视频（口播 + 对应镜头）。

千问和反重力共用 prompts/clip_director.md 这一份提示词。一个商品文件夹只调用一次 AI（最多 8 条一批），
挑好的镜头由本地程序剪辑，所以不会每条视频都消耗额度。
"""
import base64
import json
import re
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import antigravity_cli
from .asr_llm import STYLE_PERSONA_MAP, _call_chat_with_fallback, _parse_json_lenient, resolve_platform_tone, resolve_project_brief, resolve_prompt_profile, sanitize_filename
from .budget_guard import HardQuotaCircuitError, budget_guard, estimate_micro_yuan
from .config import BASE_DIR, resolve_alibaba_base_url
from .ffmpeg_utils import get_ffmpeg_path

PROMPT_PATH = BASE_DIR / "prompts" / "clip_director.md"
ROLES = ("hook", "scene", "feature", "detail", "result", "package", "unusable")
MAX_SHOTS = 48
SHEET_COLS, SHEET_ROWS = 4, 3
CELL_W, CELL_H = 270, 480
VIDEOS_PER_CALL = 8
MIN_CLIP = 0.8

Clip = Tuple[Path, float, float]

_STR = {"type": "string"}
PLAN_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "has_old_subtitle": {"type": "boolean"},
        "shortage": _STR,
        "shots": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": _STR, "role": {"type": "string", "enum": list(ROLES)}, "score": {"type": "number"}, "desc": _STR},
                "required": ["id", "role", "score", "desc"],
            },
        },
        "videos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": _STR,
                    "hashtags": {"type": "array", "items": _STR},
                    "lines": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"text": _STR, "shots": {"type": "array", "items": _STR}},
                            "required": ["text", "shots"],
                        },
                    },
                },
                "required": ["title", "hashtags", "lines"],
            },
        },
    },
    "required": ["has_old_subtitle", "shortage", "shots", "videos"],
}

_BANNED_RE = re.compile(r"最便宜|最低价|全网最低|第一名|销量第一|顶级|国家级|绝对|根治|100%|百分百|永久")


class ShortageError(RuntimeError):
    """素材不够再做一条不重样的视频。"""


def sample_shots(clip_pool: List[Clip], limit: int = MAX_SHOTS) -> List[Dict[str, Any]]:
    """每个素材视频轮流取镜头，凑够 limit 个，避免一个长视频占满总表。"""
    by_video: Dict[Path, List[Clip]] = {}
    for clip in clip_pool:
        if clip[2] - clip[1] >= MIN_CLIP:
            by_video.setdefault(clip[0], []).append(clip)
    picked: List[Clip] = []
    col = 0
    while len(picked) < limit and any(col < len(v) for v in by_video.values()):
        for clips in by_video.values():
            if col < len(clips) and len(picked) < limit:
                picked.append(clips[col])
        col += 1
    order = {vp: i for i, vp in enumerate(by_video)}
    picked.sort(key=lambda c: (order[c[0]], c[1]))
    return [{"id": f"S{i:03d}", "clip": c, "dur": round(c[2] - c[1], 2)} for i, c in enumerate(picked, start=1)]


def make_contact_sheets(shots: List[Dict[str, Any]], out_dir: Path) -> List[Path]:
    from PIL import Image, ImageDraw, ImageFont

    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_path()

    def grab(shot: Dict[str, Any]) -> Optional[Path]:
        vp, s, e = shot["clip"]
        jpg = out_dir / f"_{shot['id']}.jpg"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{(s + e) / 2:.3f}", "-i", str(vp), "-frames:v", "1",
             "-vf", f"scale={CELL_W}:{CELL_H}:force_original_aspect_ratio=decrease,pad={CELL_W}:{CELL_H}:(ow-iw)/2:(oh-ih)/2", "-q:v", "4", str(jpg)],
            capture_output=True, timeout=60,
        )
        return jpg if jpg.exists() else None

    with ThreadPoolExecutor(max_workers=4) as ex:
        frames = list(ex.map(grab, shots))

    font = ImageFont.load_default(size=30)
    per = SHEET_COLS * SHEET_ROWS
    sheets: List[Path] = []
    for n, start in enumerate(range(0, len(shots), per), start=1):
        chunk = list(zip(shots, frames))[start:start + per]
        rows = -(-len(chunk) // SHEET_COLS)
        sheet = Image.new("RGB", (SHEET_COLS * CELL_W, rows * CELL_H), "black")
        draw = ImageDraw.Draw(sheet)
        for i, (shot, jpg) in enumerate(chunk):
            x, y = (i % SHEET_COLS) * CELL_W, (i // SHEET_COLS) * CELL_H
            if jpg:
                with Image.open(jpg) as im:
                    sheet.paste(im.convert("RGB"), (x, y))
                jpg.unlink()
            label = f"{shot['id']} {shot['dur']:.1f}s"
            draw.rectangle([x, y, x + draw.textlength(label, font=font) + 14, y + 42], fill="black")
            draw.text((x + 7, y + 4), label, font=font, fill="yellow")
        path = out_dir / f"sheet_{n}.jpg"
        sheet.save(path, "JPEG", quality=82)
        sheets.append(path)
    return sheets


def build_prompt(product: str, n_videos: int, target_sec: float, cfg: Dict[str, Any], used_hooks: List[str], video_path: Optional[Path] = None, work_folder: Optional[Path] = None) -> str:
    profile = resolve_prompt_profile(cfg, product_meta={"product_name": product}, video_path=video_path)
    brief, _ = resolve_project_brief(cfg, video_path=video_path, work_folder=work_folder)
    values = {
        "N_VIDEOS": str(n_videos),
        "PRODUCT": product or "请按画面判断",
        "PERSONA": STYLE_PERSONA_MAP.get(str(cfg.get("copy_style") or "").strip(), STYLE_PERSONA_MAP["seed_grass"]),
        "TRACK": f"{profile['label']}：{profile['selling_focus']}",
        "AUDIENCE": profile["audience_tone"],
        "COMPLIANCE": profile["compliance_rules"],
        "PLATFORM": resolve_platform_tone(cfg)[2],
        "BRIEF": f"【本商品专属要点（最高优先级，口播和标题必须围绕它写）】{brief}" if brief else "",
        "TARGET_SEC": f"{target_sec:.0f}",
        "TARGET_CHARS": str(max(24, int(round(target_sec * 4.6)))),
        "USED_HOOKS": "【已经用过的开头，不要重复】" + "；".join(used_hooks) if used_hooks else "",
    }
    text = PROMPT_PATH.read_text(encoding="utf-8")
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def _ask_antigravity(prompt: str, sheets: List[Path], cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    model = str(cfg.get("antigravity_model") or antigravity_cli.DEFAULT_MODEL)
    task = f"先打开并看完当前文件夹里的这些图片：{'、'.join(p.name for p in sheets)}。只用查看图片的工具，不要修改文件，不要运行命令，不要调用 MCP 或其他外部工具。\n\n{prompt}"
    for attempt in (1, 2):
        try:
            return antigravity_cli.run_json_task(task, PLAN_SCHEMA, sheets[0].parent, model=model), f"反重力 {model}"
        except antigravity_cli.AntigravityError as e:
            # 偶尔会去调用没授权的工具而被 agy 拦下，再问一次通常就好；没登录、没额度这类重试没用
            if e.kind != "failed" or attempt == 2:
                raise
    raise AssertionError("unreachable")


def _ask_qwen(prompt: str, sheets: List[Path], cfg: Dict[str, Any], n_videos: int) -> Tuple[Dict[str, Any], str]:
    from openai import OpenAI

    key = (cfg.get("dashscope_api_key") or "").strip()
    if not key:
        raise RuntimeError("没有填写千问 API Key")
    req_id = f"director_{uuid.uuid4().hex}"
    resv = budget_guard.reserve(
        request_id=req_id,
        creative=req_id,
        upper_micro=estimate_micro_yuan(4000 + 2500 * len(sheets), 8000, 0),
        stage="clip_director",
        daily_yuan=float(cfg.get("daily_budget_yuan", 60.0)),
        # 一次调用服务 n_videos 条视频，所以上限按条数折算
        per_creative_yuan=float(cfg.get("per_video_limit_yuan", 0.30)) * n_videos,
    )
    if resv != "RESERVED":
        raise HardQuotaCircuitError(f"预算护栏拦截({resv})：已达到预算上限，停止调用云端大模型")
    content: List[Dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode("ascii")}} for p in sheets
    ]
    content.append({"type": "text", "text": prompt + "\n\nJSON 结构（JSON Schema）：\n" + json.dumps(PLAN_SCHEMA, ensure_ascii=False)})
    client = OpenAI(api_key=key, base_url=resolve_alibaba_base_url(key, cfg.get("dashscope_base_url", "auto")), timeout=180.0)
    text, used, p_tok, c_tok = _call_chat_with_fallback(
        client,
        [cfg.get("qwen_vl_model", "qwen3.8-flash"), "qwen3.7-plus"],
        [{"role": "user", "content": content}],
        max_tokens=8000,
        temperature=0.5,
        json_mode=True,
    )
    budget_guard.settle(req_id, estimate_micro_yuan(p_tok, c_tok, 0))
    return _parse_json_lenient(text) or {}, used


def clean_plan(data: Dict[str, Any], shots: List[Dict[str, Any]]) -> Dict[str, Any]:
    """去掉不存在、不能用和重复的镜头；镜头或口播不够的视频整条丢弃。"""
    info: Dict[str, Dict[str, Any]] = {}
    known = {s["id"] for s in shots}
    for row in data.get("shots") or []:
        if isinstance(row, dict) and row.get("id") in known and row.get("role") in ROLES:
            info[row["id"]] = row
    usable = {sid for sid, row in info.items() if row["role"] != "unusable"}
    videos = []
    openings = set()
    for v in data.get("videos") or []:
        if not isinstance(v, dict):
            continue
        seen: set = set()
        lines = []
        for ln in v.get("lines") or []:
            text = str((ln or {}).get("text") or "").strip()
            if not text or _BANNED_RE.search(text):
                continue
            ids = []
            for sid in ln.get("shots") or []:
                if sid in usable and sid not in seen:
                    seen.add(sid)
                    ids.append(sid)
            lines.append({"text": text, "shots": ids})
        title = sanitize_filename(_BANNED_RE.sub("", str(v.get("title") or "")).strip(), max_len=26)
        opening = next((sid for ln in lines for sid in ln["shots"]), None)
        if len(lines) < 3 or len(seen) < 3 or not v.get("title") or (opening, lines[0]["text"]) in openings:
            continue
        openings.add((opening, lines[0]["text"]))
        tags = [("#" + str(t).strip().lstrip("#")) for t in v.get("hashtags") or [] if str(t).strip().lstrip("#")][:3]
        videos.append({"title": title, "hashtags": tags, "lines": lines})
    return {
        "videos": videos,
        "roles": {sid: row["role"] for sid, row in info.items()},
        "scores": {sid: float(row.get("score") or 0) for sid, row in info.items()},
        "has_old_subtitle": bool(data.get("has_old_subtitle", True)),
        "shortage": str(data.get("shortage") or "").strip(),
        "rejected": len(info) - len(usable),
    }


def _spare_rank(sid: str, line_shots: List[str], by_id: Dict[str, Dict[str, Any]], roles: Dict[str, str]) -> int:
    videos = {by_id[x]["clip"][0] for x in line_shots}
    kinds = {roles.get(x) for x in line_shots}
    return -2 * (roles.get(sid) in kinds) - (by_id[sid]["clip"][0] in videos)


def clips_for_video(video: Dict[str, Any], plan: Dict[str, Any], shots: List[Dict[str, Any]], target_sec: float) -> List[Clip]:
    """按每句口播的字数分配时长，依次放入指定镜头；不够长时补同一商品里没用过的高分镜头。"""
    by_id = {s["id"]: s for s in shots}
    planned = [sid for ln in video["lines"] for sid in ln["shots"]]
    spare = sorted(
        (sid for sid, role in plan["roles"].items() if role != "unusable" and sid not in planned),
        key=lambda sid: -plan["scores"].get(sid, 0),
    )
    total_chars = sum(len(ln["text"]) for ln in video["lines"])
    out: List[Clip] = []
    need = 0.0
    for ln in video["lines"]:
        need += target_sec * len(ln["text"]) / total_chars
        queue = list(ln["shots"])
        while need >= MIN_CLIP and (queue or spare):
            if queue:
                sid = queue.pop(0)
            else:
                # 补镜头时优先选同一段素材、同一类画面的，让画面和这句口播对得上
                sid = min(spare, key=lambda x: _spare_rank(x, ln["shots"], by_id, plan["roles"]))
                spare.remove(sid)
            vp, s, e = by_id[sid]["clip"]
            take = min(e - s, need)
            if 0 < need - take < MIN_CLIP and take - MIN_CLIP >= MIN_CLIP and queue:
                take -= MIN_CLIP  # 给下一个指定镜头留够一个最短镜头的时间
            out.append((vp, round(s, 3), round(s + take, 3)))
            need -= take
    return out


class ClipDirector:
    """一个商品文件夹的编排结果，供多个制作线程共用。"""

    def __init__(self, clip_pool: List[Clip], product: str, total_videos: int, target_sec: float, work_dir: Path, cfg: Dict[str, Any], log: Callable[[str], None], work_folder: Optional[Path] = None) -> None:
        self.shots = sample_shots(clip_pool)
        self.product, self.total, self.target_sec = product, total_videos, target_sec
        self.work_dir, self.cfg, self.log, self.work_folder = work_dir, cfg, log, work_folder
        self._lock = threading.Lock()
        self._sheets: List[Path] = []
        self._jobs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        self._error: Optional[Exception] = None
        self._exhausted = ""
        self.used_model = ""

    def _ask(self, n: int) -> Dict[str, Any]:
        prompt = build_prompt(self.product, n, self.target_sec, self.cfg, [v["lines"][0]["text"] for v, _ in self._jobs], self.shots[0]["clip"][0], self.work_folder)
        if self.cfg.get("director_provider") == "antigravity":
            try:
                data, self.used_model = _ask_antigravity(prompt, self._sheets, self.cfg)
                return data
            except antigravity_cli.AntigravityError as e:
                if not (self.cfg.get("dashscope_api_key") or "").strip():
                    raise
                self.log(f"⚠️ {e}；这个商品改用千问编排")
        data, self.used_model = _ask_qwen(prompt, self._sheets, self.cfg, n)
        return data

    def get(self, index: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """返回第 index 条（从 0 开始）的 (视频编排, 所属方案)。"""
        with self._lock:
            if self._error:
                raise self._error
            while len(self._jobs) <= index and not self._exhausted:
                want = min(VIDEOS_PER_CALL, self.total - len(self._jobs))
                try:
                    if len(self.shots) < 3:
                        raise ShortageError("可用镜头不到 3 个，请多放几段素材")
                    if not self._sheets:
                        self._sheets = make_contact_sheets(self.shots, self.work_dir)
                    self.log(f"🎬 AI 正在看【{self.product}】的 {len(self.shots)} 个镜头，编排 {want} 条视频…")
                    plan = clean_plan(self._ask(want), self.shots)
                except Exception as e:
                    self._error = e
                    raise
                self._jobs.extend((v, plan) for v in plan["videos"][:want])
                note = f"，{plan['rejected']} 个镜头不能用（水印、模糊或商品不符）" if plan["rejected"] else ""
                self.log(f"🎬 {self.used_model} 给出 {len(plan['videos'][:want])} 条编排{note}")
                if len(plan["videos"]) < want:
                    self._exhausted = plan["shortage"] or "现有镜头做不出更多不重样的视频"
            if index < len(self._jobs):
                return self._jobs[index]
            raise ShortageError(f"素材只够做 {len(self._jobs)} 条不重样的视频：{self._exhausted}")
