"""抖音创作者中心（creator.douyin.com）多账号自动上传 + 购物车挂车。

抖音网页端挂车链路（参考 whichmen/commerce-multi-platform-publisher 的 douyin_uploader/add_product.py）：
  作品设置 →【添加标签】下拉 → 选【购物车】→ 输入框「粘贴商品链接」→ 点【添加链接】
  → 弹出【编辑商品】→ 填「商品短标题」→【完成编辑】

前提：
  - 账号已开通商品分享（商品橱窗）权限，否则下拉里没有【购物车】；
  - 网页端只能粘贴商品链接（精选联盟/橱窗里复制的商品链接或商品ID），不能按关键词全网搜。
    所以抖音挂车优先用：默认商品链接 > 商品货盘里的「抖音商品ID/链接」> 视频同目录的「抖音链接.txt」
    > 文件名开头的 18~20 位抖音商品ID；都没有时才尝试“从橱窗选择”入口按关键词匹配（若页面提供）。
"""

import re
from pathlib import Path
from typing import Any, Dict

from .config import DY_ACCOUNTS_DIR
from .creator_publisher import MODAL_SCOPES, CreatorPublisherBase
from .ks_publisher import _btn_rx
from .product_matcher import check_spec_conflict

DY_HOME_URL = "https://creator.douyin.com/creator-micro/home"
DY_UPLOAD_URL = "https://creator.douyin.com/creator-micro/content/upload"
DY_PRODUCT_URL_TMPL = "https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id={id}"

_LINK_FILE_NAMES = ("抖音链接.txt", "抖音商品链接.txt", "douyin_link.txt")


def douyin_product_link(value: str) -> str:
    """Normalizes a Douyin product ID / share link into something the「粘贴商品链接」box accepts ('' if not one)."""
    v = (value or "").strip()
    if not v:
        return ""
    m = re.search(r"https?://\S+", v)
    if m:
        return m.group(0).rstrip("，。,;；")
    if re.fullmatch(r"\d{15,20}", v):
        return DY_PRODUCT_URL_TMPL.format(id=v)
    return ""


def read_link_file(mp4_path: Path, names: tuple) -> str:
    """Looks for <视频名>.link.txt, then a folder-level link file (e.g. 抖音链接.txt) next to the video or one level up."""
    cands = [mp4_path.with_suffix(".link.txt")]
    for d in (mp4_path.parent, mp4_path.parent.parent):
        cands += [d / n for n in names]
    for f in cands:
        try:
            if f.is_file():
                txt = f.read_text(encoding="utf-8", errors="ignore").strip()
                if txt:
                    return txt.splitlines()[0].strip()
        except Exception:
            continue
    return ""


class DouyinPublisherManager(CreatorPublisherBase):
    platform = "douyin"
    cn = "抖音"
    cfg_prefix = "dy"
    account_prefix = "新抖音号"
    default_account = "默认抖音号1"
    accounts_dir = DY_ACCOUNTS_DIR
    home_url = DY_HOME_URL
    login_url_markers = ("passport", "/login", "sso.douyin.com")
    login_text_re = "扫码登录|验证码登录|密码登录"
    publish_page_markers = ("content/upload", "content/post", "content/publish")
    success_url_markers = ("content/manage",)
    success_toast_re = "发布成功|作品已发布|提交成功|审核中"
    uploading_re = "正在上传|上传中|取消上传|已上传\\s*\\d+%"
    catalog_id_key = "dy_item_id"

    # --- page --------------------------------------------------------------------
    def _open_publish_page(self, ctx: Any, page: Any) -> Any:
        page.goto(DY_UPLOAD_URL, timeout=60_000)
        page.wait_for_timeout(2500)
        if self._is_login_page(page):
            self.log("⚠️ 检测到抖音尚未登录，请在弹出的浏览器窗口中用抖音 App 扫码登录（登录后自动继续）...")
            page.wait_for_url("**/creator-micro/**", timeout=180_000)
            page.goto(DY_UPLOAD_URL, timeout=60_000)
            page.wait_for_timeout(2500)
        self._upload_started_at = None
        return page

    def _upload_done_extra(self, page: Any) -> bool:
        # 抖音上传完成后视频卡片会出现【重新上传】；若 90 秒都没出现（改版），就只看进度文字
        import time as _t

        if getattr(self, "_upload_started_at", None) is None:
            self._upload_started_at = _t.time()
        try:
            loc = page.locator("text=/重新上传|更换视频/").first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            pass
        return _t.time() - self._upload_started_at > 90

    def _fill_form(self, page: Any, rec: Dict[str, Any], mp4_path: Path, caption: str) -> None:
        # 注入文件后会跳到 content/post/video 或 content/publish 表单页
        title_inp = page.locator('input[placeholder*="作品标题"], input[placeholder*="填写标题"], input[placeholder*="好的标题"]').first
        editor = page.locator('.zone-container[contenteditable="true"], div[contenteditable="true"]').first
        for _ in range(40):
            if title_inp.count() > 0 or editor.count() > 0:
                break
            page.wait_for_timeout(500)

        clean_title = re.sub(r"#\S+", "", rec.get("title") or mp4_path.stem).strip()
        if "_" in clean_title:
            clean_title = clean_title.split("_")[-1].strip() or clean_title
        clean_title = clean_title[:30]

        if title_inp.count() > 0:
            try:
                title_inp.click()
                title_inp.fill(clean_title)
                page.wait_for_timeout(300)
            except Exception:
                pass
        if editor.count() > 0:
            try:
                editor.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                body = caption if title_inp.count() > 0 else f"{clean_title} {caption}"
                self._type_rich(page, body)
            except Exception:
                pass

    # --- product -----------------------------------------------------------------
    def _resolve_product(self, mp4_path, rec, caption, match_text, folder_hint, cfg) -> tuple:
        default_kw = str(self.cfg(cfg, "default_product_kw", "") or "").strip()
        if default_kw:
            return default_kw, True
        from .product_matcher import product_catalog

        sku_hit = product_catalog.match_sku_for_platform(match_text, self.platform)
        if sku_hit:
            self.log(f"📦 命中已认证商品货盘 SKU【{sku_hit['name']}】→ 抖音商品: {sku_hit['matched_id']}")
            return str(sku_hit["matched_id"]), True
        link = read_link_file(mp4_path, _LINK_FILE_NAMES)
        if douyin_product_link(link):
            self.log(f"🔗 读取到视频目录里的抖音商品链接：{link[:60]}")
            return link, True
        head = mp4_path.stem.split("_")[0]
        if re.fullmatch(r"\d{18,20}", head):
            return head, True
        return super()._resolve_product(mp4_path, rec, caption, match_text, folder_hint, cfg)

    def _choose_cart_tag(self, page: Any) -> str:
        """Opens the「添加标签」select and picks「购物车」. Returns 'OK' / 'NO_CART' / 'NO_SELECT'."""
        link_inp = page.locator('input[placeholder*="粘贴商品链接"], input[placeholder*="商品链接"]').first
        if link_inp.count() > 0 and link_inp.is_visible():
            return "OK"
        opt_sel = '[data-code="-10"], .semi-select-option, [role="option"], li'
        selects = page.locator(".semi-select").filter(has_text=re.compile("位置|标签|购物车|添加"))
        if selects.count() == 0:
            selects = page.locator(".semi-select")
        tried = 0
        for i in range(min(selects.count(), 8)):
            sel = selects.nth(i)
            try:
                if not sel.is_visible():
                    continue
                sel.scroll_into_view_if_needed(timeout=2000)
                sel.click(timeout=2000)
                tried += 1
                page.wait_for_timeout(600)
                opt = page.locator(opt_sel).filter(has_text=re.compile(r"^\s*购物车\s*$")).first
                if opt.count() == 0:
                    opt = page.locator(opt_sel).filter(has_text="购物车").first
                if opt.count() > 0 and opt.is_visible():
                    opt.click()
                    page.wait_for_timeout(800)
                    return "OK"
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)
            except Exception:
                continue
        return "NO_CART" if tried else "NO_SELECT"

    def _mount_product(self, page, prod_kw, video_path, video_text, verify_visual, explicit, cfg) -> bool:
        try:
            state = self._choose_cart_tag(page)
            if state == "NO_SELECT":
                self.log("ℹ️ 抖音发布页没找到【添加标签】下拉（页面可能改版），已截图。")
                self._debug_snapshot(page, "抖音无标签下拉")
                return False
            if state == "NO_CART":
                self.log("ℹ️ 抖音【添加标签】里没有【购物车】：该账号可能还没开通商品分享/橱窗权限（抖音一般要求实名+一定粉丝量）。")
                return False

            # 只信任来自货盘/默认设置/链接文件的 ID；AI 提取出的纯数字可能是别的平台的商品ID
            link = douyin_product_link(prod_kw) if (explicit or prod_kw.startswith("http")) else ""
            if link:
                return self._paste_link_and_confirm(page, link, video_text, explicit)

            # 没有链接：试试页面上的“从橱窗选择”入口（若抖音提供），按关键词在橱窗里挑同款
            entry = page.locator("text=/从橱窗|橱窗商品|选择商品|我的橱窗|从商品橱窗/").first
            if entry.count() > 0 and entry.is_visible():
                entry.click()
                page.wait_for_timeout(1500)
                core = re.sub(r"[^一-鿿A-Za-z0-9]", "", prod_kw)[-4:]
                if self.mount_via_search_modal(page, [prod_kw, core if core != prod_kw else ""], prod_kw, video_path, video_text, verify_visual, explicit, cfg):
                    self.log(f"🛒 已从抖音橱窗匹配并挂上商品：【{prod_kw}】")
                    return True
                self._close_dialogs(page)
            self.log(
                f"ℹ️ 抖音网页端只能粘贴商品链接挂车，本条只有关键词【{prod_kw}】。请在【商品货盘】里给该商品填“抖音商品ID/链接”，"
                "或在视频所在文件夹放一个「抖音链接.txt」（第一行写精选联盟/橱窗复制的商品链接）。"
            )
            return False
        except Exception as e:
            self.log(f"ℹ️ 抖音自动挂车异常 ({str(e)[:100]})")
            return False

    def _paste_link_and_confirm(self, page: Any, link: str, video_text: str, explicit: bool) -> bool:
        inp = page.locator('input[placeholder*="粘贴商品链接"], input[placeholder*="商品链接"]').first
        inp.wait_for(state="visible", timeout=6000)
        inp.click()
        inp.fill(link)
        page.wait_for_timeout(300)
        # get_by_text 命中“自身文字就是添加链接”的最内层元素，避免点到包着输入框的外层容器
        add = page.get_by_text(_btn_rx("添加链接")).last
        add.click()

        # 取“同时包含【编辑商品】文字和按钮”的最内层弹窗容器（标题 div 的 class 里也可能带 modal）
        dialog = page.locator(MODAL_SCOPES).filter(has_text="编辑商品").filter(has=page.locator("button")).last
        err_re = re.compile("链接无效|无效链接|不支持|添加失败|未开通|无权限|暂无权限|不符合|已下架|失效")
        for _ in range(16):
            page.wait_for_timeout(500)
            if dialog.count() > 0 and dialog.is_visible():
                break
            err = page.locator("body").get_by_text(err_re).first
            if err.count() > 0 and err.is_visible():
                self.log(f"❌ 抖音添加商品链接被拒：{(err.inner_text() or '')[:60]}")
                return False
        else:
            self.log("ℹ️ 粘贴商品链接后没有弹出【编辑商品】窗口，已截图。")
            self._debug_snapshot(page, "抖音无编辑商品弹窗")
            return False

        origin = ""
        ot = dialog.locator('[class*="origin-title"], [class*="originTitle"], [class*="item-title"]').first
        if ot.count() > 0:
            origin = (ot.inner_text() or "").strip()
        if not origin:
            origin = re.sub(r"\s+", " ", dialog.inner_text() or "").replace("编辑商品", "").strip()[:60]

        if not explicit:
            why = check_spec_conflict(video_text, origin)
            if why:
                self.log(f"🛡️ 防串货：商品【{origin[:30]}】与视频规格冲突（{why}），已取消。")
                self._close_dialogs(page)
                return False

        short = dialog.locator('input[placeholder*="短标题"]').first
        if short.count() > 0:
            try:
                limit = int(short.get_attribute("maxlength") or 10)
            except Exception:
                limit = 10
            cur = (short.input_value() or "").strip()
            if not cur:
                s = re.sub(r"[^一-鿿A-Za-z0-9]", "", origin)[: max(4, limit)]
                short.fill(s or "好物推荐")
        done = dialog.locator("button").filter(has_text=_btn_rx("完成编辑")).or_(
            dialog.locator("button").filter(has_text=_btn_rx("完成"))
        ).or_(dialog.locator("button").filter(has_text=_btn_rx("确定"))).first
        done.click()
        for _ in range(10):
            page.wait_for_timeout(500)
            if dialog.count() == 0 or not dialog.is_visible():
                self.log(f"🛒 已在抖音挂上购物车商品：【{origin[:30] or link[:40]}】")
                return True
        self.log("ℹ️ 点了【完成编辑】但编辑商品窗口没有关闭（短标题可能不合规），已截图。")
        self._debug_snapshot(page, "抖音编辑商品未关闭")
        return False


dy_publisher = DouyinPublisherManager()
