import json
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .account_profile import (
    GUANGHE_API_KEYS,
    load_meta,
    niche_allows,
    niche_list,
    normalize_niche,
    parse_api_json,
    parse_guanghe_api,
    parse_guanghe_profile,
    profile_summary,
    save_meta,
    sell_status,
    video_niche,
)
from .asr_llm import sanitize_filename
from .config import OUTPUT_DIR, TB_ACCOUNTS_DIR, load_config
from .file_workflow import list_videos, matching_images
from .ks_publisher import _btn_rx, clean_search_keyword, extract_product_search_keyword, search_keyword_fallbacks
from .product_matcher import choose_candidate, product_catalog, verify_candidate_match
from .publish_ledger import publish_ledger
from .runtime_log import append_runtime_log

TB_HOME_URL = "https://creator.guanghe.taobao.com/page/"
TB_VIDEO_PUBLISH_URL = "https://creator.guanghe.taobao.com/page/publish/video"
TB_AUTHORITY_URL = "https://creator.guanghe.taobao.com/page/account/authorityOpen"  # 基础权益（商品推广开通状态）


class TaobaoGuanghePublisherManager:
    """Multi-account persistent Edge publisher for Taobao Guanghe (淘宝·光合平台短视频带货)."""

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
        append_runtime_log("淘宝", msg)
        with self._lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]

    def list_accounts(self) -> List[str]:
        TB_ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
        accs = sorted([d.name for d in TB_ACCOUNTS_DIR.iterdir() if d.is_dir()])
        if not accs:
            default_dir = TB_ACCOUNTS_DIR / "默认淘宝逛逛号1"
            default_dir.mkdir(parents=True, exist_ok=True)
            accs = ["默认淘宝逛逛号1"]
        return accs

    def list_accounts_info(self) -> List[Dict[str, Any]]:
        cfg = load_config()
        min_lv = int(cfg.get("tb_min_sell_level", 2) or 2)
        res: List[Dict[str, Any]] = []
        for name in self.list_accounts():
            d = TB_ACCOUNTS_DIR / name
            has_cookie = (d / "Default" / "Network" / "Cookies").is_file() or (d / "Default" / "Cookies").is_file()
            counts = publish_ledger.get_counts("taobao", name)
            info = {
                "name": name,
                "logged_in": has_cookie,
                "published": counts.get("PUBLISHED", 0) + counts.get("ACCEPTED", 0),
                "ready": counts.get("READY", 0),
                "wait_human": counts.get("WAIT_HUMAN", 0),
                "review": counts.get("REVIEW", 0) + counts.get("UNKNOWN", 0),
            }
            info.update(profile_summary(load_meta(d), min_lv))
            res.append(info)
        return res

    # ── 账号档案：层级 / 赛道 ────────────────────────────────────────────
    def set_account_meta(self, account_name: str, niche: Optional[str] = None, sell_override: Optional[str] = None) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        d = TB_ACCOUNTS_DIR / clean
        if not clean or not d.is_dir():
            return {"ok": False, "error": f"淘宝号【{clean}】不存在"}
        upd: Dict[str, Any] = {}
        if niche is not None:
            upd["niche"] = str(niche).strip()[:12]
            upd["niche_manual"] = True
        if sell_override is not None:
            if sell_override not in ("auto", "on", "off"):
                return {"ok": False, "error": "带货设置只能是 auto / on / off"}
            upd["sell_override"] = sell_override
        save_meta(d, upd)
        return {"ok": True, "account_details": self.list_accounts_info()}

    def _read_profile(self, page: Any) -> Dict[str, Any]:
        """读光合首页右侧个人卡片（含逛逛号 / 粉丝 / 专注领域 / G 层级）。"""
        try:
            data = page.evaluate(
                """() => {
                    const all = [...document.querySelectorAll('div, span, p')];
                    const anchor = all.find(el => el.children.length === 0 && /逛逛号/.test(el.textContent || ''));
                    let card = anchor || null;
                    for (let i = 0; card && i < 8; i++) {
                        const t = card.innerText || '';
                        if (/粉丝/.test(t) && /(专注领域|质量分|达人)/.test(t) && t.length > 20) break;
                        card = card.parentElement;
                    }
                    return {card: card ? (card.innerText || '') : '', page: (document.body && document.body.innerText || '').slice(0, 20000)};
                }"""
            )
        except Exception:
            return {}
        card = str((data or {}).get("card") or "")
        page_txt = str((data or {}).get("page") or "")
        if not card and "逛逛号" not in page_txt:
            return {}
        return parse_guanghe_profile(card or page_txt, page_txt)

    @staticmethod
    def _api_hit_recorder(hits: Dict[str, Any]) -> Any:
        """返回一个 response 监听函数：把层级/个人卡片/商品推广接口的响应对象记进 hits。"""
        def _on_response(resp: Any) -> None:
            try:
                u = resp.url
            except Exception:
                return
            for key, frag in GUANGHE_API_KEYS.items():
                if frag in u and hits.get(key) is None:
                    hits[key] = resp
        return _on_response

    @staticmethod
    def _read_api_hits(hits: Dict[str, Any]) -> Dict[str, Any]:
        """把记下的响应正文读出来（换页前调用，读过的直接替换成解析后的 JSON）。"""
        out: Dict[str, Any] = {}
        for k, r in list(hits.items()):
            if r is None or isinstance(r, (dict, list)):
                out[k] = r
                continue
            try:
                out[k] = parse_api_json(r.text())
            except Exception:
                out[k] = None
            hits[k] = out[k]
        return out

    def _capture_profile(self, page: Any, home_url: str = TB_HOME_URL, authority_url: str = TB_AUTHORITY_URL) -> Dict[str, Any]:
        """打开光合首页 + 基础权益页，监听平台接口返回的层级 / 粉丝 / 专注领域 / 商品推广开通状态。

        读不到接口时退回读首页个人卡片文字。返回 {} 表示没登录或页面打不开。"""
        hits: Dict[str, Any] = {}
        _on_response = self._api_hit_recorder(hits)

        def _collect(keys: tuple, timeout_s: float) -> None:
            t_end = time.time() + timeout_s
            while time.time() < t_end:
                if "login.taobao.com" in (page.url or ""):
                    return
                if all(k in hits for k in keys):
                    break
                page.wait_for_timeout(500)
            page.wait_for_timeout(300)

        def _texts() -> Dict[str, Any]:
            return self._read_api_hits(hits)

        page.on("response", _on_response)
        try:
            page.goto(home_url, timeout=60_000)
            _collect(("level", "merge"), 15)
            if "login.taobao.com" in (page.url or ""):
                return {}
            dom_info = self._read_profile(page)
            _texts()
            try:
                page.goto(authority_url, timeout=45_000)
                _collect(("cps_invite",), 12)
            except Exception:
                pass
            api_info = parse_guanghe_api(_texts())
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass
        merged = dict(dom_info)
        merged.update(api_info)  # 接口数据优先
        if api_info:
            merged["source"] = "api"
        return merged

    def _save_profile(self, account_name: str, info: Dict[str, Any], quiet: bool = False) -> Dict[str, Any]:
        d = TB_ACCOUNTS_DIR / account_name
        meta = load_meta(d)
        cfg = load_config()
        upd = dict(info)
        upd["checked_at"] = time.time()
        # 没手动设过赛道时，用光合给的「专注领域」自动归类
        if info.get("focus") and not meta.get("niche_manual"):
            upd["niche"] = normalize_niche(info["focus"], niche_list(cfg))
        meta = save_meta(d, upd)
        if not quiet:
            summ = profile_summary(meta, int(cfg.get("tb_min_sell_level", 2) or 2))
            self.log(
                f"🪪 淘宝号【{account_name}】：层级 {summ['level_label']} · 粉丝 {summ['fans'] if summ['fans'] is not None else '-'}"
                f" · 赛道 {summ['niche'] or '未设置'} → {'✅ 可带货' if summ['can_sell'] else '⛔ ' + summ['sell_reason']}"
            )
        return meta

    def refresh_profiles(self, account_names: Optional[List[str]] = None) -> Dict[str, Any]:
        """逐个打开账号的光合首页，识别 G 层级 / 粉丝 / 专注领域（会依次弹出浏览器窗口）。"""
        names = [sanitize_filename(n, 28) for n in (account_names or []) if str(n or "").strip()] or self.list_accounts()
        with self._lock:
            if self.publishing or self.login_open:
                return {"ok": False, "error": "淘宝浏览器正在使用中（发布/扫码），请稍后再识别。"}
            self.login_open = True

        def _worker() -> None:
            try:
                from playwright.sync_api import sync_playwright

                self.log(f"🔍 开始识别 {len(names)} 个淘宝号的带货层级与赛道（会依次打开浏览器，请勿操作）...")
                with sync_playwright() as p:
                    for name in names:
                        d = TB_ACCOUNTS_DIR / name
                        if not d.is_dir():
                            continue
                        ctx = None
                        try:
                            ctx = p.chromium.launch_persistent_context(
                                user_data_dir=str(d),
                                channel="msedge",
                                headless=False,
                                viewport={"width": 1340, "height": 880},
                                args=["--disable-blink-features=AutomationControlled"],
                            )
                            page = ctx.pages[0] if ctx.pages else ctx.new_page()
                            info = self._capture_profile(page)
                            if "login.taobao.com" in (page.url or ""):
                                self.log(f"⚠️ 淘宝号【{name}】登录已失效，请点「扫码」重新登录后再识别。")
                            elif info:
                                self._save_profile(name, info)
                            else:
                                self.log(f"⚠️ 淘宝号【{name}】没读到光合个人卡片（页面可能改版），可在列表里手动设置带货/赛道。")
                        except Exception as e:
                            self.log(f"❌ 识别淘宝号【{name}】失败: {str(e)[:140]}")
                        finally:
                            if ctx is not None:
                                try:
                                    ctx.close()
                                except Exception:
                                    pass
                self.log("✅ 淘宝账号等级识别完成，列表已按「可带货 / 不可带货」分组。")
            except Exception as e:
                self.log(f"❌ 账号等级识别引擎异常: {str(e)[:160]}")
            finally:
                with self._lock:
                    self.login_open = False

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "count": len(names)}

    def add_account(self, account_name: str) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        if not clean:
            return {"ok": False, "error": "账号名称不能为空"}
        d = TB_ACCOUNTS_DIR / clean
        d.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "account": clean, "accounts": self.list_accounts(), "account_details": self.list_accounts_info()}

    def delete_account(self, account_name: str) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        with self._lock:
            if self.publishing or self.login_open:
                return {"ok": False, "error": "请先关闭淘宝浏览器/停止发布后再删除账号"}
        d = TB_ACCOUNTS_DIR / clean
        if not d.is_dir():
            return {"ok": False, "error": f"淘宝号【{clean}】不存在"}
        try:
            shutil.rmtree(d)
        except Exception as e:
            return {"ok": False, "error": f"删除淘宝账号目录失败: {e}"}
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
                "logs": list(self.logs[-120:]),
            }

    def request_stop(self) -> None:
        with self._lock:
            if self.publishing:
                self.stop_requested = True
        self.log("⚠️ 已请求停止后续淘宝光合平台自动上传任务...")

    def _detect_tb_nickname(self, page: Any) -> str:
        """Auto-detects the logged-in Taobao Guanghe nickname from DOM near '逛逛号' / '普通达人' / header."""
        try:
            url = (page.url or "").lower()
            if "login.taobao.com" in url or "creator.guanghe.taobao.com" not in url:
                return ""
            raw = page.evaluate(
                """() => {
                    const bad = new Set([
                        '淘宝·光合平台','光合平台','发布作品','发视频','发图文','消息','创作者服务',
                        '普通达人','优质达人','账号正常','查看记录','创作助手','公告','任务中心','内容管理'
                    ]);
                    const okName = (s) => {
                        if (!s) return '';
                        const t = String(s).replace(/[\\r\\n\\t]+/g, ' ').trim();
                        if (t.length < 1 || t.length > 26) return '';
                        if (bad.has(t) || /质量分|逛逛号|粉丝|关注|获赞|登录|注册|发布|光合平台|创作者/.test(t)) return '';
                        return t;
                    };
                    // 1. Check standard nickname selectors
                    for (const sel of [
                        '[class*="nick"]', '[class*="userName"]', '[class*="user-name"]',
                        '[class*="accountName"]', '[class*="account-name"]', '[class*="creator-name"]'
                    ]) {
                        for (const el of document.querySelectorAll(sel)) {
                            const n = okName(el.textContent);
                            if (n) return n;
                        }
                    }
                    // 2. Guanghe right card: text right above "逛逛号:" / "普通达人"
                    const all = [...document.querySelectorAll('div, span, p, a')];
                    const anchor = all.find(el => el.children.length === 0 && /逛逛号[:：]/.test(el.textContent || ''));
                    if (anchor && anchor.parentElement && anchor.parentElement.parentElement) {
                        const card = anchor.parentElement.parentElement;
                        for (const el of card.querySelectorAll('div, span, p, h1, h2, h3, strong')) {
                            if (el.children.length > 1) continue;
                            const n = okName(el.textContent);
                            if (n) return n;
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
        src = TB_ACCOUNTS_DIR / old_name
        dst = TB_ACCOUNTS_DIR / clean_new
        if not src.is_dir():
            return old_name
        if dst.exists():
            if old_name.startswith("新淘宝") or old_name.startswith("默认淘宝"):
                for k in range(2, 50):
                    cand = TB_ACCOUNTS_DIR / f"{clean_new}_{k}"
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
                publish_ledger.rename_uid("taobao", old_name, clean_new)
                return clean_new
            except OSError:
                time.sleep(0.5)
        return old_name

    def open_account_login_window(self, account_name: str = "") -> Dict[str, Any]:
        raw_acc = (account_name or "").strip()
        if not raw_acc:
            existing = set(self.list_accounts())
            for i in range(1, 200):
                cand = f"新淘宝逛逛号{i}"
                if cand not in existing:
                    raw_acc = cand
                    break
        clean_acc = sanitize_filename(raw_acc or "默认淘宝逛逛号1", max_len=28)
        with self._lock:
            if self.login_open or self.publishing:
                return {"ok": False, "error": "当前已有淘宝光合浏览器窗口正在运行，请先关闭该窗口后再操作。"}
            self.login_open = True

        profile_dir = TB_ACCOUNTS_DIR / clean_acc
        profile_dir.mkdir(parents=True, exist_ok=True)

        def _login_worker() -> None:
            detected_nick = ""
            detected_profile: Dict[str, Any] = {}
            api_hits: Dict[str, Any] = {}
            cps_checked = False
            announced = False
            try:
                from playwright.sync_api import sync_playwright

                self.log(
                    f"📱 正在打开淘宝光合账号【{clean_acc}】专属浏览器窗口，请用手机淘宝扫码登录"
                    "（登录后将自动识别逛逛号真实昵称，关闭窗口即可永久保存）..."
                )
                with sync_playwright() as p:
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel="msedge",
                        headless=False,
                        viewport={"width": 1340, "height": 880},
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    ctx.on("response", self._api_hit_recorder(api_hits))
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(TB_HOME_URL, timeout=60_000)

                    ticks = 0
                    while len(ctx.pages) > 0:
                        try:
                            cur_page = ctx.pages[0]
                            cur_page.wait_for_timeout(1200)
                            ticks += 1
                            if not detected_nick and ticks >= 2 and ticks % 2 == 0:
                                nick = self._detect_tb_nickname(cur_page)
                                if nick:
                                    detected_nick = nick
                                    self.log(f"🏷️ 已自动识别到淘宝光合昵称：【{detected_nick}】（关闭浏览器后自动同步账号名）")
                            if not detected_profile and ticks >= 3 and ticks % 3 == 0:
                                info = self._read_profile(cur_page)
                                if info.get("gg_id") or "level" in info:
                                    detected_profile = info
                            # 登录成功进到光合首页后，平台接口会返回层级/粉丝/专注领域/昵称
                            api_info = parse_guanghe_api(self._read_api_hits(api_hits))
                            api_nick = sanitize_filename(str(api_info.get("nick") or ""), max_len=24)
                            if api_nick and api_nick != detected_nick:
                                # 接口里的昵称最准，覆盖从页面文字猜的昵称
                                detected_nick = api_nick
                                self.log(f"🏷️ 已识别到淘宝光合昵称：【{detected_nick}】（关闭浏览器后自动同步账号名）")
                            if "level" in api_info and not cps_checked:
                                # 顺手在新标签页打开「基础权益」读商品推广开通状态，读完自动关掉
                                cps_checked = True
                                tab = None
                                try:
                                    tab = ctx.new_page()
                                    tab.goto(TB_AUTHORITY_URL, timeout=45_000)
                                    for _ in range(20):
                                        if "cps_invite" in api_hits:
                                            break
                                        tab.wait_for_timeout(500)
                                    self._read_api_hits(api_hits)
                                except Exception:
                                    pass
                                finally:
                                    if tab is not None:
                                        try:
                                            tab.close()
                                        except Exception:
                                            pass
                                    try:
                                        cur_page.bring_to_front()
                                    except Exception:
                                        pass
                                api_info = parse_guanghe_api(self._read_api_hits(api_hits))
                            if api_info and "level" in api_info:
                                merged = dict(detected_profile)
                                merged.update(api_info)
                                merged["source"] = "api"
                                detected_profile = merged
                                if cps_checked and not announced:
                                    announced = True
                                    lv = api_info.get("level")
                                    st = sell_status(merged, int(load_config().get("tb_min_sell_level", 2) or 2))
                                    self.log(
                                        f"🪪 已读到账号信息：层级 {'未分层' if lv == 0 else f'G{lv}'} · 粉丝 {api_info.get('fans', '-')}"
                                        f" · 专注领域 {api_info.get('focus') or '-'} → {'✅ 可带货' if st['can_sell'] else '⛔ ' + st['reason']}"
                                        "（关闭浏览器后保存到账号列表）"
                                    )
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
                        self.log(f"✨ 已自动将淘宝账号【{clean_acc}】更名为真实昵称【{final_name}】！")
                if detected_profile:
                    self._save_profile(final_name, detected_profile)
                self.log(f"✅ 淘宝光合账号【{final_name}】浏览器已关闭，登录状态已永久保存至本地独立目录！")
            except Exception as e:
                self.log(f"❌ 打开淘宝光合登录浏览器失败: {str(e)[:180]}")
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
                "niche": video_niche(mp4, niche_list(cfg)),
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
            raw_accs = [account_name or cfg.get("tb_default_account", "默认淘宝逛逛号1")]

        seen_acc: set[str] = set()
        target_accs: List[str] = []
        for a in raw_accs:
            c = sanitize_filename(str(a), 28)
            if c and c not in seen_acc:
                seen_acc.add(c)
                target_accs.append(c)

        source_recs = records if records is not None else self.collect_latest_batch_records()
        max_cnt = max(0, int(cfg.get("tb_max_publish_count", 20) or 0))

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
            if publish_ledger.has_unknown_lock("taobao", acc):
                skipped_notes.append(f"【{acc}】存在 UNKNOWN 待对账任务已跳过")
                continue
            acc_niche = str(load_meta(TB_ACCOUNTS_DIR / acc).get("niche") or "")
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
                    platform="taobao",
                    uid=acc,
                    output_path=r["output_path"],
                    title=r.get("title") or "",
                    full_caption=r.get("full_caption") or "",
                    product_kw=str(r.get("product_kw") or ""),
                    creative_id=r.get("creative_id"),
                )
            claimed = publish_ledger.claim_batch(
                "taobao", acc, limit=max_cnt,
                accept=lambda row, _n=acc_niche: niche_allows(_n, _niche_of(str(row.get("output_path") or ""))),
            )
            if claimed:
                account_batches.append((acc, claimed))
            else:
                skipped_notes.append(f"【{acc}·{acc_niche or '未设赛道'}】没有同赛道的新待发视频")

        if not account_batches:
            detail = "；".join(skipped_notes) if skipped_notes else "没有找到待发视频"
            return {"ok": False, "error": f"未能启动淘宝发布：{detail}"}

        total_jobs = sum(len(b) for _, b in account_batches)
        with self._lock:
            if self.publishing or self.login_open:
                for _, b in account_batches:
                    publish_ledger.release_unstarted(b)
                return {"ok": False, "error": "当前已有淘宝光合浏览器任务正在运行中。"}
            self.publishing = True
            self.stop_requested = False
            self.total = total_jobs
            self.completed = 0
            self.failed = 0

        if skipped_notes:
            self.log("ℹ️ 淘宝多账号预检提示：" + "；".join(skipped_notes))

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
                self.log(f"🧩 启动淘宝光合多账号矩阵发布：共 {total_accs} 个账号（{names_str}），合计 {self.total} 条任务")
            for a_idx, (acc, items) in enumerate(account_batches, start=1):
                if self.stop_requested:
                    publish_ledger.release_unstarted(items)
                    continue
                if total_accs > 1:
                    self.log(f"👤 [{a_idx}/{total_accs}] 切换至淘宝光合号【{acc}】（独立浏览器目录 · 本号 {len(items)} 条）")
                self._run_single_account_batch(items, acc)
            self.log(f"🎉 淘宝光合批量发布队列结束：成功 {self.completed} 条，失败 {self.failed} 条。")
        except Exception as e:
            self.log(f"❌ 淘宝光合发布引擎异常: {str(e)[:180]}")
        finally:
            with self._lock:
                self.publishing = False

    def _navigate_to_video_editor(self, ctx: Any, page: Any) -> Any:
        """Opens Taobao Guanghe's '发视频' publisher page robustly (via direct URL or clicking '+ 发布作品 -> 发视频')."""
        page.goto(TB_HOME_URL, timeout=60_000)
        page.wait_for_timeout(2500)

        # Wait if redirected to Taobao QR login page
        if "login.taobao.com" in page.url or page.locator("text=/扫码登录|密码登录/").count() > 0:
            self.log("⚠️ 检测到淘宝光合尚未登录，请在弹出的浏览器窗口中用手机淘宝扫码登录（登录后将自动继续上传）...")
            page.wait_for_url("**/creator.guanghe.taobao.com/**", timeout=180_000)
            page.wait_for_timeout(2500)

        # Hover/click "+ 发布作品" -> "发视频" just as shown in Guanghe dashboard
        pub_menu = page.locator('text=/\\+\\s*发布作品|发布作品/').first
        if pub_menu.count() > 0:
            try:
                pub_menu.hover()
                page.wait_for_timeout(600)
            except Exception:
                try:
                    pub_menu.click()
                    page.wait_for_timeout(600)
                except Exception:
                    pass

        send_vid = page.locator('text=/^发视频$/').first
        if send_vid.count() > 0:
            pages_before = len(ctx.pages)
            try:
                send_vid.click()
                page.wait_for_timeout(2500)
                if len(ctx.pages) > pages_before:
                    page = ctx.pages[-1]
                    page.wait_for_load_state("domcontentloaded", timeout=20_000)
                    page.wait_for_timeout(1500)
            except Exception:
                pass

        # Fallback to direct video publish route if still no file input
        if page.locator('input[type="file"]').count() == 0:
            try:
                page.goto(TB_VIDEO_PUBLISH_URL, timeout=45_000)
                page.wait_for_timeout(2500)
            except Exception:
                pass
        return page

    def _run_single_account_batch(self, items: List[Dict[str, Any]], account_name: str) -> None:
        try:
            from playwright.sync_api import sync_playwright

            cfg = load_config()
            default_kw = (cfg.get("tb_default_product_kw") or "").strip()
            auto_match = bool(cfg.get("tb_auto_match_product", True))
            upload_cover = bool(cfg.get("tb_upload_cover", True))
            auto_click_pub = bool(cfg.get("tb_auto_click_publish", False))
            interval_sec = max(5, int(cfg.get("tb_publish_interval_sec", 30)))

            profile_dir = TB_ACCOUNTS_DIR / account_name
            profile_dir.mkdir(parents=True, exist_ok=True)

            self.log(f"🚀 启动淘宝光合平台自动上传发布：账号【{account_name}】| 本次待发 {len(items)} 条")

            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel="msedge",
                    headless=False,
                    viewport={"width": 1340, "height": 880},
                    args=["--disable-blink-features=AutomationControlled"],
                )
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                # 先识别账号层级：G2 以下（或没开通 CPS）只发作品、不挂车
                can_sell = True
                if bool(cfg.get("tb_skip_mount_below_level", True)):
                    try:
                        info = self._capture_profile(page)
                        if info:
                            self._save_profile(account_name, info)
                    except Exception as e:
                        self.log(f"⚠️ 读取淘宝号【{account_name}】层级失败，沿用上次识别结果: {str(e)[:100]}")
                    st = sell_status(load_meta(profile_dir), int(cfg.get("tb_min_sell_level", 2) or 2))
                    can_sell = bool(st["can_sell"])
                    if not can_sell:
                        self.log(f"🚫 淘宝号【{account_name}】{st['reason']}：本次只发作品、不挂车（到 G2 并开通 CPS 后自动开始带货）")

                for idx, rec in enumerate(items, start=1):
                    if self.stop_requested:
                        publish_ledger.release_unstarted(items[idx - 1 :])
                        self.log("⏹ 已按请求中止后续淘宝光合上传任务（未发任务已放回 SQLite 待发队列）。")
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
                        self.log(f"📤 [{idx}/{len(items)}] 正在进入淘宝光合「发视频」页并上传: {mp4_path.name}")
                        page = self._navigate_to_video_editor(ctx, page)

                        file_input = page.locator('input[type="file"][accept*="video"], input[type="file"]').first
                        file_input.wait_for(state="attached", timeout=45_000)
                        file_input.set_input_files(str(mp4_path))
                        self.log("⏳ 视频文件已注入，等待表单加载并填写标题与内容...")
                        page.wait_for_timeout(4000)

                        # 1. Fill Short Title (标题)
                        caption_txt = rec.get("full_caption") or rec.get("title") or mp4_path.stem
                        clean_title = re.sub(r"#\S+", "", rec.get("title") or mp4_path.stem).strip()
                        if "_" in clean_title:
                            clean_title = clean_title.split("_")[-1].strip() or clean_title
                        clean_title = clean_title[:28]

                        title_inp = page.locator(
                            'input[placeholder*="标题"], input[placeholder*="吸引人"], input[maxlength="30"], input[maxlength="20"]'
                        ).first
                        if title_inp.count() > 0:
                            try:
                                title_inp.click()
                                page.keyboard.press("Control+A")
                                page.keyboard.press("Backspace")
                                title_inp.fill(clean_title)
                                page.wait_for_timeout(400)
                            except Exception:
                                pass

                        # 2. Fill Description / Hashtags (正文/描述)
                        desc_box = page.locator(
                            'textarea[placeholder*="正文"], textarea[placeholder*="描述"], textarea[placeholder*="内容"], '
                            'textarea[placeholder*="分享"], div[contenteditable="true"]'
                        ).first
                        if desc_box.count() > 0:
                            try:
                                desc_box.click()
                                page.keyboard.press("Control+A")
                                page.keyboard.press("Backspace")
                                for token in re.split(r"(\s+)", caption_txt):
                                    if token.startswith("#"):
                                        page.keyboard.type(token, delay=30)
                                        page.wait_for_timeout(350)
                                        page.keyboard.press("Space")
                                    else:
                                        page.keyboard.type(token, delay=12)
                            except Exception:
                                pass

                        # 3. Optional matching cover image upload (同名封面图)
                        if upload_cover:
                            covers = matching_images(mp4_path)
                            if covers:
                                img_inp = page.locator('input[type="file"][accept*="image"]').first
                                if img_inp.count() > 0:
                                    try:
                                        img_inp.set_input_files(str(covers[0]))
                                        self.log(f"🖼️ 已同步上传同名封面图: {covers[0].name}")
                                        page.wait_for_timeout(1200)
                                    except Exception:
                                        pass

                        # 4. 1-Click Taobao Product Auto-Matching (2.2V P1-03: Catalog exact ID > Visual+Spec Guard!)
                        prod_kw = default_kw if can_sell else ""
                        exact_catalog_match = False
                        if not can_sell:
                            pass
                        elif not prod_kw:
                            sku_hit = product_catalog.match_sku_for_platform(f"{mp4_path.stem} {caption_txt}", "taobao")
                            if sku_hit:
                                prod_kw = sku_hit["matched_id"]
                                exact_catalog_match = True
                                self.log(f"📦 命中已认证商品货盘 SKU【{sku_hit['name']}】→ 精确淘宝ID: {prod_kw}")
                        if not can_sell:
                            pass
                        elif not prod_kw and auto_match:
                            prod_kw = extract_product_search_keyword(
                                filename_stem=mp4_path.stem,
                                full_caption=caption_txt,
                                cfg=cfg,
                                indexed_kw=str(rec.get("product_kw") or ""),
                            )
                            if prod_kw:
                                self.log(f"🧠 自动提取本条淘宝搜品词: 【{prod_kw}】")
                        elif not prod_kw:
                            prod_kw = str(rec.get("product_kw") or "").strip()

                        mounted_ok = True
                        if prod_kw:
                            check_visual = bool(cfg.get("enable_visual_mount_check", True)) and not exact_catalog_match and not prod_kw.isdigit()
                            mounted_ok = self._try_mount_taobao_product(
                                page,
                                prod_kw,
                                video_path=mp4_path,
                                video_text=f"{mp4_path.stem} {caption_txt}",
                                verify_visual=check_visual,
                                explicit=bool(default_kw) or exact_catalog_match,
                            )

                        if prod_kw and not mounted_ok and auto_click_pub:
                            publish_ledger.mark_state(job_id, "REVIEW", f"未确认挂载淘宝宝贝[{prod_kw}]，已拦截自动发布")
                            with self._lock:
                                self.failed += 1
                            self.log(f"⚠️ [{idx}/{len(items)}] 未能确认挂载淘宝宝贝【{prod_kw}】，已拦截自动发布并转入 REVIEW 人工复核！")
                            continue

                        # 5. Wait for video upload/transcode completion (checks stop_requested every 1s!)
                        self.log("⏳ 正在等待淘宝光合视频上传转码就绪...")
                        pub_btn = None
                        ready = False
                        for _ in range(150):
                            if self.stop_requested:
                                publish_ledger.release_unstarted(items[idx - 1 :])
                                self.log("⏹ 已立即响应停止请求，未发任务已放回待发队列。")
                                break
                            page.wait_for_timeout(1000)
                            uploading = False
                            try:
                                up_loc = page.locator('text=/正在上传|上传中|转码中|取消上传/').first
                                uploading = up_loc.count() > 0 and up_loc.is_visible()
                            except Exception:
                                uploading = False
                            cand_btn = page.locator('button:text-is("立即发布"), button:text-is("发布作品")').or_(
                                page.locator("button").filter(has_text=_btn_rx("发布"))
                            ).last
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
                            raise RuntimeError("等待淘宝视频上传就绪超时，请在窗口内检查上传状态。")

                        if auto_click_pub:
                            if not publish_ledger.mark_submitting(job_id, job_tok):
                                raise RuntimeError("账本租约已失效，停止重复提交")
                            try:
                                pub_btn.scroll_into_view_if_needed(timeout=3000)
                            except Exception:
                                pass
                            pub_btn.click()
                            # 注意：侧边栏常驻"作品管理"文字，不能作为成功依据；只认成功提示或离开发布页
                            accepted = False
                            for _ in range(15):
                                page.wait_for_timeout(1000)
                                try:
                                    confirm = page.locator('button:has-text("确认发布"), button:has-text("确定发布")').last
                                    if confirm.count() > 0 and confirm.is_visible():
                                        confirm.click()
                                        continue
                                except Exception:
                                    pass
                                if "publish/video" not in page.url:
                                    accepted = True
                                    break
                                try:
                                    toast = page.locator('text=/发布成功|提交成功|已提交审核/').first
                                    if toast.count() > 0 and toast.is_visible():
                                        accepted = True
                                        break
                                except Exception:
                                    pass
                            if accepted:
                                publish_ledger.mark_state(job_id, "ACCEPTED", "淘宝光合页面确认已受理")
                                with self._lock:
                                    self.completed += 1
                                self.log(f"✅ [{idx}/{len(items)}] 淘宝光合已受理发布: {mp4_path.name}")
                            else:
                                publish_ledger.mark_state(job_id, "UNKNOWN", "已点击发布但未检测到明确回执，需人工核对")
                                self.log(f"⚠️ [{idx}/{len(items)}] 已点击发布但未检测到明确回执，已标为 UNKNOWN 锁定防重发。")
                        else:
                            publish_ledger.mark_state(job_id, "WAIT_HUMAN", "半自动模式已填好表单，等待人工核对点击发布")
                            with self._lock:
                                self.completed += 1
                            self.log(
                                f"📝 [{idx}/{len(items)}] 已填好视频/标题/宝贝（半自动模式 WAIT_HUMAN，请在浏览器核对后手动点发布；等待 12 秒）"
                            )
                            page.wait_for_timeout(12000)

                        if idx < len(items) and not self.stop_requested:
                            self.log(f"🕒 防刷屏间隔等待 {interval_sec} 秒后继续下一条...")
                            time.sleep(interval_sec)

                    except Exception as item_err:
                        publish_ledger.mark_state(job_id, "REVIEW", str(item_err)[:180])
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ [{idx}/{len(items)}] 淘宝光合上传异常: {str(item_err)[:160]}")

                try:
                    ctx.close()
                except Exception:
                    pass
        except Exception as e:
            publish_ledger.release_unstarted(items)
            self.log(f"❌ 淘宝光合号【{account_name}】发布引擎异常: {str(e)[:180]}")

    def _try_mount_taobao_product(
        self,
        page: Any,
        prod_kw: str,
        video_path: Optional[Path] = None,
        video_text: str = "",
        verify_visual: bool = False,
        explicit: bool = False,
    ) -> bool:
        """Clicks Taobao Guanghe '添加宝贝/关联商品', searches `prod_kw`, picks the best-matching card, verifies, mounts."""
        cfg = load_config()
        try:
            # 注意：CSS 选择器和 text=/正则/ 不能写在同一个逗号列表里（Playwright 会直接抛语法错误，
            # 旧版因此每次都进 except，淘宝挂车从未真正执行），这里分两段查找。
            add_btn = page.locator(
                'button:has-text("添加宝贝"), button:has-text("添加商品"), button:has-text("关联商品"), '
                'button:has-text("选择宝贝")'
            ).first
            if add_btn.count() == 0:
                add_btn = page.locator("text=/添加宝贝|添加商品|关联商品|同款挂品|挂载商品/").first
            if add_btn.count() == 0:
                self.log("ℹ️ 当前页面未找到【添加宝贝/关联商品】入口。")
                return False
            add_btn.click()
            page.wait_for_timeout(1800)

            def _verify_first_tb_candidate() -> bool:
                if not verify_visual or video_path is None:
                    return True
                try:
                    modal = page.locator('[class*="dialog"], [class*="modal"], [class*="drawer"]').last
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
                        self.log(f"🛡️ 防串货校验拦截淘宝宝贝【{prod_kw}】：{v_res['reason']}")
                        return False
                    self.log(f"🛡️ 防串货校验通过淘宝宝贝【{prod_kw}】：{v_res['reason']}")
                except Exception:
                    pass
                return True

            def _search_and_pick(keyword: str) -> bool:
                search_inp = page.locator(
                    'input[placeholder*="宝贝"], input[placeholder*="商品"], input[placeholder*="搜索"], '
                    'input[placeholder*="链接"], input[placeholder*="ID"], input[placeholder*="关键词"]'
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
                    page.wait_for_timeout(2200)

                add_btns = page.locator(
                    '[class*="modal"] button:has-text("添加"), [class*="modal"] button:has-text("选择"), '
                    '[class*="dialog"] button:has-text("添加"), [class*="drawer"] button:has-text("添加"), '
                    '[class*="next-dialog"] button:has-text("添加"), [class*="next-dialog"] button:has-text("选择")'
                )
                # 2.3V: 读出每个结果卡片的标题，用与快手相同的智能匹配挑同款，而不是盲选第一个
                cands: List[Dict[str, Any]] = []
                for i in range(min(add_btns.count(), 20)):
                    b = add_btns.nth(i)
                    try:
                        if not (b.is_visible() and b.is_enabled()):
                            continue
                        info = b.evaluate(
                            """(btn) => {
                                const t = (btn.innerText || '').replace(/\s+/g, '');
                                if (t.length > 4) return null;           // 跳过"完成添加"等确认按钮
                                let n = btn;
                                for (let k = 0; k < 7 && n; k++) {
                                    n = n.parentElement;
                                    if (!n) break;
                                    const txt = (n.innerText || '').replace(/\s+/g, ' ').trim();
                                    const img = n.querySelector('img');
                                    if (img && txt.length >= 6 && txt.length <= 300) return {label: txt, img: img.src || ''};
                                    if (txt.length > 300) break;
                                }
                                return null;
                            }"""
                        )
                    except Exception:
                        info = None
                    if info and info.get("label"):
                        cands.append({"label": str(info["label"])[:160], "img": str(info.get("img") or ""), "i": i})
                if cands:
                    chosen, why = choose_candidate(
                        cands, clean_search_keyword(prod_kw) or prod_kw, video_text, cfg, explicit=explicit, single_fallback=False, platform_cn="淘宝选品结果"
                    )
                    if chosen is None:
                        self.log(f"ℹ️ 淘宝搜索结果里没有【{prod_kw}】的同款：{why}")
                        return False
                    if verify_visual and video_path is not None and chosen.get("img", "").startswith("http"):
                        try:
                            import httpx
                            r = httpx.get(chosen["img"], timeout=6.0)
                            img_bytes = r.content if (r.status_code == 200 and len(r.content) > 500) else None
                        except Exception:
                            img_bytes = None
                        v_res = verify_candidate_match(video_path, video_text, chosen["label"], img_bytes)
                        if not v_res["ok"]:
                            self.log(f"🛡️ 防串货校验拦截淘宝宝贝【{chosen['label'][:30]}】：{v_res['reason']}")
                            return False
                    self.log(f"🎯 淘宝候选 {len(cands)} 个，选中【{chosen['label'][:36]}】（{why}）")
                    add_btns.nth(int(chosen["i"])).click()
                    page.wait_for_timeout(800)
                    confirm_btn = page.locator(
                        'button:has-text("确定"), button:has-text("确认"), button:has-text("完成"), button:has-text("完成添加")'
                    ).last
                    if confirm_btn.count() > 0 and confirm_btn.is_visible():
                        try:
                            confirm_btn.click()
                            page.wait_for_timeout(800)
                        except Exception:
                            pass
                    return True

                row_add = add_btns.first
                if row_add.count() > 0 and row_add.is_enabled():
                    if not _verify_first_tb_candidate():
                        return False
                    row_add.click()
                    page.wait_for_timeout(800)
                    confirm_btn = page.locator(
                        'button:has-text("确定"), button:has-text("确认"), button:has-text("完成"), button:has-text("完成添加")'
                    ).last
                    if confirm_btn.count() > 0 and confirm_btn.is_visible():
                        try:
                            confirm_btn.click()
                            page.wait_for_timeout(800)
                        except Exception:
                            pass
                    return True

                item_chk = page.locator(
                    '[class*="dialog"] input[type="checkbox"], [class*="modal"] input[type="checkbox"], '
                    '[class*="drawer"] input[type="checkbox"], [class*="next-checkbox"] input'
                ).first
                if item_chk.count() > 0:
                    if not _verify_first_tb_candidate():
                        return False
                    item_chk.click()
                    page.wait_for_timeout(600)
                    confirm_btn = page.locator(
                        'button:has-text("确定"), button:has-text("确认"), button:has-text("完成")'
                    ).last
                    if confirm_btn.count() > 0:
                        confirm_btn.click()
                        page.wait_for_timeout(1000)
                        return True
                return False

            for q in (search_keyword_fallbacks(prod_kw) or [prod_kw]):
                if _search_and_pick(q):
                    self.log(f"🛒 已在淘宝光合平台一键自动匹配并挂载宝贝：【{q}】")
                    return True

            catalog_tab = page.locator('text=/淘宝联盟|选品库|全网商品|找同款|高佣商品|商品库/').first
            if catalog_tab.count() > 0:
                try:
                    catalog_tab.click()
                    page.wait_for_timeout(1400)
                    for q in (search_keyword_fallbacks(prod_kw) or [prod_kw]):
                        if _search_and_pick(q):
                            self.log(f"🛒 已从淘宝选品库一键搜索并挂载宝贝：【{q}】")
                            return True
                except Exception:
                    pass

            close_btn = page.locator('.next-dialog-close, .ant-modal-close, button:has-text("取消")').last
            if close_btn.count() > 0:
                try:
                    close_btn.click()
                except Exception:
                    pass
            self.log(f"ℹ️ 淘宝选品弹窗中未搜到【{prod_kw}】。")
            return False
        except Exception as e:
            self.log(f"ℹ️ 淘宝自动挂宝贝异常 ({str(e)[:80]})")
            return False


tb_publisher = TaobaoGuanghePublisherManager()
