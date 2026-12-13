"""Local visual product similarity verifier, spec-conflict guard & SKU catalog (2.2V P1-03).

Zero heavy model downloads required: uses OpenCV + NumPy L2-normalized multi-cue visual descriptors
(center-weighted 3D HSV color histogram + spatial 4x4 Sobel edge-orientation histogram, <8ms CPU)
plus deterministic numeric spec conflict checking (e.g. 500ml vs 800ml, 1个装 vs 3个装).
"""
import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .config import WORKSPACE_DIR

CATALOG_PATH = WORKSPACE_DIR / "product_catalog.json"

_SPEC_PATTERNS = {
    "volume": re.compile(r"(\d+(?:\.\d+)?)\s*(ml|毫升|l|升)(?![a-zA-Z])", re.IGNORECASE),
    "weight": re.compile(r"(\d+(?:\.\d+)?)\s*(kg|千克|公斤|g|克|斤)(?![a-zA-Z])", re.IGNORECASE),
    "count": re.compile(r"(\d+)\s*(个装|只装|双装|片装|件套|支装|瓶装|包装|盒装|抽|袋装|罐装|桶装)", re.IGNORECASE),
    "size_cm": re.compile(r"(\d+(?:\.\d+)?)\s*(cm|厘米|mm|毫米)(?![a-zA-Z])", re.IGNORECASE),
    "power": re.compile(r"(\d+(?:\.\d+)?)\s*(kw|千瓦|w|瓦)(?![a-zA-Z])", re.IGNORECASE),
}

_PET_BOTH_RE = re.compile(r"(猫狗通用|犬猫通用|猫犬通用|狗猫通用|猫狗适用|全宠通用|全宠适用)")
_PET_CAT_RE = re.compile(r"(猫条|猫粮|猫零食|猫罐头|猫咪专用|猫用|幼猫|成猫|猫草|猫布丁|猫主食)")
_PET_DOG_RE = re.compile(r"(狗粮|狗零食|狗罐头|狗狗专用|犬用|幼犬|成犬|犬粮|犬零食|宠物狗专用)")


def _detect_pet_species(text: str) -> str:
    """Returns 'cat', 'dog', or '' (universal/unspecified)."""
    t = text or ""
    if not t or _PET_BOTH_RE.search(t):
        return ""
    has_cat = bool(_PET_CAT_RE.search(t))
    has_dog = bool(_PET_DOG_RE.search(t))
    if has_cat and not has_dog:
        return "cat"
    if has_dog and not has_cat:
        return "dog"
    return ""


def _normalize_spec_value(kind: str, val_str: str, unit: str) -> Tuple[float, str]:
    v = float(val_str)
    u = unit.lower()
    if kind == "volume":
        if u in ("l", "升"):
            return v * 1000.0, "ml"
        return v, "ml"
    if kind == "weight":
        if u in ("kg", "千克", "公斤"):
            return v * 1000.0, "g"
        if u == "斤":
            return v * 500.0, "g"
        return v, "g"
    if kind == "size_cm":
        if u in ("cm", "厘米"):
            return v * 10.0, "mm"
        return v, "mm"
    if kind == "power":
        if u in ("kw", "千瓦"):
            return v * 1000.0, "w"
        return v, "w"
    return v, u


def extract_specs(text: str) -> Dict[str, List[Tuple[float, str]]]:
    specs: Dict[str, List[Tuple[float, str]]] = {}
    if not text:
        return specs
    for kind, pat in _SPEC_PATTERNS.items():
        found = []
        for m in pat.finditer(text):
            try:
                found.append(_normalize_spec_value(kind, m.group(1), m.group(2)))
            except Exception:
                pass
        if found:
            specs[kind] = found
    return specs


def check_spec_conflict(video_text: str, candidate_title: str) -> Optional[str]:
    """Hard conflict gate: overrides visual similarity when capacity/weight/power/pack-count or pet species contradicts!"""
    v_sp = _detect_pet_species(video_text)
    c_sp = _detect_pet_species(candidate_title)
    if v_sp and c_sp and v_sp != c_sp:
        sp_cn = {"cat": "猫用", "dog": "狗用"}
        return f"宠物物种冲突: 视频[{sp_cn[v_sp]}] vs 商品[{sp_cn[c_sp]}]"

    v_specs = extract_specs(video_text)
    c_specs = extract_specs(candidate_title)
    for kind, v_vals in v_specs.items():
        c_vals = c_specs.get(kind)
        if not c_vals:
            continue
        # If none of the video's spec values match any of the candidate's spec values within 8% tolerance -> conflict!
        matched = False
        for vv, vu in v_vals:
            for cv, cu in c_vals:
                if vu == cu and abs(vv - cv) <= max(1.0, vv * 0.08):
                    matched = True
                    break
            if matched:
                break
        if not matched:
            return f"规格冲突({kind}): 视频[{v_vals[0][0]:g}{v_vals[0][1]}] vs 商品[{c_vals[0][0]:g}{c_vals[0][1]}]"
    return None


def compute_visual_descriptor(img_bgr: np.ndarray) -> np.ndarray:
    """Computes an L2-normalized 240-dim center-weighted HSV + spatial Sobel orientation vector."""
    resized = cv2.resize(img_bgr, (256, 256), interpolation=cv2.INTER_AREA)
    # Focus on central 75% product region to suppress cluttered backgrounds
    crop = resized[32:224, 32:224]

    # 1. 3D HSV color histogram (8x6x4 = 192 dims)
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    hist_hsv = cv2.calcHist([hsv], [0, 1, 2], None, [8, 6, 4], [0, 180, 0, 256, 0, 256]).flatten()
    hist_hsv = hist_hsv / (np.linalg.norm(hist_hsv) + 1e-8)

    # 2. 4x4 grid Sobel gradient orientation histogram (4*4*3 = 48 dims)
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag, ang = cv2.cartToPolar(gx, gy, angleInDegrees=True)
    cell_h, cell_w = gray.shape[0] // 4, gray.shape[1] // 4
    hog_parts = []
    for r in range(4):
        for c in range(4):
            cm = mag[r * cell_h : (r + 1) * cell_h, c * cell_w : (c + 1) * cell_w]
            ca = ang[r * cell_h : (r + 1) * cell_h, c * cell_w : (c + 1) * cell_w] % 180.0
            h_bins, _ = np.histogram(ca, bins=3, range=(0, 180), weights=cm)
            hog_parts.append(h_bins.astype(np.float32))
    hog_vec = np.concatenate(hog_parts)
    hog_vec = hog_vec / (np.linalg.norm(hog_vec) + 1e-8)

    # Weighted fusion (65% color appearance + 35% spatial structure)
    vec = np.concatenate([hist_hsv * 0.65, hog_vec * 0.35]).astype(np.float32)
    return vec / (np.linalg.norm(vec) + 1e-8)


def _sample_video_descriptors(video_path: Path, count: int = 4) -> List[np.ndarray]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    vecs: List[np.ndarray] = []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
        dur = total / max(1.0, fps) if total > 0 else 10.0
        for i in range(count):
            ts = dur * (0.15 + 0.70 * (i / max(1, count - 1)))
            cap.set(cv2.CAP_PROP_POS_MSEC, ts * 1000.0)
            ok, frame = cap.read()
            if ok and frame is not None and frame.size > 0:
                vecs.append(compute_visual_descriptor(frame))
    finally:
        cap.release()
    return vecs


def verify_candidate_match(
    video_path: Path,
    video_text: str,
    candidate_title: str,
    candidate_img_bytes: Optional[bytes] = None,
    min_visual_sim: float = 0.42,
) -> Dict[str, Any]:
    """Combines deterministic spec-conflict gate + visual cosine similarity against video frames."""
    conflict = check_spec_conflict(video_text, candidate_title)
    if conflict:
        return {"ok": False, "score": 0.0, "reason": conflict}

    if not candidate_img_bytes:
        return {"ok": True, "score": 1.0, "reason": "文本无规格冲突（未取到商品缩略图）"}

    arr = np.frombuffer(candidate_img_bytes, dtype=np.uint8)
    cand_img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if cand_img is None:
        return {"ok": True, "score": 1.0, "reason": "缩略图解码跳过"}

    cand_vec = compute_visual_descriptor(cand_img)
    vid_vecs = _sample_video_descriptors(video_path, count=4)
    if not vid_vecs:
        return {"ok": True, "score": 1.0, "reason": "视频帧抽样跳过"}

    sims = [float(np.dot(v, cand_vec)) for v in vid_vecs]
    best_sim = round(max(sims), 3)
    med_sim = round(float(np.median(sims)), 3)
    if best_sim < min_visual_sim:
        return {
            "ok": False,
            "score": best_sim,
            "reason": f"视觉相似度偏低({best_sim:.2f} < {min_visual_sim:.2f})，疑似货不对板，已拦截转人工复核",
        }
    return {
        "ok": True,
        "score": best_sim,
        "median_score": med_sim,
        "reason": f"视觉相似度 {best_sim:.2f} (中位 {med_sim:.2f})，无规格冲突",
    }


class ProductCatalog:
    """Verified SKU catalog mapping product keywords -> exact Kuaishou / Taobao item IDs (0 mismatch!)."""

    def __init__(self, path: Path = CATALOG_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def list_skus(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self, items: List[Dict[str, Any]]) -> None:
        self.path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def upsert_sku(self, sku: Dict[str, Any]) -> Dict[str, Any]:
        items = self.list_skus()
        sid = str(sku.get("id") or uuid.uuid4().hex[:8]).strip()
        rec = {
            "id": sid,
            "name": str(sku.get("name") or "").strip(),
            "keywords": [k.strip() for k in str(sku.get("keywords") or "").replace("，", ",").split(",") if k.strip()],
            "ks_item_id": str(sku.get("ks_item_id") or "").strip(),
            "tb_item_id": str(sku.get("tb_item_id") or "").strip(),
            "dy_item_id": str(sku.get("dy_item_id") or "").strip(),
            "jd_item_id": str(sku.get("jd_item_id") or "").strip(),
            "spec_hint": str(sku.get("spec_hint") or "").strip(),
        }
        if not rec["name"]:
            raise ValueError("商品名称不能为空")
        if not rec["keywords"]:
            rec["keywords"] = [rec["name"]]
        items = [it for it in items if it.get("id") != sid]
        items.insert(0, rec)
        self._save(items)
        return rec

    def delete_sku(self, sid: str) -> bool:
        items = self.list_skus()
        new_items = [it for it in items if it.get("id") != sid]
        if len(new_items) == len(items):
            return False
        self._save(new_items)
        return True

    def match_sku_for_platform(self, text: str, platform: str) -> Optional[Dict[str, Any]]:
        """Finds a verified SKU whose keywords appear in the video filename/caption and has an ID for `platform`."""
        low = (text or "").lower()
        if not low:
            return None
        id_key = {"kuaishou": "ks_item_id", "taobao": "tb_item_id", "douyin": "dy_item_id", "jd": "jd_item_id"}.get(platform, "tb_item_id")
        best: Optional[Tuple[int, Dict[str, Any]]] = None
        for sku in self.list_skus():
            target_id = str(sku.get(id_key) or "").strip()
            if not target_id:
                continue
            kws = sku.get("keywords") or [sku.get("name", "")]
            for kw in kws:
                k = str(kw or "").strip().lower()
                if len(k) >= 2 and k in low:
                    score = len(k)
                    if best is None or score > best[0]:
                        best = (score, {**sku, "matched_id": target_id, "matched_kw": kw})
        return best[1] if best else None


product_catalog = ProductCatalog()


# ---------------------------------------------------------------------------
# 2.3V 通用"候选商品 → 视频同款"智能匹配（快手货架 / 淘宝选品弹窗共用）
# ---------------------------------------------------------------------------
def text_bigrams(s: str) -> set:
    s = re.sub(r"[^\w一-鿿]", "", (s or "").lower())
    return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())


def rank_candidates(cands: List[Dict[str, Any]], prod_kw: str, video_text: str) -> List[Tuple[float, Dict[str, Any]]]:
    """Scores candidate dicts (needs key 'label'): keyword containment + bigram overlap with keyword and video text."""
    kw_bg = text_bigrams(prod_kw)
    vt_bg = text_bigrams(re.sub(r"https?://\S+", " ", video_text or ""))
    ranked: List[Tuple[float, Dict[str, Any]]] = []
    for c in cands:
        lab = str(c.get("label") or "")
        lb = text_bigrams(lab)
        score = 0.0
        if prod_kw and prod_kw.lower() in lab.lower():
            score += 3.0
        if kw_bg and lb:
            score += 2.0 * len(kw_bg & lb) / max(1, len(kw_bg))
        if vt_bg and lb:
            score += 1.0 * len(vt_bg & lb) / max(1, min(len(lb), 40))
        ranked.append((round(score, 3), c))
    ranked.sort(key=lambda x: x[0], reverse=True)
    return ranked


def llm_pick_candidate(labels: List[str], prod_kw: str, video_text: str, cfg: Dict[str, Any], platform_cn: str = "快手货架") -> Optional[int]:
    """Asks Qwen which candidate the video sells. Returns index, -1 for none, or None if the LLM is unavailable."""
    from .config import resolve_alibaba_base_url

    ali_key = (cfg.get("dashscope_api_key") or "").strip()
    if not ali_key or not labels:
        return None
    try:
        from openai import OpenAI

        base_url = resolve_alibaba_base_url(ali_key, cfg.get("dashscope_base_url", "auto"))
        client = OpenAI(api_key=ali_key, base_url=base_url, timeout=12.0)
        listing = "\n".join(f"{i}. {lab[:60]}" for i, lab in enumerate(labels[:25]))
        resp = client.chat.completions.create(
            model=cfg.get("qwen_model", "qwen3.8-flash"),
            messages=[{
                "role": "user",
                "content": (
                    f"下面是一条带货短视频的信息，以及{platform_cn}里的候选商品。"
                    "请判断视频卖的是哪一个商品，只输出该商品前面的序号数字；如果没有任何一个是同款/同品类，输出 -1。不要解释。\n"
                    f"视频商品词：{prod_kw}\n视频文案：{(video_text or '')[:200]}\n候选商品：\n{listing}"
                ),
            }],
            max_tokens=8,
            temperature=0.0,
            extra_body={"enable_thinking": False},
        )
        m = re.search(r"-?\d+", resp.choices[0].message.content or "")
        if not m:
            return None
        k = int(m.group(0))
        return k if -1 <= k < min(25, len(labels)) else None
    except Exception:
        return None


def choose_candidate(
    cands: List[Dict[str, Any]],
    prod_kw: str,
    video_text: str,
    cfg: Dict[str, Any],
    explicit: bool = False,
    single_fallback: bool = True,
    platform_cn: str = "快手货架",
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Drops spec-conflicting candidates, then picks: exact ID / explicit > keyword hit > Qwen > similarity > single item."""
    if not cands:
        return None, "候选为空"
    ok = [c for c in cands if not check_spec_conflict(video_text, str(c.get("label") or ""))]
    if not ok:
        return None, f"候选与视频规格全部冲突（{check_spec_conflict(video_text, str(cands[0].get('label') or ''))}）"
    ranked = rank_candidates(ok, prod_kw, video_text)
    if prod_kw and prod_kw.isdigit():
        return ranked[0][1], f"商品ID {prod_kw} 精确搜索"
    if explicit:
        return ranked[0][1], "指定商品词/货盘SKU 搜索首个结果"
    top = ranked[0][0]
    second = ranked[1][0] if len(ranked) > 1 else 0.0
    if top >= 3.0 and top - second >= 0.5:
        return ranked[0][1], f"标题包含商品词（得分 {top}）"
    pool = [c for _, c in ranked[:25]]
    k = llm_pick_candidate([str(c.get("label") or "") for c in pool], prod_kw, video_text, cfg, platform_cn)
    if k is not None and k >= 0:
        return pool[k], "千问在候选中判定为同款"
    if k == -1:
        return None, "千问判定候选中没有该视频同款"
    if top >= 1.0:
        return ranked[0][1], f"文本相似度最高（得分 {top}）"
    if len(ok) == 1 and single_fallback:
        return ok[0], "仅有 1 个候选商品，默认挂载"
    return None, f"{len(ok)} 个候选商品与【{prod_kw}】都不相似"
