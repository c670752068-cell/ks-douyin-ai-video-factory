import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .asr_llm import sanitize_filename
from .config import OUTPUT_DIR, TB_ACCOUNTS_DIR, load_config
from .file_workflow import list_videos, matching_images
from .ks_publisher import extract_product_search_keyword
from .product_matcher import product_catalog, verify_candidate_match
from .publish_ledger import publish_ledger

TB_HOME_URL = "https://creator.guanghe.taobao.com/page/"
TB_VIDEO_PUBLISH_URL = "https://creator.guanghe.taobao.com/page/publish/video"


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

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "publishing": self.publishing,
                "login_open": self.login_open,
                "total": self.total,
                "completed": self.completed,
                "failed": self.failed,
                "accounts": self.list_accounts(),
                "logs": list(self.logs[-120:]),
            }

    def request_stop(self) -> None:
        with self._lock:
            if self.publishing:
                self.stop_requested = True
        self.log("⚠️ 已请求停止后续淘宝光合平台自动上传任务...")

    def open_account_login_window(self, account_name: str) -> Dict[str, Any]:
        clean_acc = sanitize_filename(account_name or "默认淘宝逛逛号1", max_len=28)
        with self._lock:
            if self.login_open or self.publishing:
                return {"ok": False, "error": "当前已有淘宝光合浏览器窗口正在运行，请先关闭该窗口后再操作。"}
            self.login_open = True

        profile_dir = TB_ACCOUNTS_DIR / clean_acc
        profile_dir.mkdir(parents=True, exist_ok=True)

        def _login_worker() -> None:
            try:
                from playwright.sync_api import sync_playwright

                self.log(
                    f"📱 正在打开淘宝光合账号【{clean_acc}】专属浏览器窗口，请用手机淘宝扫码登录"
                    "（登录成功进入光合首页后直接关闭该浏览器窗口即可永久保存登录态）..."
                )
                with sync_playwright() as p:
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel="msedge",
                        headless=False,
                        viewport={"width": 1340, "height": 880},
                        args=["--disable-blink-features=AutomationControlled"],
                    )
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(TB_HOME_URL, timeout=60_000)

                    while len(ctx.pages) > 0:
                        try:
                            ctx.pages[0].wait_for_timeout(1000)
                        except Exception:
                            break
                    try:
                        ctx.close()
                    except Exception:
                        pass
                self.log(f"✅ 淘宝光合账号【{clean_acc}】浏览器已关闭，登录状态已永久保存至本地独立目录！")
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
            })
        return records

    def start_publish_batch(
        self,
        records: Optional[List[Dict[str, Any]]] = None,
        account_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        cfg = load_config()
        acc = sanitize_filename(account_name or cfg.get("tb_default_account", "默认淘宝逛逛号1"), 28)

        if publish_ledger.has_unknown_lock("taobao", acc):
            return {"ok": False, "error": f"淘宝号【{acc}】存在上次提交后结果未知(UNKNOWN)的任务，请先在光合后台核对后再继续。"}

        source_recs = records if records is not None else self.collect_latest_batch_records()
        for r in source_recs:
            publish_ledger.enqueue_if_new(
                platform="taobao",
                uid=acc,
                output_path=r["output_path"],
                title=r.get("title") or "",
                full_caption=r.get("full_caption") or "",
                product_kw=str(r.get("product_kw") or ""),
                creative_id=r.get("creative_id"),
            )

        max_cnt = max(0, int(cfg.get("tb_max_publish_count", 20) or 0))
        items = publish_ledger.claim_batch("taobao", acc, limit=max_cnt)
        if not items:
            counts = publish_ledger.get_counts("taobao", acc)
            return {"ok": False, "error": f"淘宝号【{acc}】没有新的待发视频（账本统计: {counts}，已发过或待复核的视频会自动防重跳过）。"}

        with self._lock:
            if self.publishing or self.login_open:
                publish_ledger.release_unstarted(items)
                return {"ok": False, "error": "当前已有淘宝光合浏览器任务正在运行中。"}
            self.publishing = True
            self.stop_requested = False
            self.total = len(items)
            self.completed = 0
            self.failed = 0

        threading.Thread(target=self._publish_worker, args=(items, acc), daemon=True).start()
        return {"ok": True, "queued": len(items), "account": acc}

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

    def _publish_worker(self, items: List[Dict[str, Any]], account_name: str) -> None:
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
                        prod_kw = default_kw
                        exact_catalog_match = False
                        if not prod_kw:
                            sku_hit = product_catalog.match_sku_for_platform(f"{mp4_path.stem} {caption_txt}", "taobao")
                            if sku_hit:
                                prod_kw = sku_hit["matched_id"]
                                exact_catalog_match = True
                                self.log(f"📦 命中已认证商品货盘 SKU【{sku_hit['name']}】→ 精确淘宝ID: {prod_kw}")
                        if not prod_kw and auto_match:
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
                            )

                        # 5. Wait for video upload/transcode completion
                        self.log("⏳ 正在等待淘宝光合视频上传转码就绪...")
                        pub_btn = page.locator(
                            'button:has-text("立即发布"), button:has-text("发布作品"), button:has-text("发布")'
                        ).last
                        ready = False
                        for _ in range(90):
                            page.wait_for_timeout(2000)
                            uploading = page.locator('text=/上传中|转码中|取消上传/').count() > 0
                            if not uploading and pub_btn.count() > 0 and pub_btn.is_enabled():
                                ready = True
                                break

                        if not ready:
                            raise RuntimeError("等待淘宝视频上传就绪超时，请在窗口内检查上传状态。")

                        if prod_kw and not mounted_ok and auto_click_pub:
                            publish_ledger.mark_state(job_id, "REVIEW", f"未确认挂载淘宝宝贝[{prod_kw}]，已拦截自动发布")
                            with self._lock:
                                self.failed += 1
                            self.log(f"⚠️ [{idx}/{len(items)}] 未能确认挂载淘宝宝贝【{prod_kw}】，已拦截自动发布并转入 REVIEW 人工复核！")
                            continue

                        if auto_click_pub:
                            if not publish_ledger.mark_submitting(job_id, job_tok):
                                raise RuntimeError("账本租约已失效，停止重复提交")
                            pub_btn.click()
                            page.wait_for_timeout(4500)
                            if page.locator('text=/发布成功|提交成功|作品管理/').count() > 0 or "publish/video" not in page.url:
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
            self.log(f"🎉 淘宝光合批量发布队列结束：成功 {self.completed} 条，失败 {self.failed} 条。")
        except Exception as e:
            self.log(f"❌ 淘宝光合发布引擎异常: {str(e)[:180]}")
        finally:
            with self._lock:
                self.publishing = False

    def _try_mount_taobao_product(
        self,
        page: Any,
        prod_kw: str,
        video_path: Optional[Path] = None,
        video_text: str = "",
        verify_visual: bool = False,
    ) -> bool:
        """Clicks Taobao Guanghe '添加宝贝/关联商品', searches `prod_kw`, verifies visual+spec match, and mounts."""
        try:
            add_btn = page.locator(
                'button:has-text("添加宝贝"), button:has-text("添加商品"), button:has-text("关联商品"), '
                'button:has-text("选择宝贝"), text=/添加宝贝|添加商品|关联商品|同款挂品|挂载商品/'
            ).first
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

                row_add = page.locator(
                    '[class*="modal"] button:has-text("添加"), [class*="modal"] button:has-text("选择"), '
                    '[class*="dialog"] button:has-text("添加"), [class*="drawer"] button:has-text("添加"), '
                    '[class*="next-dialog"] button:has-text("添加"), [class*="next-dialog"] button:has-text("选择")'
                ).first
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

            if _search_and_pick(prod_kw):
                self.log(f"🛒 已在淘宝光合平台一键自动匹配并挂载宝贝：【{prod_kw}】")
                return True

            catalog_tab = page.locator('text=/淘宝联盟|选品库|全网商品|找同款|高佣商品|商品库/').first
            if catalog_tab.count() > 0:
                try:
                    catalog_tab.click()
                    page.wait_for_timeout(1400)
                    if _search_and_pick(prod_kw):
                        self.log(f"🛒 已从淘宝选品库一键搜索并挂载宝贝：【{prod_kw}】")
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
