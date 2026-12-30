"""Shared multi-account web publisher used by the Douyin (抖音) and JD (京东) creator-platform uploaders.

Mirrors the Kuaishou / Taobao publishers (persistent Edge profile per account, SQLite ledger,
semi-auto mode that keeps filled tabs, failure screenshots) so new platforms only implement:
  - how to reach the upload page / detect login
  - how to fill title & description
  - how to mount a product (挂车)
"""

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
from .config import OUTPUT_DIR, WORKSPACE_DIR, load_config
from .file_workflow import list_videos, matching_images
from .ks_publisher import _btn_rx, clean_search_keyword, extract_product_search_keyword, search_keyword_fallbacks
from .network_route import edge_launch_options
from .product_matcher import choose_candidate, product_catalog, verify_candidate_match
from .publish_ledger import publish_ledger
from .runtime_log import append_runtime_log

_SKIP_FOLDER_NAMES = {"制作成功", "制作失败", "output", "videos", "input"}


def folder_hint_for(mp4_path: Path) -> str:
    """商品文件夹名（如 带货\\紫薯芋圆\\制作成功）也是强商品线索。"""
    for anc in (mp4_path.parent, mp4_path.parent.parent):
        nm = anc.name
        if nm and nm not in _SKIP_FOLDER_NAMES and not nm.startswith("batch_"):
            return nm
    return ""


_CARD_INFO_JS = """(btn) => {
    const t = (btn.innerText || '').replace(/\\s+/g, '');
    if (t.length > 4) return null;           // 跳过"完成添加/确认选择"等底部按钮
    let n = btn;
    for (let k = 0; k < 7 && n; k++) {
        n = n.parentElement;
        if (!n) break;
        const txt = (n.innerText || '').replace(/\\s+/g, ' ').trim();
        const img = n.querySelector('img');
        if (img && txt.length >= 6 && txt.length <= 300) return {label: txt, img: img.src || ''};
        if (txt.length > 300) break;
    }
    return null;
}"""

MODAL_SCOPES = (
    '[role="dialog"], [class*="modal"], [class*="Modal"], [class*="dialog"], [class*="Dialog"], '
    '[class*="drawer"], [class*="Drawer"]'
)


class CreatorPublisherBase:
    # --- subclass configuration -------------------------------------------------
    platform = "generic"          # ledger platform key, e.g. "douyin" / "jd"
    cn = "平台"                    # 中文平台名，用于日志
    cfg_prefix = "xx"             # 配置前缀，如 dy_ / jd_
    account_prefix = "新账号"       # 自动命名前缀
    default_account = "默认账号1"
    accounts_dir: Path = WORKSPACE_DIR / "generic_accounts"
    home_url = ""
    login_url_markers: tuple = ("login", "passport")
    login_text_re = "扫码登录|手机号登录|密码登录"
    publish_page_markers: tuple = ()   # URL 片段：仍停留在发布页
    success_url_markers: tuple = ()    # URL 片段：发布后跳转到作品管理
    success_toast_re = "发布成功|提交成功|已提交审核|作品已提交"
    uploading_re = "正在上传|上传中|转码中|取消上传"
    catalog_id_key = ""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.publishing = False
        self.login_open = False
        self.stop_requested = False
        self.total = 0
        self.completed = 0
        self.failed = 0
        self.logs: List[str] = []

    @property
    def debug_dir(self) -> Path:
        return WORKSPACE_DIR / "debug" / self.platform

    def cfg(self, cfg: Dict[str, Any], key: str, default: Any = None) -> Any:
        return cfg.get(f"{self.cfg_prefix}_{key}", default)

    # --- logging / status -------------------------------------------------------
    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        append_runtime_log(self.cn, msg)
        with self._lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]

    def list_accounts(self) -> List[str]:
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        accs = sorted([d.name for d in self.accounts_dir.iterdir() if d.is_dir()])
        if not accs:
            (self.accounts_dir / self.default_account).mkdir(parents=True, exist_ok=True)
            accs = [self.default_account]
        return accs

    def list_accounts_info(self) -> List[Dict[str, Any]]:
        res: List[Dict[str, Any]] = []
        for name in self.list_accounts():
            d = self.accounts_dir / name
            has_cookie = (d / "Default" / "Network" / "Cookies").is_file() or (d / "Default" / "Cookies").is_file()
            counts = publish_ledger.get_counts(self.platform, name)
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
        d = self.accounts_dir / clean
        if not clean or not d.is_dir():
            return {"ok": False, "error": f"{self.cn}号【{clean}】不存在"}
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
        (self.accounts_dir / clean).mkdir(parents=True, exist_ok=True)
        return {"ok": True, "account": clean, "accounts": self.list_accounts(), "account_details": self.list_accounts_info()}

    def delete_account(self, account_name: str) -> Dict[str, Any]:
        clean = sanitize_filename(account_name or "", max_len=28)
        with self._lock:
            if self.publishing or self.login_open:
                return {"ok": False, "error": f"请先关闭{self.cn}浏览器/停止发布后再删除账号"}
        d = self.accounts_dir / clean
        if not d.is_dir():
            return {"ok": False, "error": f"{self.cn}号【{clean}】不存在"}
        try:
            shutil.rmtree(d)
        except Exception as e:
            return {"ok": False, "error": f"删除{self.cn}账号目录失败: {e}"}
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
        self.log(f"⚠️ 已请求停止后续{self.cn}自动上传任务...")

    # --- login window -----------------------------------------------------------
    def _launch(self, p: Any, profile_dir: Path) -> Any:
        return p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="msedge",
            headless=False,
            viewport={"width": 1340, "height": 880},
            **edge_launch_options("--disable-blink-features=AutomationControlled"),
        )

    def _is_login_page(self, page: Any) -> bool:
        try:
            url = (page.url or "").lower()
            if any(m in url for m in self.login_url_markers):
                return True
            loc = page.locator(f"text=/{self.login_text_re}/").first
            return loc.count() > 0 and loc.is_visible()
        except Exception:
            return False

    _NICK_JS = """(bad) => {
        const badSet = new Set(bad);
        const okName = (s) => {
            if (!s) return '';
            const t = String(s).replace(/[\\r\\n\\t]+/g, ' ').trim();
            if (t.length < 1 || t.length > 24) return '';
            if (badSet.has(t) || /粉丝|关注|获赞|登录|注册|发布|创作|首页|消息|设置|退出|帮助|数据|管理/.test(t)) return '';
            return t;
        };
        for (const sel of ['[class*="nick"]', '[class*="userName"]', '[class*="user-name"]',
                           '[class*="accountName"]', '[class*="account-name"]', '[class*="name-"]']) {
            for (const el of document.querySelectorAll(sel)) {
                if (el.children.length > 1) continue;
                const n = okName(el.textContent);
                if (n) return n;
            }
        }
        return '';
    }"""

    def _detect_nickname(self, page: Any) -> str:
        try:
            if self._is_login_page(page):
                return ""
            raw = page.evaluate(self._NICK_JS, [self.cn])
            return sanitize_filename(str(raw or "").strip(), max_len=24) if raw else ""
        except Exception:
            return ""

    def _safe_rename_account_dir(self, old_name: str, new_name: str) -> str:
        clean_new = sanitize_filename(new_name, max_len=24)
        if not clean_new or clean_new == old_name:
            return old_name
        src = self.accounts_dir / old_name
        dst = self.accounts_dir / clean_new
        if not src.is_dir():
            return old_name
        if dst.exists():
            if not (old_name.startswith(self.account_prefix) or old_name == self.default_account):
                return old_name
            for k in range(2, 50):
                cand = self.accounts_dir / f"{clean_new}_{k}"
                if not cand.exists():
                    dst, clean_new = cand, cand.name
                    break
            else:
                return old_name
        for _ in range(6):
            try:
                src.rename(dst)
                publish_ledger.rename_uid(self.platform, old_name, clean_new)
                return clean_new
            except OSError:
                time.sleep(0.5)
        return old_name

    def open_account_login_window(self, account_name: str = "") -> Dict[str, Any]:
        raw_acc = (account_name or "").strip()
        if not raw_acc:
            existing = set(self.list_accounts())
            for i in range(1, 200):
                cand = f"{self.account_prefix}{i}"
                if cand not in existing:
                    raw_acc = cand
                    break
        clean_acc = sanitize_filename(raw_acc or self.default_account, max_len=28)
        with self._lock:
            if self.login_open or self.publishing:
                return {"ok": False, "error": f"当前已有{self.cn}浏览器窗口正在运行，请先关闭该窗口后再操作。"}
            self.login_open = True
        profile_dir = self.accounts_dir / clean_acc
        profile_dir.mkdir(parents=True, exist_ok=True)

        def _login_worker() -> None:
            detected = ""
            try:
                from playwright.sync_api import sync_playwright

                self.log(f"📱 正在打开{self.cn}账号【{clean_acc}】专属浏览器窗口，请扫码登录（关闭窗口即可永久保存登录）...")
                with sync_playwright() as p:
                    ctx = self._launch(p, profile_dir)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(self.home_url, timeout=60_000)
                    ticks = 0
                    while len(ctx.pages) > 0:
                        try:
                            cur = ctx.pages[0]
                            cur.wait_for_timeout(1200)
                            ticks += 1
                            if not detected and ticks >= 2 and ticks % 2 == 0:
                                nick = self._detect_nickname(cur)
                                if nick:
                                    detected = nick
                                    self.log(f"🏷️ 已识别到{self.cn}昵称：【{detected}】（关闭浏览器后自动同步账号名）")
                        except Exception:
                            break
                    try:
                        ctx.close()
                    except Exception:
                        pass
                final_name = clean_acc
                if detected and detected != clean_acc:
                    time.sleep(0.4)
                    final_name = self._safe_rename_account_dir(clean_acc, detected)
                self.log(f"✅ {self.cn}账号【{final_name}】浏览器已关闭，登录状态已保存至本地独立目录！")
            except Exception as e:
                self.log(f"❌ 打开{self.cn}登录浏览器失败: {str(e)[:180]}")
            finally:
                with self._lock:
                    self.login_open = False

        threading.Thread(target=_login_worker, daemon=True).start()
        return {"ok": True, "account": clean_acc}

    # --- batch / ledger ---------------------------------------------------------
    def collect_latest_batch_records(self, batch_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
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
                ) if OUTPUT_DIR.is_dir() else []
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
            raw_accs = [account_name or self.cfg(cfg, "default_account", self.default_account)]
        target_accs: List[str] = []
        for a in raw_accs:
            c = sanitize_filename(str(a), 28)
            if c and c not in target_accs:
                target_accs.append(c)

        source_recs = records if records is not None else self.collect_latest_batch_records()
        max_cnt = max(0, int(self.cfg(cfg, "max_publish_count", 20) or 0))
        account_batches: List[tuple] = []
        notes: List[str] = []
        niches = niche_list(cfg)
        _niche_cache: Dict[str, str] = {}

        def _niche_of(path_str: str, rec: Optional[Dict[str, Any]] = None) -> str:
            if rec is not None and "niche" in rec:
                return str(rec.get("niche") or "")
            if path_str not in _niche_cache:
                _niche_cache[path_str] = video_niche(Path(path_str), niches)
            return _niche_cache[path_str]

        for acc in target_accs:
            if publish_ledger.has_unknown_lock(self.platform, acc):
                notes.append(f"【{acc}】存在 UNKNOWN 待对账任务已跳过")
                continue
            acc_niche = str(load_meta(self.accounts_dir / acc).get("niche") or "")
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
                    platform=self.platform,
                    uid=acc,
                    output_path=r["output_path"],
                    title=r.get("title") or "",
                    full_caption=r.get("full_caption") or "",
                    product_kw=str(r.get("product_kw") or ""),
                    creative_id=r.get("creative_id"),
                )
            claimed = publish_ledger.claim_batch(
                self.platform, acc, limit=max_cnt,
                accept=lambda row, _n=acc_niche: niche_allows(_n, _niche_of(str(row.get("output_path") or ""))),
            )
            if claimed:
                account_batches.append((acc, claimed))
            else:
                notes.append(f"【{acc}·{acc_niche or '未设赛道'}】没有同赛道的新待发视频")
        if not account_batches:
            return {"ok": False, "error": f"未能启动{self.cn}发布：" + ("；".join(notes) if notes else "没有找到待发视频")}

        total_jobs = sum(len(b) for _, b in account_batches)
        with self._lock:
            if self.publishing or self.login_open:
                for _, b in account_batches:
                    publish_ledger.release_unstarted(b)
                return {"ok": False, "error": f"当前已有{self.cn}浏览器任务正在运行中。"}
            self.publishing = True
            self.stop_requested = False
            self.total = total_jobs
            self.completed = 0
            self.failed = 0
        if notes:
            self.log(f"ℹ️ {self.cn}多账号预检提示：" + "；".join(notes))
        threading.Thread(target=self._publish_multi_worker, args=(account_batches,), daemon=True).start()
        return {"ok": True, "queued": total_jobs, "account": account_batches[0][0], "accounts": [a for a, _ in account_batches]}

    def _publish_multi_worker(self, account_batches: List[tuple]) -> None:
        try:
            n = len(account_batches)
            for a_idx, (acc, items) in enumerate(account_batches, start=1):
                if self.stop_requested:
                    publish_ledger.release_unstarted(items)
                    continue
                if n > 1:
                    self.log(f"👤 [{a_idx}/{n}] 切换至{self.cn}号【{acc}】（本号 {len(items)} 条）")
                self._run_single_account_batch(items, acc)
            self.log(f"🎉 {self.cn}批量发布队列结束：成功 {self.completed} 条，失败 {self.failed} 条。")
        except Exception as e:
            self.log(f"❌ {self.cn}发布引擎异常: {str(e)[:180]}")
        finally:
            with self._lock:
                self.publishing = False

    # --- page helpers -----------------------------------------------------------
    def _debug_snapshot(self, page: Any, tag: str) -> str:
        try:
            d = self.debug_dir
            d.mkdir(parents=True, exist_ok=True)
            shots = sorted(d.glob("*.png"), key=lambda x: x.stat().st_mtime)
            for old in shots[:-60]:
                try:
                    old.unlink()
                except Exception:
                    pass
            fp = d / f"{datetime.now().strftime('%m%d_%H%M%S')}_{sanitize_filename(tag, 30)}.png"
            page.screenshot(path=str(fp), full_page=True, timeout=8000)
            return str(fp)
        except Exception:
            return ""

    def _dismiss_blockers(self, page: Any) -> None:
        """Closes guide/tip popups and discards leftover drafts (only inside dialogs/popovers)."""
        try:
            scopes = page.locator(
                '[role="dialog"], [class*="modal"], [class*="popover"], [class*="guide"], [class*="tour"], [class*="tooltip"]'
            )
            for txt in ("我知道了", "知道了", "跳过", "下次再说", "不再提示", "暂不", "关闭引导"):
                loc = scopes.locator("button").filter(has_text=_btn_rx(txt)).or_(
                    scopes.locator(f'span:text-is("{txt}"), div:text-is("{txt}")')
                )
                for i in range(min(loc.count(), 3)):
                    try:
                        el = loc.nth(i)
                        if el.is_visible():
                            el.click(timeout=1500)
                            page.wait_for_timeout(300)
                    except Exception:
                        pass
            draft = page.locator('[role="dialog"], [class*="modal"]').filter(has_text=re.compile("草稿|上次未发布|继续编辑"))
            if draft.count() > 0 and draft.first.is_visible():
                btns = draft.first.locator("button")
                btn = btns.filter(has_text=_btn_rx("放弃")).or_(btns.filter(has_text=_btn_rx("不继续"))).or_(
                    btns.filter(has_text=_btn_rx("取消"))
                ).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=1500)
                    self.log("🧹 检测到上次未发布的草稿提示，已放弃旧草稿（避免旧视频混入本次发布）。")
                    page.wait_for_timeout(500)
        except Exception:
            pass

    def _publish_button(self, page: Any) -> Any:
        return page.locator("button").filter(has_text=_btn_rx("发布")).or_(
            page.locator('button:text-is("立即发布"), button:text-is("发布视频"), button:text-is("发布作品")')
        ).or_(page.locator('div[role="button"]').filter(has_text=_btn_rx("发布")))

    def _is_uploading(self, page: Any) -> bool:
        try:
            up = page.locator(f"text=/{self.uploading_re}/").first
            return up.count() > 0 and up.is_visible()
        except Exception:
            return False

    def _upload_done_extra(self, page: Any) -> bool:
        """Platform-specific extra "upload finished" signal; default: no extra requirement."""
        return True

    def _on_publish_page(self, page: Any) -> bool:
        url = page.url or ""
        if any(m in url for m in self.success_url_markers):
            return False
        return any(m in url for m in self.publish_page_markers) if self.publish_page_markers else True

    def _type_rich(self, page: Any, text: str) -> None:
        for token in re.split(r"(\s+)", text):
            if token.startswith("#"):
                page.keyboard.type(token, delay=30)
                page.wait_for_timeout(400)
                page.keyboard.press("Space")
            elif token:
                page.keyboard.type(token, delay=12)

    # --- hooks for subclasses ---------------------------------------------------
    def _open_publish_page(self, ctx: Any, page: Any) -> Any:
        raise NotImplementedError

    def _fill_form(self, page: Any, rec: Dict[str, Any], mp4_path: Path, caption: str) -> None:
        raise NotImplementedError

    def _mount_product(
        self, page: Any, prod_kw: str, video_path: Path, video_text: str, verify_visual: bool, explicit: bool, cfg: Dict[str, Any]
    ) -> bool:
        raise NotImplementedError

    def _resolve_product(self, mp4_path: Path, rec: Dict[str, Any], caption: str, match_text: str, folder_hint: str, cfg: Dict[str, Any]) -> tuple:
        """Returns (prod_kw, exact) — exact=True when it is a verified ID/link from the catalog / default setting."""
        default_kw = str(self.cfg(cfg, "default_product_kw", "") or "").strip()
        if default_kw:
            return default_kw, True
        sku_hit = product_catalog.match_sku_for_platform(match_text, self.platform)
        if sku_hit:
            self.log(f"📦 命中已认证商品货盘 SKU【{sku_hit['name']}】→ {self.cn}商品: {sku_hit['matched_id']}")
            return str(sku_hit["matched_id"]), True
        if bool(self.cfg(cfg, "auto_match_product", True)):
            kw = extract_product_search_keyword(
                filename_stem=mp4_path.stem,
                full_caption=caption,
                cfg=cfg,
                indexed_kw=str(rec.get("product_kw") or "") or folder_hint,
            )
            if kw:
                self.log(f"🧠 自动识别本条{self.cn}搜品词: 【{kw}】")
            return kw, False
        return str(rec.get("product_kw") or "").strip(), False

    # --- generic "search modal → pick the same product card" mounting ------------
    def mount_via_search_modal(
        self,
        page: Any,
        keywords: List[str],
        prod_kw: str,
        video_path: Optional[Path],
        video_text: str,
        verify_visual: bool,
        explicit: bool,
        cfg: Dict[str, Any],
    ) -> bool:
        """In an already-open product picker dialog: search each keyword, read result cards, pick the same product."""
        scope = page.locator(MODAL_SCOPES)
        expanded: List[str] = []
        for k in keywords:
            for c in search_keyword_fallbacks(k):
                if c not in expanded:
                    expanded.append(c)
        for kw in expanded:
            search_inp = scope.locator(
                'input[placeholder*="商品"], input[placeholder*="宝贝"], input[placeholder*="搜索"], '
                'input[placeholder*="SKU"], input[placeholder*="sku"], input[placeholder*="ID"], '
                'input[placeholder*="链接"], input[placeholder*="关键词"]'
            ).last
            if search_inp.count() == 0:
                search_inp = page.locator(
                    'input[placeholder*="商品"], input[placeholder*="SKU"], input[placeholder*="搜索"], input[placeholder*="关键词"]'
                ).last
            if search_inp.count() > 0:
                try:
                    search_inp.click()
                    search_inp.fill("")
                    search_inp.fill(kw)
                    page.keyboard.press("Enter")
                    sbtn = scope.locator("button").filter(has_text=_btn_rx("搜索")).or_(
                        scope.locator("button").filter(has_text=_btn_rx("查询"))
                    ).last
                    if sbtn.count() > 0 and sbtn.is_visible():
                        sbtn.click()
                except Exception:
                    pass
                page.wait_for_timeout(2200)

            add_btns = scope.locator("button, a, span[role='button'], div[role='button']").filter(
                has_text=re.compile(r"^\s*(添\s*加|选\s*择|挂\s*载|关\s*联|添加商品|选择商品)\s*$")
            )
            cands: List[Dict[str, Any]] = []
            for i in range(min(add_btns.count(), 30)):
                b = add_btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    info = b.evaluate(_CARD_INFO_JS)
                except Exception:
                    info = None
                if info and info.get("label"):
                    cands.append({"label": str(info["label"])[:160], "img": str(info.get("img") or ""), "i": i})
            if not cands:
                self.log(f"ℹ️ {self.cn}选品弹窗里搜【{kw}】没有结果。")
                continue
            chosen, why = choose_candidate(
                cands, clean_search_keyword(prod_kw) or prod_kw, video_text, cfg, explicit=explicit, single_fallback=False, platform_cn=f"{self.cn}选品结果"
            )
            if chosen is None:
                self.log(f"ℹ️ {self.cn}搜索结果里没有【{prod_kw}】的同款：{why}")
                continue
            if verify_visual and video_path is not None and chosen.get("img", "").startswith("http"):
                try:
                    import httpx
                    r = httpx.get(chosen["img"], timeout=6.0)
                    img_bytes = r.content if (r.status_code == 200 and len(r.content) > 500) else None
                except Exception:
                    img_bytes = None
                v_res = verify_candidate_match(video_path, video_text, chosen["label"], img_bytes)
                if not v_res["ok"]:
                    self.log(f"🛡️ 防串货校验拦截【{chosen['label'][:30]}】：{v_res['reason']}")
                    continue
            self.log(f"🎯 {self.cn}候选 {len(cands)} 个，选中【{chosen['label'][:36]}】（{why}）")
            add_btns.nth(int(chosen["i"])).click()
            page.wait_for_timeout(800)
            confirm = scope.locator("button").filter(
                has_text=re.compile(r"^\s*(确\s*定|确\s*认|完\s*成|完成添加|确认添加|确认选择)\s*$")
            ).last
            try:
                if confirm.count() > 0 and confirm.is_visible() and confirm.is_enabled():
                    confirm.click()
                    page.wait_for_timeout(1000)
            except Exception:
                pass
            return True
        return False

    def _close_dialogs(self, page: Any) -> None:
        try:
            close = page.locator(MODAL_SCOPES).locator(
                '[class*="close"], button[aria-label="Close"], button[aria-label="close"]'
            ).or_(page.locator(MODAL_SCOPES).locator("button").filter(has_text=_btn_rx("取消"))).last
            if close.count() > 0 and close.is_visible():
                close.click(timeout=1500)
                page.wait_for_timeout(400)
        except Exception:
            pass

    # --- main per-account loop --------------------------------------------------
    def _run_single_account_batch(self, items: List[Dict[str, Any]], account_name: str) -> None:
        try:
            from playwright.sync_api import sync_playwright

            cfg = load_config()
            auto_click_pub = bool(self.cfg(cfg, "auto_click_publish", False))
            interval_sec = max(5, int(self.cfg(cfg, "publish_interval_sec", 30) or 30))
            semi_wait = max(0, int(self.cfg(cfg, "semi_auto_wait_sec", 180) or 0))
            upload_cover = bool(self.cfg(cfg, "upload_cover", True))

            profile_dir = self.accounts_dir / account_name
            profile_dir.mkdir(parents=True, exist_ok=True)
            self.log(f"🚀 启动{self.cn}自动上传发布：账号【{account_name}】| 待发 {len(items)} 条")

            with sync_playwright() as p:
                ctx = self._launch(p, profile_dir)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                for idx, rec in enumerate(items, start=1):
                    if self.stop_requested:
                        publish_ledger.release_unstarted(items[idx - 1 :])
                        self.log(f"⏹ 已中止后续{self.cn}上传（未发任务已放回待发队列）。")
                        break
                    job_id = int(rec["id"])
                    job_tok = str(rec["token"])
                    mp4_path = Path(rec["output_path"])
                    tag = f"[{idx}/{len(items)}]"
                    if not mp4_path.exists():
                        publish_ledger.mark_state(job_id, "REVIEW", "成片文件不存在")
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ {tag} 文件不存在: {mp4_path}")
                        continue

                    try:
                        if page.is_closed():
                            page = ctx.new_page()
                        self.log(f"📤 {tag} 正在打开{self.cn}发布页并上传: {mp4_path.name}")
                        page = self._open_publish_page(ctx, page)
                        self._dismiss_blockers(page)

                        file_input = page.locator('input[type="file"][accept*="video"]').or_(page.locator('input[type="file"]')).first
                        file_input.wait_for(state="attached", timeout=45_000)
                        file_input.set_input_files(str(mp4_path))
                        self.log("⏳ 视频文件已注入，正在填写标题与文案...")
                        page.wait_for_timeout(3000)

                        caption = rec.get("full_caption") or rec.get("title") or mp4_path.stem
                        self._dismiss_blockers(page)
                        self._fill_form(page, rec, mp4_path, caption)

                        if upload_cover:
                            covers = matching_images(mp4_path)
                            img_inp = page.locator('input[type="file"][accept*="image"]').first
                            if covers and img_inp.count() > 0:
                                try:
                                    img_inp.set_input_files(str(covers[0]))
                                    self.log(f"🖼️ 已尝试同步上传同名封面: {covers[0].name}")
                                    page.wait_for_timeout(1000)
                                except Exception:
                                    pass

                        folder_hint = folder_hint_for(mp4_path)
                        match_text = f"{folder_hint} {mp4_path.stem} {caption}".strip()
                        prod_kw, exact = self._resolve_product(mp4_path, rec, caption, match_text, folder_hint, cfg)

                        self.log(f"⏳ 正在等待{self.cn}视频上传/转码完成...")
                        ready = False
                        for _ in range(180):
                            if self.stop_requested:
                                break
                            page.wait_for_timeout(1000)
                            if self._is_uploading(page) or not self._upload_done_extra(page):
                                continue
                            btn = self._publish_button(page).last
                            try:
                                if btn.count() > 0 and btn.is_visible() and btn.is_enabled():
                                    ready = True
                                    break
                            except Exception:
                                pass
                        if self.stop_requested:
                            publish_ledger.release_unstarted(items[idx - 1 :])
                            self.log("⏹ 已立即响应停止请求，当前与后续未发任务已放回待发队列。")
                            break
                        if not ready:
                            raise RuntimeError(f"等待{self.cn}视频上传就绪超时，请检查网络或在窗口内确认。")

                        # 上传完成、表单稳定后再挂车
                        self._dismiss_blockers(page)
                        mounted_ok = True
                        if prod_kw:
                            verify_visual = bool(cfg.get("enable_visual_mount_check", True)) and not exact
                            mounted_ok = self._mount_product(page, prod_kw, mp4_path, match_text, verify_visual, exact, cfg)

                        if prod_kw and not mounted_ok and auto_click_pub:
                            shot = self._debug_snapshot(page, f"挂车失败_{prod_kw}")
                            publish_ledger.mark_state(
                                job_id, "REVIEW", f"未确认挂上{self.cn}商品[{prod_kw[:40]}]，已拦截自动发布" + (f"｜截图:{shot}" if shot else "")
                            )
                            with self._lock:
                                self.failed += 1
                            self.log(f"⚠️ {tag} 未能确认挂载商品【{prod_kw[:40]}】，已拦截自动发布并转入 REVIEW 复核。")
                            continue
                        if prod_kw and not mounted_ok:
                            self.log(f"✋ {tag} 半自动：本条未自动挂上商品，请在浏览器里手动添加商品后再点发布。")

                        if auto_click_pub:
                            if not publish_ledger.mark_submitting(job_id, job_tok):
                                raise RuntimeError("账本租约已失效，停止重复提交")
                            btn = self._publish_button(page).last
                            try:
                                btn.scroll_into_view_if_needed(timeout=3000)
                            except Exception:
                                pass
                            btn.click()
                            accepted = False
                            for _ in range(15):
                                page.wait_for_timeout(1000)
                                try:
                                    confirm = page.locator("button").filter(
                                        has_text=re.compile(r"^\s*(确认发布|确定发布|继续发布|仍要发布)\s*$")
                                    ).last
                                    if confirm.count() > 0 and confirm.is_visible():
                                        confirm.click()
                                        continue
                                except Exception:
                                    pass
                                if not self._on_publish_page(page):
                                    accepted = True
                                    break
                                try:
                                    toast = page.locator(f"text=/{self.success_toast_re}/").first
                                    if toast.count() > 0 and toast.is_visible():
                                        accepted = True
                                        break
                                except Exception:
                                    pass
                            if accepted:
                                publish_ledger.mark_state(job_id, "ACCEPTED", f"{self.cn}页面确认已受理")
                                with self._lock:
                                    self.completed += 1
                                self.log(f"✅ {tag} {self.cn}已受理发布: {mp4_path.name}")
                            else:
                                shot = self._debug_snapshot(page, "发布无回执")
                                publish_ledger.mark_state(
                                    job_id, "UNKNOWN", "已点击发布但未读到明确回执，需人工核对" + (f"｜截图:{shot}" if shot else "")
                                )
                                self.log(f"⚠️ {tag} 已点击发布但未检测到明确回执，已标为 UNKNOWN 锁定防重发。")
                        else:
                            self.log(
                                f"📝 {tag} 已填好视频/标题/商品（半自动），请在浏览器核对后点击【发布】；"
                                f"检测到发布后自动进入下一条（最多等 {semi_wait} 秒）"
                            )
                            human_published = False
                            for _ in range(semi_wait):
                                if self.stop_requested:
                                    break
                                try:
                                    page.wait_for_timeout(1000)
                                    if not self._on_publish_page(page):
                                        human_published = True
                                        break
                                except Exception:
                                    break
                            with self._lock:
                                self.completed += 1
                            if human_published:
                                publish_ledger.mark_state(job_id, "ACCEPTED", "半自动：人工核对后点击发布")
                                self.log(f"✅ {tag} 检测到已人工点击发布: {mp4_path.name}")
                            else:
                                publish_ledger.mark_state(job_id, "WAIT_HUMAN", "半自动模式已填好表单，等待人工核对点击发布")
                                if idx < len(items) and not self.stop_requested:
                                    try:
                                        if not page.is_closed():
                                            page = ctx.new_page()
                                            self.log(f"📑 {tag} 未检测到发布，已保留该标签页待你处理，下一条在新标签页继续。")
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
                            pass
                        publish_ledger.mark_state(job_id, "REVIEW", str(item_err)[:180])
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ {tag} {self.cn}上传异常: {str(item_err)[:160]}" + (f"（现场截图：{shot}）" if shot else ""))
                try:
                    ctx.close()
                except Exception:
                    pass
        except Exception as e:
            publish_ledger.release_unstarted(items)
            self.log(f"❌ {self.cn}号【{account_name}】发布引擎异常: {str(e)[:180]}")
