import json
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .account_profile import load_meta, niche_allows, niche_list, save_meta, video_niche
from .asr_llm import sanitize_filename
from .network_route import edge_launch_options
from .config import KS_ACCOUNTS_DIR, OUTPUT_DIR, load_config, resolve_alibaba_base_url
from .file_workflow import list_videos, matching_images
from .product_matcher import choose_candidate, product_catalog, verify_candidate_match
from .publish_ledger import publish_ledger
from .runtime_log import append_runtime_log

KS_PUBLISH_URL = "https://cp.kuaishou.com/article/publish/video"
KS_DEBUG_DIR = KS_ACCOUNTS_DIR.parent / "debug" / "kuaishou"

_GENERIC_TAGS = {
    "好物分享", "日常好物分享", "平价实用好物", "实用主义好物", "神奇好物",
    "快手好物", "快手好物推荐", "居家好物", "好物推荐", "种草", "开箱",
    "平价好物", "宝藏好物", "提升幸福感的好物", "生活好物", "实用好物",
    "数码好物", "桌面收纳", "桌面改造", "娃屋改造", "家居好物", "学生党好物",
    "平价收纳", "收纳分享", "好物安利", "高颜值好物", "女生好物",
}

_PRODUCT_NOUN_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9]{0,5}"
    r"(?:收纳盒|收纳架|收纳柜|收纳箱|收纳袋|收纳桶|手机支架|支架|手机壳|钢化膜|数据线|充电宝|"
    r"波点杯|玻璃杯|保温杯|马克杯|水杯|咖啡杯|棉拖|拖鞋|凉鞋|运动鞋|袜子|发夹|发圈|挂件|挂饰|"
    r"便签本|便签|贴纸|胶带|笔袋|笔记本|手账本|卡册|卡套|痛柜|痛包|谷美|徽章|立牌|摆件|"
    r"台灯|小夜灯|氛围灯|风扇|落地扇|循环扇|加湿器|除湿机|净化器|音响|耳机|键盘|鼠标垫|镜子|化妆镜|化妆刷|粉扑|气垫|"
    r"空气炸锅|吹风机|电吹风|扫地机|洗地机|吸尘器|除螨仪|挂烫机|电熨斗|电饭煲|电煮锅|破壁机|榨汁机|豆浆机|"
    r"咖啡机|微波炉|烤箱|电磁炉|暖风机|取暖器|烘干机|干衣机|电水壶|养生壶|剃须刀|电动牙刷|冲牙器|投影仪|绞肉机|"
    r"猫条|冻干|肉干|鸡肉干|鸭肉干|牛肉粒|肉粒|磨牙棒|洁齿骨|猫罐头|狗罐头|小鱼干|猫粮|狗粮|营养膏|化毛膏|猫砂|宠物碗|猫窝|狗窝|"
    r"收纳|冰箱|鞋架|衣架|垃圾桶|纸巾盒|置物架|挂钩|抹布|洗脸巾|保鲜膜|饭盒|餐具|锅铲|配件))"
)


_CATEGORY_NOUNS = tuple(
    re.search(r"\(\?:([^()]*)\)\)\s*$", _PRODUCT_NOUN_RE.pattern).group(1).split("|")
)


# 口语前缀（"这蓝牙键盘"、"这款收纳盒"、"我家的台灯"）会让平台按标题搜索时 0 结果，必须剥掉
_KW_FILLER_PREFIX_RE = re.compile(
    r"^(?:这个|这款|这把|这只|这台|这套|这种|这条|这件|这些|这瓶|这盒|这包|那个|那款|"
    r"我的|我家的|我家|自用的|一款|一个|一把|一只|一套|超级|超|好用的|好看的|新款|爆款|网红|这|那)+"
)


def clean_search_keyword(kw: str) -> str:
    """去掉口语前缀/符号，得到可直接在货架/选品库搜索的商品词；纯数字ID原样返回。"""
    kw = (kw or "").strip()
    if not kw or kw.isdigit():
        return kw
    kw = re.sub(r"[^\w\u4e00-\u9fff]", "", kw)
    stripped = _KW_FILLER_PREFIX_RE.sub("", kw)
    return stripped if len(stripped) >= 2 else kw


def search_keyword_fallbacks(kw: str) -> List[str]:
    """一个搜索词 → 由精到宽的若干候选：原词、去口语前缀、末尾4字核心词、末尾2字品类词（如"键盘"）。"""
    kw = (kw or "").strip()
    if not kw:
        return []
    if kw.isdigit():
        return [kw]
    out: List[str] = []
    cleaned = clean_search_keyword(kw)
    for cand in (kw, cleaned):
        if cand and cand not in out:
            out.append(cand)
    m = re.search(r"([\u4e00-\u9fff]+)$", cleaned)
    tail = m.group(1) if m else ""
    # 已知品类词（键盘/支架/收纳盒/小夜灯…）取最长的；没有就退到末尾4字、再到末尾2字
    nouns = sorted((n for n in _CATEGORY_NOUNS if n in cleaned and n != cleaned), key=len, reverse=True)
    extra = [nouns[0]] if nouns else [tail[-4:] if len(tail) > 4 else "", tail[-2:] if len(tail) >= 4 else ""]
    for c in extra:
        if c and c not in out:
            out.append(c)
    return out


def _extract_product_local(filename_stem: str, full_caption: str, indexed_kw: str = "") -> str:
    """Fast 0ms local concrete product-noun extractor (works even offline / when LLM quota resets)."""
    # Prefer the prefix before '_' (often contains the original source product phrase) + full stem + caption
    prefix = filename_stem.split("_")[0] if "_" in filename_stem else filename_stem
    for source_txt in (prefix, filename_stem, indexed_kw, full_caption):
        if not source_txt:
            continue
        cleaned = re.sub(r"https?://\S+", "", source_txt)
        cleaned = re.sub(r"#\S+", " ", cleaned)
        cleaned = re.sub(r"\d+(?:\.\d+)?[rRmM元块毛]+", " ", cleaned)
        cleaned = re.sub(r"(?:挖到了|一个|超清透的|超好用的|太好看了吧|也是给我|全民进入|打开就不想|让我也|的|了|啊|吧)", " ", cleaned)
        m = _PRODUCT_NOUN_RE.search(cleaned)
        if m:
            cand = re.sub(r"[^\w\u4e00-\u9fff]", "", m.group(1)).strip()
            if 2 <= len(cand) <= 10 and cand not in _GENERIC_TAGS:
                return cand

    if indexed_kw and indexed_kw not in _GENERIC_TAGS:
        return indexed_kw[:10]

    tags = re.findall(r"#([^\s#，,。！!？?]+)", full_caption or "")
    for t in tags:
        clean_t = re.sub(r"[^\w\u4e00-\u9fff]", "", t)
        if 2 <= len(clean_t) <= 10 and clean_t not in _GENERIC_TAGS:
            return clean_t

    clean_stem = re.sub(r"^\d+[rRmM元块]+[的!\s]*", "", prefix)
    clean_stem = re.sub(r"[^\w\u4e00-\u9fff]", "", clean_stem)
    return clean_stem[:8]


def extract_product_search_keyword(
    filename_stem: str,
    full_caption: str,
    cfg: Dict[str, Any],
    indexed_kw: str = "",
) -> str:
    """Extracts a clean 2~10 char Kuaishou e-commerce product search keyword for 1-click yellow-cart matching."""
    # 1. Numeric Product ID prefix always wins (exact ID search)
    parts = filename_stem.split("_")
    if len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) >= 5:
        return parts[0]

    # 2. Try fast Alibaba Qwen3.8-Flash extraction (~0.4s) for highest accuracy across mixed product folders
    ali_key = (cfg.get("dashscope_api_key") or "").strip()
    source_hint = f"文件名:{filename_stem} | 文案:{full_caption} | 备注:{indexed_kw}".strip()[:260]
    if ali_key and source_hint:
        try:
            from openai import OpenAI
            base_url = resolve_alibaba_base_url(ali_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=ali_key, base_url=base_url, timeout=10.0)
            resp = client.chat.completions.create(
                model=cfg.get("qwen_model", "qwen3.8-flash"),
                messages=[
                    {
                        "role": "user",
                        "content": (
                            "请从下面这条带货视频信息中，提取最适合在快手小黄车/选品库里搜索同款商品的核心商品名称关键词。\n"
                            "要求：只输出1个2到8字的核心商品词（例如：亚克力收纳架、波点玻璃杯、米菲收纳盒、手机支架、小猪棉拖），"
                            "不要带价格（如3r/5元）、不要带感叹词、不要带#号、不要解释。\n"
                            f"{source_hint}"
                        ),
                    }
                ],
                max_tokens=24,
                temperature=0.1,
                extra_body={"enable_thinking": False},
            )
            kw = (resp.choices[0].message.content or "").strip()
            kw = re.sub(r'[#"\'《》【】\[\]\s，。！？,.!?:：]+', "", kw)
            kw = clean_search_keyword(kw)
            if 2 <= len(kw) <= 12:
                return kw
        except Exception:
            pass

    # 3. Fast concrete product-noun extractor (0ms local fallback, accurate even when API quota is exhausted!)
    return clean_search_keyword(_extract_product_local(filename_stem, full_caption, indexed_kw))


def _btn_rx(txt: str) -> "re.Pattern[str]":
    """antd 会给两个汉字的按钮自动插空格（"发布"→"发 布"），生成允许任意空白的整串匹配正则。"""
    return re.compile(r"^\s*" + r"\s*".join(map(re.escape, txt)) + r"\s*$")


def publish_button_locator(page: Any) -> Any:
    """快手发布页底部的【发布】按钮（兼容 antd 自动插空格 & div 按钮）。"""
    return page.locator("button").filter(has_text=_btn_rx("发布")).or_(
        page.locator('div[role="button"]:text-is("发布"), div:text-is("发布")')
    )


class KuaishouPublisherManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.publishing = False
        self.login_open = False
        self.stop_requested = False
        self.total = 0
        self.completed = 0
        self.failed = 0
        self.logs: List[str] = []

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        append_runtime_log("快手", msg)
        with self._lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]

    def list_accounts(self) -> List[str]:
        KS_ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
        accs = sorted([d.name for d in KS_ACCOUNTS_DIR.iterdir() if d.is_dir()])
        if not accs:
            default_dir = KS_ACCOUNTS_DIR / "默认快手号1"
            default_dir.mkdir(parents=True, exist_ok=True)
            accs = ["默认快手号1"]
        return accs

    def list_accounts_info(self) -> List[Dict[str, Any]]:
        res: List[Dict[str, Any]] = []
        for name in self.list_accounts():
            d = KS_ACCOUNTS_DIR / name
            has_cookie = (d / "Default" / "Network" / "Cookies").is_file() or (d / "Default" / "Cookies").is_file()
            counts = publish_ledger.get_counts("kuaishou", name)
            meta = load_meta(d)
            checked = meta.get("checked_at")
            res.append({
                "name": name,
                "logged_in": has_cookie,
                "published": counts.get("PUBLISHED", 0) + counts.get("ACCEPTED", 0),
                "ready": counts.get("READY", 0),
                "wait_human": counts.get("WAIT_HUMAN", 0),
                "review": counts.get("REVIEW", 0) + counts.get("UNKNOWN", 0),
                "niche": meta.get("niche") or "",
                "can_sell": True,
                "level_label": meta.get("level_label") or ("可带货" if has_cookie else "待扫码"),
                "fans": meta.get("fans"),
                "checked_at": time.strftime("%m-%d %H:%M", time.localtime(checked)) if checked else "",
            })
        return res

    def set_account_meta(self, account_name: str, niche: Optional[str] = None, sell_override: Optional[str] = None) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        d = KS_ACCOUNTS_DIR / clean
        if not clean or not d.is_dir():
            return {"ok": False, "error": f"快手号【{clean}】不存在"}
        upd: Dict[str, Any] = {"checked_at": time.time()}
        if niche is not None:
            upd["niche"] = str(niche).strip()[:12]
        if sell_override in ("auto", "on", "off"):
            upd["sell_override"] = sell_override
        save_meta(d, upd)
        return {"ok": True, "account_details": self.list_accounts_info()}

    def add_account(self, account_name: str) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        if not clean:
            return {"ok": False, "error": "账号名称不能为空"}
        d = KS_ACCOUNTS_DIR / clean
        d.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "account": clean, "accounts": self.list_accounts(), "account_details": self.list_accounts_info()}

    def delete_account(self, account_name: str) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        with self._lock:
            if self.publishing or self.login_open:
                return {"ok": False, "error": "请先关闭快手浏览器/停止发布后再删除账号"}
        d = KS_ACCOUNTS_DIR / clean
        if not d.is_dir():
            return {"ok": False, "error": f"账号【{clean}】不存在"}
        try:
            shutil.rmtree(d)
        except Exception as e:
            return {"ok": False, "error": f"删除账号目录失败（可能浏览器未完全退出）: {e}"}
        return {"ok": True, "accounts": self.list_accounts(), "account_details": self.list_accounts_info()}

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "publishing": self.publishing,
                "login_open": self.login_open,
                "total": self.total,
                "completed": self.completed,
                "failed": self.failed,
                "accounts": self.list_accounts(),
                "account_details": self.list_accounts_info(),
                "logs": list(self.logs[-100:]),
            }

    def request_stop(self) -> None:
        with self._lock:
            if self.publishing:
                self.stop_requested = True
        self.log("⚠️ 已请求停止后续快手自动上传任务...")

    def _detect_ks_nickname(self, page: Any) -> str:
        """Auto-detects the logged-in Kuaishou creator nickname from API or page DOM."""
        try:
            url = (page.url or "").lower()
            if "passport.kuaishou.com" in url or "login" in url:
                return ""
            raw = page.evaluate(
                """async () => {
                    const bad = new Set([
                        '快手创作者服务平台','创作者服务平台','发布视频','首页','作品管理','数据中心',
                        '互动管理','创作者学院','消息','登录','扫码登录','立即登录','退出登录','个人中心',
                        '去发布','上传视频','带货','快手小店','创作者服务'
                    ]);
                    const okName = (s) => {
                        if (!s) return '';
                        const t = String(s).replace(/[\\r\\n\\t▾▼⌄]+/g, ' ').trim();
                        if (t.length < 1 || t.length > 26) return '';
                        if (bad.has(t) || /登录|注册|发布|管理|中心|服务平台|验证码|手机|上传视频|拖拽视频/.test(t)) return '';
                        return t;
                    };
                    // 1. Try Kuaishou creator user-info endpoints with session cookies
                    for (const ep of [
                        '/rest/cp/creator/user/info',
                        '/rest/cp/works/v2/video/pc/user/info',
                        '/rest/cp/account/info'
                    ]) {
                        try {
                            const r = await fetch(ep, {credentials: 'include'});
                            if (r.ok) {
                                const j = await r.json();
                                const cands = [
                                    j?.data?.userName, j?.data?.user_name, j?.data?.nickName, j?.data?.nickname,
                                    j?.data?.name, j?.userName, j?.user_name, j?.nickname, j?.user?.name
                                ];
                                for (const c of cands) {
                                    const n = okName(c);
                                    if (n) return n;
                                }
                            }
                        } catch (e) {}
                    }
                    // 2. Fallback: inspect visible header/sidebar user-name DOM elements & top-right avatar sibling
                    const sels = [
                        '[class*="user-name"]', '[class*="userName"]', '[class*="nick-name"]',
                        '[class*="nickname"]', '[class*="author-name"]', '[class*="account-name"]',
                        'header [class*="name"]', 'aside [class*="name"]'
                    ];
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            const n = okName(el.textContent);
                            if (n) return n;
                        }
                    }
                    // 3. Top-right header avatar sibling (exact layout on cp.kuaishou.com: avatar img + nickname text)
                    for (const img of document.querySelectorAll('img')) {
                        const r = img.getBoundingClientRect();
                        if (r.top >= 0 && r.top < 110 && r.left > window.innerWidth * 0.65 && r.width >= 20 && r.width <= 64) {
                            const p = img.parentElement;
                            if (p) {
                                const n = okName(p.textContent);
                                if (n) return n;
                                if (p.nextElementSibling) {
                                    const n2 = okName(p.nextElementSibling.textContent);
                                    if (n2) return n2;
                                }
                            }
                        }
                    }
                    return '';
                }"""
            )
            return sanitize_filename(str(raw or "").strip(), max_len=24) if raw else ""
        except Exception:
            return ""

    def _safe_rename_account_dir(self, old_name: str, new_name: str) -> str:
        clean_new = sanitize_filename(new_name, max_len=24)
        if not clean_new or clean_new == old_name:
            return old_name
        src = KS_ACCOUNTS_DIR / old_name
        dst = KS_ACCOUNTS_DIR / clean_new
        if not src.is_dir():
            return old_name
        if dst.exists():
            # Target already exists; keep unique suffix only if old is a temp name, otherwise keep old
            if old_name.startswith("新快手号") or old_name.startswith("默认快手号"):
                for k in range(2, 50):
                    cand = KS_ACCOUNTS_DIR / f"{clean_new}_{k}"
                    if not cand.exists():
                        dst = cand
                        clean_new = cand.name
                        break
                else:
                    return old_name
            else:
                return old_name
        for _ in range(6):
            try:
                src.rename(dst)
                publish_ledger.rename_uid("kuaishou", old_name, clean_new)
                return clean_new
            except OSError:
                time.sleep(0.5)
        return old_name

    def open_account_login_window(self, account_name: str = "") -> Dict[str, Any]:
        raw_acc = (account_name or "").strip()
        if not raw_acc:
            existing = set(self.list_accounts())
            for i in range(1, 200):
                cand = f"新快手号{i}"
                if cand not in existing:
                    raw_acc = cand
                    break
        clean_acc = sanitize_filename(raw_acc or "默认快手号1", max_len=28)
        with self._lock:
            if self.login_open or self.publishing:
                return {"ok": False, "error": "当前已有快手浏览器窗口正在运行，请先关闭该窗口后再操作。"}
            self.login_open = True

        profile_dir = KS_ACCOUNTS_DIR / clean_acc
        profile_dir.mkdir(parents=True, exist_ok=True)

        def _login_worker() -> None:
            detected_nick = ""
            try:
                from playwright.sync_api import sync_playwright

                self.log(f"📱 正在打开快手账号【{clean_acc}】专属浏览器窗口，请用手机快手扫码登录（登录成功后会自动识别真实昵称，关闭窗口即可保存）...")
                with sync_playwright() as p:
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel="msedge",
                        headless=False,
                        viewport={"width": 1280, "height": 860},
                        **edge_launch_options("--disable-blink-features=AutomationControlled"),
                    )
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(KS_PUBLISH_URL, timeout=60_000)

                    ticks = 0
                    while len(ctx.pages) > 0:
                        try:
                            cur_page = ctx.pages[0]
                            cur_page.wait_for_timeout(1200)
                            ticks += 1
                            if not detected_nick and ticks >= 2 and ticks % 2 == 0:
                                nick = self._detect_ks_nickname(cur_page)
                                if nick:
                                    detected_nick = nick
                                    self.log(f"🏷️ 已自动识别到登录快手昵称：【{detected_nick}】（关闭浏览器后自动同步账号名）")
                        except Exception:
                            break
                    try:
                        ctx.close()
                    except Exception:
                        pass
                final_name = clean_acc
                if detected_nick and detected_nick != clean_acc:
                    time.sleep(0.4)
                    final_name = self._safe_rename_account_dir(clean_acc, detected_nick)
                    if final_name != clean_acc:
                        self.log(f"✨ 已自动将账号【{clean_acc}】更名为真实昵称【{final_name}】！")
                self.log(f"✅ 快手账号【{final_name}】浏览器已关闭，登录状态已保存至本地独立目录！")
            except Exception as e:
                self.log(f"❌ 打开快手登录浏览器失败: {str(e)[:180]}")
            finally:
                with self._lock:
                    self.login_open = False

        threading.Thread(target=_login_worker, daemon=True).start()
        return {"ok": True, "account": clean_acc}

    def collect_latest_batch_records(self, batch_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
        """2.1V Fix F05: Scans full working folder / 制作成功 (NEVER truncated by UI results[-120:]!)."""
        cfg = load_config()
        target_dir = batch_dir
        if target_dir is None or not target_dir.exists():
            wf = Path(cfg.get("work_folder") or "")
            if wf.is_dir():
                succ = wf / "制作成功"
                target_dir = succ if (cfg.get("create_success_folder") and succ.is_dir()) else wf
            else:
                batches = sorted(
                    [d for d in OUTPUT_DIR.iterdir() if d.is_dir() and d.name.startswith("batch_")],
                    key=lambda x: x.stat().st_mtime,
                    reverse=True,
                )
                if not batches:
                    return []
                target_dir = batches[0]

        vids = list_videos(target_dir, include_subfolders=bool(cfg.get("include_subfolders", True)))
        idx_map: Dict[str, str] = {}
        idx_file = target_dir / ".product_index.json"
        if idx_file.is_file():
            try:
                idx_map = json.loads(idx_file.read_text(encoding="utf-8"))
            except Exception:
                idx_map = {}

        records: List[Dict[str, Any]] = []
        for mp4 in vids:
            txt_p = mp4.with_suffix(".txt")
            caption = txt_p.read_text(encoding="utf-8").strip() if txt_p.exists() else mp4.stem
            parts = mp4.stem.split("_")
            prod_kw = parts[0] if (len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) >= 6) else idx_map.get(mp4.name, "")
            records.append({
                "output_path": str(mp4),
                "filename": mp4.name,
                "title": mp4.stem.split("_")[-1][:26],
                "full_caption": caption,
                "product_kw": prod_kw,
            })
        return records

    def start_publish_batch(
        self,
        records: Optional[List[Dict[str, Any]]] = None,
        account_name: Optional[str] = None,
        account_names: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        cfg = load_config()
        raw_accs = [a for a in (account_names or []) if str(a or "").strip()]
        if not raw_accs:
            raw_accs = [account_name or cfg.get("ks_default_account", "默认快手号1")]

        seen_acc: set[str] = set()
        target_accs: List[str] = []
        for a in raw_accs:
            c = sanitize_filename(str(a), 28)
            if c and c not in seen_acc:
                seen_acc.add(c)
                target_accs.append(c)

        source_recs = records if records is not None else self.collect_latest_batch_records()
        max_cnt = max(0, int(cfg.get("ks_max_publish_count", 20) or 0))

        account_batches: List[tuple[str, List[Dict[str, Any]]]] = []
        skipped_notes: List[str] = []
        niches = niche_list(cfg)
        _niche_cache: Dict[str, str] = {}

        def _niche_of(path_str: str, rec: Optional[Dict[str, Any]] = None) -> str:
            if rec is not None and "niche" in rec:
                return str(rec.get("niche") or "")
            if path_str not in _niche_cache:
                _niche_cache[path_str] = video_niche(Path(path_str), niches)
            return _niche_cache[path_str]

        for acc in target_accs:
            if publish_ledger.has_unknown_lock("kuaishou", acc):
                skipped_notes.append(f"【{acc}】存在 UNKNOWN 待对账任务已跳过")
                continue
            acc_niche = str(load_meta(KS_ACCOUNTS_DIR / acc).get("niche") or "")
            matched = [r for r in source_recs if niche_allows(acc_niche, _niche_of(str(r["output_path"]), r))]
            off = len(source_recs) - len(matched)
            if off:
                other = sorted({_niche_of(str(r["output_path"]), r) or "未标赛道" for r in source_recs} - {acc_niche or "未标赛道"})
                self.log(
                    f"🧭 【{acc}·{acc_niche or '未设赛道'}】匹配 {len(matched)} 条，跳过 {off} 条其他赛道视频"
                    + (f"（{'、'.join(other[:5])}）" if other else "")
                )
            for r in matched:
                publish_ledger.enqueue_if_new(
                    platform="kuaishou",
                    uid=acc,
                    output_path=r["output_path"],
                    title=r.get("title") or "",
                    full_caption=r.get("full_caption") or "",
                    product_kw=str(r.get("product_kw") or ""),
                    creative_id=r.get("creative_id"),
                )
            claimed = publish_ledger.claim_batch(
                "kuaishou", acc, limit=max_cnt,
                accept=lambda row, _n=acc_niche: niche_allows(_n, _niche_of(str(row.get("output_path") or ""))),
            )
            if claimed:
                account_batches.append((acc, claimed))
            else:
                skipped_notes.append(f"【{acc}·{acc_niche or '未设赛道'}】没有同赛道的新待发视频")

        if not account_batches:
            detail = "；".join(skipped_notes) if skipped_notes else "没有找到待发视频"
            return {"ok": False, "error": f"未能启动发布：{detail}"}

        total_jobs = sum(len(b) for _, b in account_batches)
        with self._lock:
            if self.publishing or self.login_open:
                for _, b in account_batches:
                    publish_ledger.release_unstarted(b)
                return {"ok": False, "error": "当前已有快手浏览器任务正在运行中。"}
            self.publishing = True
            self.stop_requested = False
            self.total = total_jobs
            self.completed = 0
            self.failed = 0

        if skipped_notes:
            self.log("ℹ️ 多账号预检提示：" + "；".join(skipped_notes))

        threading.Thread(target=self._publish_multi_worker, args=(account_batches,), daemon=True).start()
        return {
            "ok": True,
            "queued": total_jobs,
            "account": account_batches[0][0],
            "accounts": [a for a, _ in account_batches],
        }

    def _publish_multi_worker(self, account_batches: List[tuple[str, List[Dict[str, Any]]]]) -> None:
        try:
            total_accs = len(account_batches)
            if total_accs > 1:
                names_str = "、".join(a for a, _ in account_batches)
                self.log(f"🧩 启动快手多账号矩阵发布：共 {total_accs} 个账号（{names_str}），合计 {self.total} 条任务")
            for a_idx, (acc, items) in enumerate(account_batches, start=1):
                if self.stop_requested:
                    publish_ledger.release_unstarted(items)
                    continue
                if total_accs > 1:
                    self.log(f"👤 [{a_idx}/{total_accs}] 切换至快手号【{acc}】（独立浏览器目录 · 本号 {len(items)} 条）")
                self._run_single_account_batch(items, acc)
            self.log(f"🎉 快手批量发布队列结束：成功 {self.completed} 条，失败 {self.failed} 条。")
        except Exception as e:
            self.log(f"❌ 快手发布引擎异常: {str(e)[:180]}")
        finally:
            with self._lock:
                self.publishing = False

    def _run_single_account_batch(self, items: List[Dict[str, Any]], account_name: str) -> None:
        try:
            from playwright.sync_api import sync_playwright

            cfg = load_config()
            default_kw = (cfg.get("ks_default_product_kw") or "").strip()
            auto_match = bool(cfg.get("ks_auto_match_product", True))
            auto_click_pub = bool(cfg.get("ks_auto_click_publish", False))
            interval_sec = max(5, int(cfg.get("ks_publish_interval_sec", 30)))

            profile_dir = KS_ACCOUNTS_DIR / account_name
            profile_dir.mkdir(parents=True, exist_ok=True)

            self.log(f"🚀 启动快手自动上传发布：账号【{account_name}】| 待发 {len(items)} 条")

            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel="msedge",
                    headless=False,
                    viewport={"width": 1320, "height": 880},
                    **edge_launch_options("--disable-blink-features=AutomationControlled"),
                )
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                for idx, rec in enumerate(items, start=1):
                    if self.stop_requested:
                        publish_ledger.release_unstarted(items[idx - 1 :])
                        self.log("⏹ 已按请求中止后续视频发布（未发任务已放回 SQLite 待发队列）。")
                        break

                    job_id = int(rec["id"])
                    job_tok = str(rec["token"])
                    mp4_path = Path(rec["output_path"])
                    if not mp4_path.exists():
                        publish_ledger.mark_state(job_id, "REVIEW", "成片文件不存在")
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ [{idx}/{len(items)}] 文件不存在: {mp4_path}")
                        continue

                    try:
                        if page.is_closed():
                            page = ctx.new_page()
                        self.log(f"📤 [{idx}/{len(items)}] 正在打开快手发布页并上传: {mp4_path.name}")
                        page.goto(KS_PUBLISH_URL, timeout=60_000)
                        page.wait_for_timeout(2500)
                        self._dismiss_blockers(page)

                        # If user has not logged in yet, wait passively for them to scan QR in the visible window
                        if "passport.kuaishou.com" in page.url or page.locator("text=扫码登录").count() > 0:
                            self.log("⚠️ 检测到当前账号尚未登录，请在弹出的浏览器窗口中用手机快手扫码登录（登录完成后将自动继续上传）...")
                            page.wait_for_selector('input[type="file"]', state="attached", timeout=180_000)

                        file_input = page.locator('input[type="file"][accept*="video"], input[type="file"]').first
                        file_input.wait_for(state="attached", timeout=45_000)
                        file_input.set_input_files(str(mp4_path))
                        self.log("⏳ 视频文件已注入，正在填写标题与话题标签...")
                        page.wait_for_timeout(3500)

                        # Fill caption & hashtags
                        caption_txt = rec.get("full_caption") or rec.get("title") or mp4_path.stem
                        editor = page.locator(
                            'div[contenteditable="true"], textarea[placeholder*="作品"], textarea[placeholder*="合适的话题"]'
                        ).first
                        if editor.count() > 0:
                            editor.click()
                            page.keyboard.press("Control+A")
                            page.keyboard.press("Backspace")
                            # Type title and hashtags cleanly so Kuaishou activates hashtag pills
                            for token in re.split(r"(\s+)", caption_txt):
                                if token.startswith("#"):
                                    page.keyboard.type(token, delay=35)
                                    page.wait_for_timeout(450)
                                    page.keyboard.press("Space")
                                else:
                                    page.keyboard.type(token, delay=15)

                        # Upload matching cover image if Kuaishou exposes an image input
                        covers = matching_images(mp4_path)
                        if covers:
                            img_inp = page.locator('input[type="file"][accept*="image"]').first
                            if img_inp.count() > 0:
                                try:
                                    img_inp.set_input_files(str(covers[0]))
                                    self.log(f"🖼️ 已尝试同步上传同名封面: {covers[0].name}")
                                    page.wait_for_timeout(1000)
                                except Exception:
                                    pass

                        # 2.3V: 商品文件夹名（如 B:\\带货\\紫薯芋圆\\制作成功）也是强商品线索，参与货架匹配
                        folder_hint = ""
                        for anc in (mp4_path.parent, mp4_path.parent.parent):
                            nm = anc.name
                            if nm and nm not in ("制作成功", "制作失败", "output", "videos", "input") and not nm.startswith("batch_"):
                                folder_hint = nm
                                break
                        match_text = f"{folder_hint} {mp4_path.stem} {caption_txt}".strip()

                        # Product Yellow-Cart Auto Matching (2.2V P1-03: Catalog exact ID > Visual+Spec Anti-Mismatch Guard!)
                        prod_kw = default_kw
                        exact_catalog_match = False
                        if not prod_kw:
                            sku_hit = product_catalog.match_sku_for_platform(match_text, "kuaishou")
                            if sku_hit:
                                prod_kw = sku_hit["matched_id"]
                                exact_catalog_match = True
                                self.log(f"📦 命中已认证商品货盘 SKU【{sku_hit['name']}】→ 精确快手ID: {prod_kw}")
                        if not prod_kw and auto_match:
                            prod_kw = extract_product_search_keyword(
                                filename_stem=mp4_path.stem,
                                full_caption=caption_txt,
                                cfg=cfg,
                                indexed_kw=str(rec.get("product_kw") or "") or folder_hint,
                            )
                            if prod_kw:
                                self.log(f"🧠 自动识别本条商品搜索词: 【{prod_kw}】")
                        elif not prod_kw:
                            prod_kw = str(rec.get("product_kw") or "").strip()


                        # Wait for video upload completion (checks stop_requested every 1s!)
                        self.log("⏳ 正在等待快手云端转码/上传完成...")
                        pub_btn = None
                        ready = False
                        for _ in range(150):
                            if self.stop_requested:
                                publish_ledger.release_unstarted(items[idx - 1 :])
                                self.log("⏹ 已立即响应停止请求，当前与后续未发任务已放回待发队列。")
                                break
                            page.wait_for_timeout(1000)
                            uploading = False
                            try:
                                up_loc = page.locator('text=/正在上传|上传中|取消上传/').first
                                uploading = up_loc.count() > 0 and up_loc.is_visible()
                            except Exception:
                                uploading = False
                            cand_btn = publish_button_locator(page).last
                            if not uploading and cand_btn.count() > 0:
                                try:
                                    if cand_btn.is_visible() and cand_btn.is_enabled():
                                        pub_btn = cand_btn
                                        ready = True
                                        break
                                except Exception:
                                    pass

                        if self.stop_requested:
                            break

                        if not ready or pub_btn is None:
                            raise RuntimeError("等待视频上传就绪超时，请检查网络或手动在窗口确认。")

                        # 2.3V: 上传完成、表单稳定后再挂车（快手表单在上传过程中会重绘，过早操作会找不到入口）
                        self._dismiss_blockers(page)
                        mounted_ok = True
                        if prod_kw:
                            check_visual = bool(cfg.get("enable_visual_mount_check", True)) and not exact_catalog_match and not prod_kw.isdigit()
                            mounted_ok = self._try_mount_kuaishou_product(
                                page,
                                prod_kw,
                                video_path=mp4_path,
                                video_text=match_text,
                                verify_visual=check_visual,
                                explicit=bool(default_kw) or exact_catalog_match,
                                cfg=cfg,
                            )

                        if prod_kw and not mounted_ok and auto_click_pub:
                            shot = self._debug_snapshot(page, f"挂车失败_{prod_kw}")
                            publish_ledger.mark_state(job_id, "REVIEW", f"未确认挂上商品[{prod_kw}]，已拦截自动发布防漏挂" + (f"｜截图:{shot}" if shot else ""))
                            with self._lock:
                                self.failed += 1
                            self.log(f"⚠️ [{idx}/{len(items)}] 未能确认挂载商品【{prod_kw}】，已拦截自动发布并转入 REVIEW 人工复核！（若新号暂不挂车请关闭“一键AI智能匹配小黄车”）")
                            continue
                        if prod_kw and not mounted_ok:
                            self.log(f"✋ [{idx}/{len(items)}] 半自动模式：本条未自动挂上商品，请在浏览器里手动选择【关联商品】后再点发布。")

                        if auto_click_pub:
                            if not publish_ledger.mark_submitting(job_id, job_tok):
                                raise RuntimeError("账本租约已失效，停止重复提交")
                            # 挂车后表单可能重绘，重新定位【发布】按钮
                            fresh_btn = publish_button_locator(page).last
                            if fresh_btn.count() > 0:
                                pub_btn = fresh_btn
                            try:
                                pub_btn.scroll_into_view_if_needed(timeout=3000)
                            except Exception:
                                pass
                            pub_btn.click()
                            accepted = False
                            for _ in range(15):
                                page.wait_for_timeout(1000)
                                try:
                                    confirm = page.locator('button:has-text("确认发布"), div[role="button"]:has-text("确认发布")').last
                                    if confirm.count() > 0 and confirm.is_visible():
                                        confirm.click()
                                        continue
                                except Exception:
                                    pass
                                # 注意：左侧菜单常驻"作品管理"文字，不能用它判断成功；只认成功提示或跳出发布页
                                if "publish/video" not in page.url or "manage" in page.url:
                                    accepted = True
                                    break
                                try:
                                    toast = page.locator('text=/发布成功|已提交审核|作品已提交/').first
                                    if toast.count() > 0 and toast.is_visible():
                                        accepted = True
                                        break
                                except Exception:
                                    pass
                            if accepted:
                                publish_ledger.mark_state(job_id, "ACCEPTED", "快手页面确认已受理")
                                with self._lock:
                                    self.completed += 1
                                self.log(f"✅ [{idx}/{len(items)}] 快手已受理发布: {mp4_path.name}")
                            else:
                                shot = self._debug_snapshot(page, "发布无回执")
                                publish_ledger.mark_state(job_id, "UNKNOWN", "已点击发布但未读到明确回执，需人工核对" + (f"｜截图:{shot}" if shot else ""))
                                self.log(f"⚠️ [{idx}/{len(items)}] 已点击发布但未检测到明确回执，已标为 UNKNOWN 锁定防重发。")
                        else:
                            semi_wait = max(0, int(cfg.get("ks_semi_auto_wait_sec", 180) or 0))
                            self.log(
                                f"📝 [{idx}/{len(items)}] 已填好视频/标题/封面/商品（半自动），请在浏览器核对后点击【发布】；"
                                f"检测到发布后自动进入下一条（最多等 {semi_wait} 秒）"
                            )
                            human_published = False
                            for _ in range(semi_wait):
                                if self.stop_requested:
                                    break
                                try:
                                    page.wait_for_timeout(1000)
                                    if "publish/video" not in page.url:
                                        human_published = True
                                        break
                                except Exception:
                                    break  # tab closed by user
                            with self._lock:
                                self.completed += 1
                            if human_published:
                                publish_ledger.mark_state(job_id, "ACCEPTED", "半自动：人工核对后点击发布")
                                self.log(f"✅ [{idx}/{len(items)}] 检测到已人工点击发布: {mp4_path.name}")
                            else:
                                publish_ledger.mark_state(job_id, "WAIT_HUMAN", "半自动模式已填好表单，等待人工核对点击发布")
                                if idx < len(items) and not self.stop_requested:
                                    # 保留这个已填好的标签页给人工处理，下一条在新标签页里做，不覆盖已填内容
                                    try:
                                        if not page.is_closed():
                                            page = ctx.new_page()
                                            self.log(f"📑 [{idx}/{len(items)}] 未检测到发布，已保留该标签页待你处理，下一条在新标签页继续。")
                                    except Exception:
                                        pass

                        if idx < len(items) and not self.stop_requested:
                            self.log(f"🕒 防刷屏间隔等待 {interval_sec} 秒后继续下一条...")
                            for _ in range(interval_sec):
                                if self.stop_requested:
                                    break
                                time.sleep(1)

                    except Exception as item_err:
                        shot = ""
                        try:
                            if not page.is_closed():
                                shot = self._debug_snapshot(page, f"上传异常_{mp4_path.stem[:16]}")
                        except Exception:
                            shot = ""
                        publish_ledger.mark_state(job_id, "REVIEW", str(item_err)[:180])
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ [{idx}/{len(items)}] 上传异常: {str(item_err)[:160]}" + (f"（现场截图：{shot}）" if shot else ""))

                try:
                    ctx.close()
                except Exception:
                    pass
        except Exception as e:
            publish_ledger.release_unstarted(items)
            self.log(f"❌ 快手号【{account_name}】发布引擎异常: {str(e)[:180]}")

    def _dismiss_blockers(self, page: Any) -> None:
        """Closes guide / tip / leftover-draft dialogs that can cover the upload form (only inside dialogs)."""
        try:
            scopes = '.ant-modal-wrap:not([style*="display: none"]), .ant-popover:not(.ant-popover-hidden), [role="dialog"], [class*="guide"], [class*="tour"]'
            for txt in ("我知道了", "知道了", "跳过", "下次再说", "不再提示", "暂不"):
                # antd 会给两个汉字的按钮自动插空格（"跳过"→"跳 过"），用允许空白的正则匹配
                loc = page.locator(scopes).locator("button").filter(has_text=_btn_rx(txt)).or_(
                    page.locator(scopes).locator(f'span:text-is("{txt}"), div:text-is("{txt}")')
                )
                for i in range(min(loc.count(), 3)):
                    try:
                        el = loc.nth(i)
                        if el.is_visible():
                            el.click(timeout=1500)
                            page.wait_for_timeout(300)
                    except Exception:
                        pass
            # 上次未发布的草稿提示：放弃旧草稿，避免把旧视频带进本次发布
            draft = page.locator('.ant-modal-wrap:not([style*="display: none"]), [role="dialog"]').filter(
                has_text=re.compile("草稿|上次未发布|继续编辑")
            )
            if draft.count() > 0:
                btns = draft.first.locator("button")
                btn = btns.filter(has_text=_btn_rx("放弃")).or_(btns.filter(has_text=_btn_rx("不继续"))).or_(
                    btns.filter(has_text=_btn_rx("取消"))
                ).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=1500)
                    self.log("🧹 检测到上次未发布的草稿提示，已选择放弃旧草稿（避免旧视频混入本次发布）。")
                    page.wait_for_timeout(500)
        except Exception:
            pass

    def _debug_snapshot(self, page: Any, tag: str) -> str:
        """Saves a screenshot for diagnosing failures (Kuaishou often changes its UI). Returns the file path."""
        try:
            KS_DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            shots = sorted(KS_DEBUG_DIR.glob("*.png"), key=lambda x: x.stat().st_mtime)
            for old in shots[:-60]:  # keep the latest 60
                try:
                    old.unlink()
                except Exception:
                    pass
            fp = KS_DEBUG_DIR / f"{datetime.now().strftime('%m%d_%H%M%S')}_{sanitize_filename(tag, 30)}.png"
            page.screenshot(path=str(fp), full_page=True, timeout=8000)
            return str(fp)
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # 2.3V: 快手创作者平台（cp.kuaishou.com）真实挂车链路
    #   作品设置 →【选择服务类型】下拉 → 选【关联商品】→ 第二个下拉（占位"关联商品获得更多收入"）
    #   → 列出/搜索本账号【货架】里的商品 → 智能匹配 → 选中 → 校验已选中
    # 前提：商品必须先加入快手【货架】（手机快手 → 我的 → 快手小店 → 选品 → 加入货架，
    #       或在选品搜索框粘贴商品链接/口令后加入货架）。货架外的商品网页端无法搜索挂载。
    # ------------------------------------------------------------------
    _VISIBLE_DROPDOWN_JS = """() => {
        const dds = [...document.querySelectorAll('.ant-select-dropdown')].filter(d => {
            if (d.classList.contains('ant-select-dropdown-hidden')) return false;
            const st = getComputedStyle(d);
            if (st.display === 'none' || st.visibility === 'hidden') return false;
            const r = d.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
        return dds.length ? dds[dds.length - 1] : null;
    }"""

    def _ks_collect_dropdown_options(self, page: Any, max_scroll: int = 12) -> List[Dict[str, str]]:
        """Reads all options of the currently open ant-select dropdown (scrolls the virtual list)."""
        seen: Dict[str, Dict[str, str]] = {}
        for _ in range(max_scroll):
            try:
                batch = page.evaluate(
                    "(() => { const getDd = " + self._VISIBLE_DROPDOWN_JS + ";"
                    """ const dd = getDd(); if (!dd) return {items: [], more: false};
                        const items = [...dd.querySelectorAll('.ant-select-item-option')].map(o => ({
                            label: (o.getAttribute('label') || o.getAttribute('title') || o.innerText || '').replace(/\\s+/g, ' ').trim(),
                            text: (o.innerText || '').replace(/\\s+/g, ' ').trim(),
                            img: (o.querySelector('img') || {}).src || '',
                            disabled: o.classList.contains('ant-select-item-option-disabled') ? '1' : ''
                        }));
                        const holder = dd.querySelector('.rc-virtual-list-holder') || dd.querySelector('[class*="list"]');
                        let more = false;
                        if (holder && holder.scrollHeight - holder.scrollTop - holder.clientHeight > 4) {
                            holder.scrollTop = holder.scrollTop + Math.max(120, holder.clientHeight - 20);
                            more = true;
                        }
                        return {items, more};
                    })()"""
                )
            except Exception:
                break
            for it in (batch or {}).get("items") or []:
                lab = str(it.get("label") or it.get("text") or "").strip()
                if lab and lab not in seen:
                    seen[lab] = {"label": lab, "text": str(it.get("text") or lab), "img": str(it.get("img") or ""),
                                 "disabled": str(it.get("disabled") or "")}
            if not (batch or {}).get("more"):
                break
            page.wait_for_timeout(350)
        return [v for v in seen.values() if not v.get("disabled")]

    def _ks_click_option(self, page: Any, label: str) -> bool:
        """Clicks the option whose label equals `label` in the open dropdown (scrolls virtual list into view)."""
        for _ in range(14):
            try:
                idx = page.evaluate(
                    "((target) => { const getDd = " + self._VISIBLE_DROPDOWN_JS + ";"
                    """ const dd = getDd(); if (!dd) return -2;
                        const opts = [...dd.querySelectorAll('.ant-select-item-option')];
                        const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
                        const i = opts.findIndex(o => norm(o.getAttribute('label') || o.getAttribute('title') || o.innerText) === target
                                                   || norm(o.innerText) === target);
                        if (i >= 0) { opts[i].scrollIntoView({block: 'nearest'}); return i; }
                        const holder = dd.querySelector('.rc-virtual-list-holder');
                        if (holder && holder.scrollHeight - holder.scrollTop - holder.clientHeight > 4) {
                            holder.scrollTop += Math.max(120, holder.clientHeight - 20); return -1;
                        }
                        return -3;
                    })"""
                    , label,
                )
            except Exception:
                return False
            if isinstance(idx, int) and idx >= 0:
                opt = page.locator(
                    ".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option"
                ).nth(idx)
                try:
                    opt.click(timeout=4000)
                    return True
                except Exception:
                    try:
                        opt.click(timeout=3000, force=True)
                        return True
                    except Exception:
                        return False
            if idx in (-2, -3):
                return False
            page.wait_for_timeout(300)
        return False

    def _ks_open_product_select(self, page: Any, wait_sec: int = 45) -> Any:
        """Reveals the 关联商品 product select. Returns its ElementHandle, 'NO_PERMISSION', or None (UI not found)."""
        prod_sel_css = 'div.ant-select:has(.ant-select-selection-placeholder:has-text("关联商品"))'
        svc_sel_css = 'div.ant-select:has(.ant-select-selection-placeholder:has-text("服务类型"))'
        svc_selected_css = 'div.ant-select:has(.ant-select-selection-item:has-text("关联商品"))'
        deadline = time.time() + wait_sec
        tried_svc = 0
        while time.time() < deadline and not self.stop_requested:
            # (a) product select already visible
            ps = page.locator(prod_sel_css)
            if ps.count() > 0:
                el = ps.last
                try:
                    el.scroll_into_view_if_needed(timeout=3000)
                except Exception:
                    pass
                return el.element_handle()
            # (b) service type dropdown → choose 关联商品
            svc = page.locator(svc_sel_css)
            if svc.count() == 0 and page.locator(svc_selected_css).count() > 0:
                # service already set to 关联商品, the product select is the next ant-select sibling
                svc = None
            if svc is not None and svc.count() > 0 and tried_svc < 4:
                tried_svc += 1
                try:
                    box = svc.first
                    box.scroll_into_view_if_needed(timeout=3000)
                    box.locator(".ant-select-selector").first.click(timeout=4000)
                    page.wait_for_timeout(900)
                    opts = self._ks_collect_dropdown_options(page, max_scroll=4)
                    labels = [o["label"] for o in opts]
                    target = next((l for l in labels if l == "关联商品"), None) or next(
                        (l for l in labels if "关联商品" in l or "商品" in l), None
                    )
                    if target and self._ks_click_option(page, target):
                        page.wait_for_timeout(1200)
                        continue
                    if labels:
                        page.keyboard.press("Escape")
                        self.log(
                            "ℹ️ 快手【选择服务类型】里没有【关联商品】选项（当前可选："
                            + "、".join(labels[:6])
                            + "）。说明本账号网页端暂无视频挂车权限：请在手机快手开通达人带货（我的→快手小店→成为达人）并确认已缴/免保证金。"
                        )
                        return "NO_PERMISSION"
                    page.keyboard.press("Escape")
                except Exception:
                    pass
            # (c) after choosing 关联商品 the product select may show without our placeholder (already filled)
            if page.locator(svc_selected_css).count() > 0:
                sibling = page.locator(svc_selected_css).last.locator(
                    "xpath=following::div[contains(@class,'ant-select')][1]"
                )
                if sibling.count() > 0:
                    return sibling.first.element_handle()
            # (d) not rendered yet: scroll form to bottom to trigger lazy sections
            try:
                page.evaluate(
                    """() => { for (const el of document.querySelectorAll('*')) {
                        const s = getComputedStyle(el);
                        if ((s.overflowY === 'auto' || s.overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 40)
                            el.scrollTop = el.scrollHeight; }
                        window.scrollTo(0, document.body.scrollHeight); }"""
                )
            except Exception:
                pass
            page.wait_for_timeout(1500)
        return None

    def _try_mount_kuaishou_product(
        self,
        page: Any,
        prod_kw: str,
        video_path: Optional[Path] = None,
        video_text: str = "",
        verify_visual: bool = False,
        explicit: bool = False,
        cfg: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Mounts a shelf product to the current Kuaishou publish form. Returns True only when verified selected."""
        cfg = cfg or load_config()
        try:
            handle = self._ks_open_product_select(page)
            if handle == "NO_PERMISSION":
                return False
            if handle is None:
                # Older/other UI variants: modal based "添加商品" flow
                return self._legacy_modal_mount(page, prod_kw, video_path, video_text, verify_visual)

            def _open_and_type(text: str) -> List[Dict[str, str]]:
                try:
                    sel = handle.query_selector(".ant-select-selector") or handle
                    sel.click()
                except Exception:
                    pass
                page.wait_for_timeout(500)
                inp = handle.query_selector("input.ant-select-selection-search-input") or handle.query_selector("input")
                if inp is not None:
                    try:
                        inp.fill("")
                        if text:
                            inp.type(text, delay=40)
                    except Exception:
                        pass
                # remote search: wait until options or empty-state render
                for _ in range(10):
                    page.wait_for_timeout(500)
                    opts = self._ks_collect_dropdown_options(page)
                    if opts:
                        return opts
                return []

            # 1) search by keyword / exact ID; 2) list whole shelf; 3) shorter core noun
            # 由精到宽：原词 → 去口语前缀 → 核心词 → 品类词（"这蓝牙键盘"→"蓝牙键盘"→"键盘"），最后列整个货架
            queries: List[str] = search_keyword_fallbacks(prod_kw)
            queries.append("")
            match_kw = clean_search_keyword(prod_kw) or prod_kw

            cands: List[Dict[str, str]] = []
            used_q = ""
            for q in queries:
                cands = _open_and_type(q)
                if cands:
                    used_q = q
                    if q != prod_kw:
                        self.log(f"🔎 快手货架搜【{prod_kw}】无结果，改搜【{q or '全部货架'}】找到 {len(cands)} 个候选")
                    break
            if not cands:
                page.keyboard.press("Escape")
                self.log(
                    "ℹ️ 快手【关联商品】下拉为空：本账号货架里还没有商品。请先在手机快手 → 我的 → 快手小店 → 选品，"
                    "把要带的商品【加入货架】（可在选品搜索框直接粘贴商品链接/口令），之后网页端即可自动挂车。"
                )
                return False

            chosen, reason = choose_candidate(
                cands,
                match_kw,
                video_text,
                cfg,
                explicit=explicit and used_q == prod_kw,
                single_fallback=bool(cfg.get("ks_single_shelf_fallback", True)),
                platform_cn="快手货架",
            )
            if chosen is None:
                page.keyboard.press("Escape")
                self.log(f"ℹ️ 未在快手货架找到【{prod_kw}】的同款：{reason}。请把该商品加入货架或在货盘库填写快手商品ID。")
                return False

            # Anti-mismatch guard: spec conflict (always) + visual similarity (optional)
            if video_path is not None and verify_visual:
                img_bytes = None
                if verify_visual and chosen.get("img", "").startswith("http"):
                    try:
                        import httpx
                        r = httpx.get(chosen["img"], timeout=6.0)
                        if r.status_code == 200 and len(r.content) > 500:
                            img_bytes = r.content
                    except Exception:
                        img_bytes = None
                v_res = verify_candidate_match(video_path, video_text, chosen["label"], img_bytes)
                if not v_res["ok"]:
                    page.keyboard.press("Escape")
                    self.log(f"🛡️ 防串货校验拦截【{chosen['label'][:30]}】：{v_res['reason']}")
                    return False

            # Select it: the chosen option may have scrolled away; narrow the list by typing its title head
            ok_click = self._ks_click_option(page, chosen["label"])
            if not ok_click:
                _open_and_type(re.sub(r"\s+", "", chosen["label"])[:16])
                ok_click = self._ks_click_option(page, chosen["label"])
            if not ok_click:
                page.keyboard.press("Escape")
                self.log(f"ℹ️ 找到了货架商品【{chosen['label'][:30]}】但点击选中失败，请人工确认。")
                return False
            page.wait_for_timeout(1200)

            # Verify the product select now shows a selected item
            selected_txt = ""
            try:
                item = handle.query_selector(".ant-select-selection-item")
                selected_txt = (item.inner_text() if item else "").strip()
            except Exception:
                selected_txt = ""
            if not selected_txt or selected_txt == "关联商品":
                # some versions render the picked goods as a card next to the select
                try:
                    if page.locator(f'text="{chosen["label"][:12]}"').count() > 0:
                        selected_txt = chosen["label"]
                except Exception:
                    pass
            if not selected_txt:
                self.log(f"ℹ️ 已点击货架商品【{chosen['label'][:30]}】但未读到选中状态，按未挂载处理。")
                return False
            self.log(f"🛒 已自动挂载快手小黄车：【{selected_txt[:36]}】（{reason}）")
            return True
        except Exception as e:
            self.log(f"ℹ️ 自动挂小黄车异常 ({str(e)[:100]})")
            return False

    def _legacy_modal_mount(
        self,
        page: Any,
        prod_kw: str,
        video_path: Optional[Path] = None,
        video_text: str = "",
        verify_visual: bool = False,
    ) -> bool:
        """Fallback for modal-style product pickers (older cp.kuaishou.com variants)."""
        try:
            add_prod_loc = page.locator(
                'button:has-text("添加商品"), div[role="button"]:has-text("添加商品"), '
                'span:text-is("添加商品"), span:text-is("挂载商品"), span:text-is("添加小黄车")'
            ).first
            if add_prod_loc.count() == 0 or not add_prod_loc.is_visible():
                self.log(
                    "ℹ️ 快手发布页未找到【选择服务类型→关联商品】入口。请确认：①手机快手已开通达人带货；"
                    "②货架里已加入商品；③上传完成后表单底部【作品设置】区域是否出现该下拉（快手可能改版，请截图反馈）。"
                )
                return False
            add_prod_loc.click()
            page.wait_for_timeout(1800)

            def _verify_first_candidate_in_modal() -> bool:
                if not verify_visual or video_path is None:
                    return True
                try:
                    modal = page.locator('.ant-modal, [class*="modal"], [class*="drawer"]').last
                    cand_title = (modal.inner_text(timeout=2000) or "")[:240]
                    img_loc = modal.locator("img[src^='http']").first
                    img_bytes = None
                    if img_loc.count() > 0:
                        src_url = img_loc.get_attribute("src") or ""
                        if src_url.startswith("http"):
                            import httpx
                            r = httpx.get(src_url, timeout=6.0)
                            if r.status_code == 200 and len(r.content) > 500:
                                img_bytes = r.content
                    v_res = verify_candidate_match(video_path, video_text, cand_title, img_bytes)
                    if not v_res["ok"]:
                        self.log(f"🛡️ 防串货校验拦截【{prod_kw}】：{v_res['reason']}")
                        return False
                    self.log(f"🛡️ 防串货校验通过【{prod_kw}】：{v_res['reason']}")
                except Exception:
                    pass
                return True

            def _do_search_and_pick(keyword: str) -> bool:
                search_inp = page.locator(
                    'input[placeholder*="商品"], input[placeholder*="搜索"], input[placeholder*="ID"], input[placeholder*="标题"]'
                ).last
                if search_inp.count() > 0:
                    search_inp.click()
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    search_inp.fill(keyword)
                    page.keyboard.press("Enter")
                    sbtn = page.locator('button:has-text("搜索"), button:has-text("查询")').last
                    if sbtn.count() > 0:
                        try:
                            sbtn.click()
                        except Exception:
                            pass
                    page.wait_for_timeout(2000)

                row_add = page.locator(
                    '.ant-modal button:has-text("添加"), .ant-modal button:has-text("选择"), '
                    '[class*="modal"] button:has-text("添加"), [class*="drawer"] button:has-text("添加")'
                ).first
                if row_add.count() > 0 and row_add.is_enabled():
                    if not _verify_first_candidate_in_modal():
                        return False
                    row_add.click()
                    page.wait_for_timeout(800)
                    confirm_btn = page.locator('button:has-text("确定"), button:has-text("确认"), button:has-text("完成")').last
                    if confirm_btn.count() > 0 and confirm_btn.is_visible():
                        try:
                            confirm_btn.click()
                            page.wait_for_timeout(800)
                        except Exception:
                            pass
                    return True

                item_chk = page.locator(
                    '.ant-modal input[type="checkbox"], .ant-modal input[type="radio"], '
                    '[class*="modal"] [class*="checkbox"], [class*="drawer"] input[type="checkbox"]'
                ).first
                if item_chk.count() > 0:
                    if not _verify_first_candidate_in_modal():
                        return False
                    item_chk.click()
                    page.wait_for_timeout(600)
                    confirm_btn = page.locator('button:has-text("确定"), button:has-text("确认"), button:has-text("完成")').last
                    if confirm_btn.count() > 0:
                        confirm_btn.click()
                        page.wait_for_timeout(1000)
                        return True
                return False

            if _do_search_and_pick(prod_kw):
                self.log(f"🛒 已一键自动匹配并挂载快手小黄车商品: 【{prod_kw}】")
                return True

            dist_tab = page.locator('text=/选品库|快分销|好物联盟|商品库|全部商品/').first
            if dist_tab.count() > 0:
                try:
                    dist_tab.click()
                    page.wait_for_timeout(1400)
                    if _do_search_and_pick(prod_kw):
                        self.log(f"🛒 已从快手选品库一键搜索并挂载商品: 【{prod_kw}】")
                        return True
                except Exception:
                    pass

            close_btn = page.locator('.ant-modal-close, button:has-text("取消")').last
            if close_btn.count() > 0:
                try:
                    close_btn.click()
                except Exception:
                    pass
            self.log(f"ℹ️ 快手橱窗/选品库中未搜到【{prod_kw}】。")
            return False
        except Exception as e:
            self.log(f"ℹ️ 自动挂小黄车异常 ({str(e)[:80]})")
            return False


ks_publisher = KuaishouPublisherManager()
