"""账号档案：带货层级识别 + 账号赛道 + 视频赛道归属（防止串赛道发布）。

- 每个账号目录下保存一个 `_account_meta.json`（账号改名时随目录一起走）。
- 视频的赛道来自：制作时选择的「发布赛道」写入的 `.niche_index.json`，其次是视频所在文件夹名
  （例如 B:\\带货\\宠物\\xxx.mp4 → 宠物）。
- 发布时：账号设置了赛道 → 只发同赛道视频；账号没设赛道 → 只发没标赛道的视频。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

META_FILE = "_account_meta.json"
NICHE_INDEX_FILE = ".niche_index.json"

DEFAULT_NICHES = [
    "宠物", "宠物零食", "零食食品", "家居家电", "家电", "家居日用", "厨房用品", "服饰鞋包",
    "美妆个护", "数码3C", "母婴玩具", "运动户外", "文具办公",
]

# 光合「专注领域」常见写法 → 赛道
_FOCUS_ALIASES = {
    "宠物": "宠物", "萌宠": "宠物",
    "美食": "零食食品", "零食": "零食食品", "食品": "零食食品",
    "家居": "家居家电", "家电": "家居家电", "家装": "家居家电",
    "厨房": "厨房用品",
    "服饰": "服饰鞋包", "穿搭": "服饰鞋包", "时尚": "服饰鞋包", "鞋": "服饰鞋包", "箱包": "服饰鞋包",
    "美妆": "美妆个护", "个护": "美妆个护", "护肤": "美妆个护",
    "数码": "数码3C", "3C": "数码3C", "科技": "数码3C",
    "母婴": "母婴玩具", "亲子": "母婴玩具", "玩具": "母婴玩具",
    "运动": "运动户外", "户外": "运动户外", "健身": "运动户外",
    "文具": "文具办公", "办公": "文具办公", "学习": "文具办公",
}


# ── 赛道列表 ───────────────────────────────────────────────────────────────
def niche_list(cfg: Dict[str, Any]) -> List[str]:
    raw = cfg.get("niches")
    items = raw if isinstance(raw, list) and raw else DEFAULT_NICHES
    out: List[str] = []
    for n in items:
        s = str(n or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def normalize_niche(value: str, niches: List[str]) -> str:
    """把光合「专注领域」或用户输入归一到赛道列表里的名字；对不上就原样返回。"""
    v = re.sub(r"[\s>›＞]+", "", str(value or ""))
    if not v:
        return ""
    if v in niches:
        return v
    for n in niches:
        if v in n or n in v:
            return n
    for k, target in _FOCUS_ALIASES.items():
        if k in v and target in niches:
            return target
    return v


# ── 账号档案读写 ───────────────────────────────────────────────────────────
def load_meta(account_dir: Path) -> Dict[str, Any]:
    p = Path(account_dir) / META_FILE
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_meta(account_dir: Path, updates: Dict[str, Any]) -> Dict[str, Any]:
    d = Path(account_dir)
    d.mkdir(parents=True, exist_ok=True)
    meta = load_meta(d)
    meta.update({k: v for k, v in updates.items()})
    (d / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


# ── 光合主页个人卡片解析 ───────────────────────────────────────────────────
_LEVEL_NOISE_RE = re.compile(r"(?:升级至|达到|到)\s*[Gg]\s*\d+\s*(?:层级)?\s*(?:及以上|以上)?|[Gg]\s*\d+\s*(?:层级)?\s*(?:及以上|以上)")
_LEVEL_RE = re.compile(r"(?<![A-Za-z0-9])[Gg]\s*([0-9])(?![0-9])")
_LOCKED_RE = re.compile(r"尚未解锁分层|未解锁分层|暂未解锁|尚未解锁G")
_BAD_STATUS_RE = re.compile(r"账号(?:异常|受限|违规|处罚|封禁|冻结)|限流|已被处罚")


def _num(s: str) -> Optional[float]:
    s = (s or "").strip()
    if not s:
        return None
    mul = 10000.0 if s.endswith(("万", "w", "W")) else 1.0
    try:
        return float(s.rstrip("万wW")) * mul
    except ValueError:
        return None


def parse_guanghe_profile(card_text: str, page_text: str = "") -> Dict[str, Any]:
    """从光合首页右侧个人卡片文字里解析：逛逛号、粉丝、质量分、专注领域、G层级、账号状态。"""
    t = re.sub(r"[ \t\u00a0]+", " ", card_text or "")
    info: Dict[str, Any] = {}
    m = re.search(r"逛逛号\s*[:：]?\s*(\d{5,})", t)
    if m:
        info["gg_id"] = m.group(1)
    m = re.search(r"粉丝\s*([\d.]+\s*[万wW]?)", t)
    if m:
        v = _num(m.group(1).replace(" ", ""))
        if v is not None:
            info["fans"] = int(v)
    m = re.search(r"质量分\s*(\d+(?:\.\d+)?)", t)
    if m:
        info["quality"] = m.group(1)
    m = re.search(r"专注领域\s*[:：]?\s*([^\s>›＞\n]{1,12})", t)
    if m:
        info["focus"] = m.group(1)
    m = re.search(r"(普通达人|优质达人|[^\s\n]{0,4}达人)", t)
    if m:
        info["role"] = m.group(1)
    if _BAD_STATUS_RE.search(t):
        info["status"] = "异常"
    elif "账号正常" in t:
        info["status"] = "正常"

    # G 层级：先去掉「升级至G2及以上」这类说明文字，再找 G1/G2/G3 徽章
    level: Optional[int] = None
    clean = _LEVEL_NOISE_RE.sub(" ", t)
    m = _LEVEL_RE.search(clean)
    if m:
        level = int(m.group(1))
    elif _LOCKED_RE.search(t):
        level = 0
    if level is None and page_text:
        pclean = _LEVEL_NOISE_RE.sub(" ", page_text)
        m = re.search(r"(?:当前|我的)?(?:层级|分层)\s*[:：]?\s*[Gg]\s*([0-9])(?![0-9])", pclean)
        if m:
            level = int(m.group(1))
        elif _LOCKED_RE.search(page_text):
            level = 0
    if level is not None:
        info["level"] = level
    # 首页商品卡片上的「开通权限可解锁佣金率」= 还没有 CPS 带货权限
    if page_text and "开通权限可解锁佣金率" in page_text:
        info["cps_locked"] = True
    elif page_text:
        info["cps_locked"] = False
    return info


# ── 光合接口数据解析（比读页面文字更准）──────────────────────────────────
# 光合首页 /page/ 会请求：growth.level.get（层级）、gateway.merge（个人卡片）、ce.cps.right.get
# 基础权益页 /page/account/authorityOpen 会请求：checkCpsInvite（商品推广是否开通 + 未满足的条件）
GUANGHE_API_KEYS = {
    "level": "producer.growth.level.get",
    "merge": "creator.gateway.merge",
    "cps_right": "ce.cps.right.get",
    "cps_invite": "commerce/v2/checkCpsInvite",
}


def parse_api_json(text: str) -> Any:
    """解析 mtop 的 JSONP（mtopjsonp12({...})）或普通 JSON。"""
    t = (text or "").strip()
    m = re.match(r"^[\w$.]+\((.*)\)\s*;?\s*$", t, re.S)
    if m:
        t = m.group(1)
    try:
        return json.loads(t)
    except Exception:
        return None


def _find_key(obj: Any, key: str, depth: int = 0) -> Any:
    if depth > 8:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None


def _level_int(v: Any) -> Optional[int]:
    m = re.search(r"(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


def parse_guanghe_api(responses: Dict[str, Any]) -> Dict[str, Any]:
    """responses: {GUANGHE_API_KEYS 的 key: 已解析的 JSON}。返回与 parse_guanghe_profile 同结构的 dict。"""
    info: Dict[str, Any] = {}
    lv_model = _find_key(responses.get("level"), "model")
    if isinstance(lv_model, dict) and lv_model.get("level") is not None:
        lv = _level_int(lv_model.get("level"))
        if lv is not None:
            info["level"] = lv
    head = _find_key(responses.get("merge"), "personHeader")
    if isinstance(head, dict):
        if "level" not in info:
            lv = _level_int((head.get("gLevelInfo") or {}).get("level"))
            if lv is not None:
                info["level"] = lv
        if head.get("fansCount") is not None:
            try:
                info["fans"] = int(float(head["fansCount"]))
            except (TypeError, ValueError):
                pass
        if head.get("producerFirstCategory"):
            info["focus"] = str(head["producerFirstCategory"])
        if head.get("qualityLevel") is not None:
            info["quality"] = str(head["qualityLevel"])
        if head.get("id"):
            info["gg_id"] = str(head["id"])
        if head.get("userNick"):
            info["nick"] = str(head["userNick"]).strip()
    inv = responses.get("cps_invite")
    data = inv.get("data") if isinstance(inv, dict) else None
    if isinstance(data, dict):
        info["cps_open"] = bool(data.get("hasAlreadySign"))
        info["cps_meet"] = bool(data.get("meetMandatoryCondition"))
        unmet = [str(c.get("name") or "") for c in (data.get("conditions") or []) if isinstance(c, dict) and not c.get("meet")]
        info["cps_unmet"] = [u for u in unmet if u]
        if data.get("violation"):
            info["status"] = "异常"
    right = _find_key(responses.get("cps_right"), "hasCommerceRight")
    if right is not None:
        info["commerce_right"] = bool(right)
        if "cps_open" not in info and right:
            info["cps_open"] = True
    return info


def sell_status(meta: Dict[str, Any], min_level: int = 2) -> Dict[str, Any]:
    """根据层级 / 手动设置判断能不能挂车带货。返回 {can_sell, reason}。"""
    override = str(meta.get("sell_override") or "auto")
    if override == "on":
        return {"can_sell": True, "reason": "手动设为可带货"}
    if override == "off":
        return {"can_sell": False, "reason": "手动设为只发作品"}
    if meta.get("status") == "异常":
        return {"can_sell": False, "reason": "账号状态异常"}
    # 平台接口直接说「商品推广已开通」→ 可以带货
    if meta.get("cps_open") is True:
        return {"can_sell": True, "reason": "商品推广已开通"}
    lv = meta.get("level")
    if lv is None:
        return {"can_sell": False, "reason": "未识别层级（点「识别账号等级」）"}
    if int(lv) < int(min_level):
        cur = "未分层" if int(lv) == 0 else f"G{lv}"
        return {"can_sell": False, "reason": f"{cur}，未到 G{min_level}，只发作品不挂车"}
    if meta.get("cps_open") is False:
        if meta.get("cps_meet"):
            return {"can_sell": False, "reason": f"已到 G{lv}，条件已满足，去光合「基础权益」开通商品推广"}
        unmet = "；".join(meta.get("cps_unmet") or [])
        return {"can_sell": False, "reason": f"已到 G{lv}，商品推广未开通" + (f"（未满足：{unmet}）" if unmet else "")}
    if meta.get("cps_locked"):
        return {"can_sell": False, "reason": f"已到 G{lv}，但还没开通 CPS 带货权限"}
    return {"can_sell": True, "reason": f"G{lv} 可带货"}


def profile_summary(meta: Dict[str, Any], min_level: int = 2) -> Dict[str, Any]:
    st = sell_status(meta, min_level)
    lv = meta.get("level")
    checked = meta.get("checked_at")
    return {
        "level": lv,
        "level_label": ("未分层" if lv == 0 else f"G{lv}") if lv is not None else "未识别",
        "can_sell": st["can_sell"],
        "sell_reason": st["reason"],
        "sell_override": meta.get("sell_override") or "auto",
        "niche": meta.get("niche") or "",
        "focus": meta.get("focus") or "",
        "fans": meta.get("fans"),
        "quality": meta.get("quality") or "",
        "gg_id": meta.get("gg_id") or "",
        "role": meta.get("role") or "",
        "acc_status": meta.get("status") or "",
        "checked_at": time.strftime("%m-%d %H:%M", time.localtime(checked)) if checked else "",
    }


# ── 视频赛道 ───────────────────────────────────────────────────────────────
def write_niche_index(out_dir: Path, filenames: List[str], niche: str) -> None:
    niche = (niche or "").strip()
    if not niche or not filenames:
        return
    p = Path(out_dir) / NICHE_INDEX_FILE
    data: Dict[str, str] = {}
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    for fn in filenames:
        data[fn] = niche
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def video_niche(video_path: Path, niches: List[str]) -> str:
    """视频属于哪个赛道：先查制作时写的 .niche_index.json，再看所在文件夹名里有没有赛道名。"""
    vp = Path(video_path)
    for d in (vp.parent, vp.parent.parent):
        idx = d / NICHE_INDEX_FILE
        if idx.is_file():
            try:
                data = json.loads(idx.read_text(encoding="utf-8")) or {}
                n = str(data.get(vp.name) or "").strip()
                if n:
                    return n
            except Exception:
                pass
    # 文件夹名：从最近的一层往上找，取能对上的最长赛道名
    ordered = sorted(niches, key=len, reverse=True)
    aliases = sorted(((k, t) for k, t in _FOCUS_ALIASES.items() if len(k) >= 2 and t in niches), key=lambda x: -len(x[0]))
    for part in list(vp.parent.parts)[::-1][:6]:
        for n in ordered:
            if n and n in part:
                return n
        for k, t in aliases:
            if k in part:
                return t
    return ""


def niche_allows(account_niche: str, vid_niche: str) -> bool:
    a = (account_niche or "").strip()
    v = (vid_niche or "").strip()
    return a == v
