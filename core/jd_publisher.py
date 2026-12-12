"""京东达人/内容创作平台多账号自动上传 + 挂商品（SKU）。

京东网页端发布页没有公开可参考的自动化实现，这里按京东内容后台常见结构做“宽松定位”：
  发布页（可在 config.json 里用 jd_publish_url 直接指定）→ 上传视频 → 填标题/描述
  →【添加商品/关联商品/挂载商品】→ 弹窗里按 SKU ID 或关键词搜索 → 读取结果卡片 → 智能匹配同款 →【添加/选择】→【确定】

挂品优先级：默认商品 > 商品货盘里的「京东 SKU」> 视频目录的「京东链接.txt」> 文件名开头的 SKU > AI 提取关键词。
京东商品链接 item.jd.com/<SKU>.html 会自动解析成 SKU 再搜索。
第一次请用半自动模式跑 1 条；如果京东改版导致找不到入口，失败截图在 workspace/debug/jd/。
"""

import re
from pathlib import Path
from typing import Any, Dict

from .config import JD_ACCOUNTS_DIR, load_config
from .creator_publisher import CreatorPublisherBase
from .dy_publisher import read_link_file

JD_HOME_URL_DEFAULT = "https://dr.jd.com/"
_LINK_FILE_NAMES = ("京东链接.txt", "京东商品链接.txt", "jd_link.txt")


def jd_sku_from(value: str) -> str:
    """Extracts a JD SKU id from '100012043978' / 'https://item.jd.com/100012043978.html' / '...sku=100012043978'."""
    v = (value or "").strip()
    if re.fullmatch(r"\d{6,15}", v):
        return v
    m = re.search(r"item\.(?:m\.)?jd\.com/(?:product/)?(\d{6,15})", v) or re.search(r"[?&](?:sku|skuId|wareId)=(\d{6,15})", v)
    return m.group(1) if m else ""


class JdPublisherManager(CreatorPublisherBase):
    platform = "jd"
    cn = "京东"
    cfg_prefix = "jd"
    account_prefix = "新京东号"
    default_account = "默认京东号1"
    accounts_dir = JD_ACCOUNTS_DIR
    home_url = JD_HOME_URL_DEFAULT
    login_url_markers = ("passport.jd.com", "plogin", "/login")
    login_text_re = "扫码登录|账户登录|密码登录|短信登录"
    publish_page_markers = ()  # URL 不固定：用“是否还有发布按钮/成功提示”判断
    success_url_markers = ("manage", "list", "content/mine", "works")
    success_toast_re = "发布成功|提交成功|已提交审核|提交审核成功|审核中"
    uploading_re = "正在上传|上传中|转码中|取消上传|上传进度"
    catalog_id_key = "jd_item_id"

    def _on_publish_page(self, page: Any) -> bool:
        url = page.url or ""
        if any(m in url for m in self.success_url_markers):
            return False
        try:
            return page.locator('input[type="file"]').count() > 0 or self._publish_button(page).count() > 0
        except Exception:
            return False

    def _open_publish_page(self, ctx: Any, page: Any) -> Any:
        cfg = load_config()
        publish_url = str(cfg.get("jd_publish_url") or "").strip()
        home = str(cfg.get("jd_home_url") or "").strip() or JD_HOME_URL_DEFAULT
        page.goto(publish_url or home, timeout=60_000)
        page.wait_for_timeout(2500)
        if self._is_login_page(page):
            self.log("⚠️ 检测到京东尚未登录，请在弹出的浏览器窗口中用京东 App 扫码登录（登录后自动继续）...")
            for _ in range(180):
                page.wait_for_timeout(1000)
                if not self._is_login_page(page):
                    break
            page.goto(publish_url or home, timeout=60_000)
            page.wait_for_timeout(2500)

        if page.locator('input[type="file"]').count() == 0:
            # 从后台首页点“发布/发视频/短视频”进入（可能新开标签页）
            for pat in ("发布内容|发布作品|去发布|立即创作|内容创作|发布", "发视频|短视频|视频"):
                entry = page.locator(f"text=/^\\s*({pat})\\s*$/").first
                if entry.count() == 0 or not entry.is_visible():
                    continue
                n_before = len(ctx.pages)
                try:
                    entry.hover()
                    page.wait_for_timeout(400)
                    entry.click()
                    page.wait_for_timeout(2200)
                    if len(ctx.pages) > n_before:
                        page = ctx.pages[-1]
                        page.wait_for_load_state("domcontentloaded", timeout=20_000)
                        page.wait_for_timeout(1500)
                except Exception:
                    pass
                if page.locator('input[type="file"]').count() > 0:
                    break
        if page.locator('input[type="file"]').count() == 0:
            self._debug_snapshot(page, "京东未找到上传入口")
            self.log("ℹ️ 没找到京东视频上传入口：请在京东后台打开“发布视频”页，把地址栏网址填到 config.json 的 jd_publish_url。")
        return page

    def _fill_form(self, page: Any, rec: Dict[str, Any], mp4_path: Path, caption: str) -> None:
        clean_title = re.sub(r"#\S+", "", rec.get("title") or mp4_path.stem).strip()
        if "_" in clean_title:
            clean_title = clean_title.split("_")[-1].strip() or clean_title
        title_inp = page.locator('input[placeholder*="标题"]').first
        if title_inp.count() > 0:
            try:
                limit = int(title_inp.get_attribute("maxlength") or 30)
            except Exception:
                limit = 30
            try:
                title_inp.click()
                title_inp.fill(clean_title[:limit])
            except Exception:
                pass
        desc = page.locator(
            'textarea[placeholder*="描述"], textarea[placeholder*="内容"], textarea[placeholder*="正文"], '
            'textarea[placeholder*="介绍"], textarea[placeholder*="推荐理由"], div[contenteditable="true"]'
        ).first
        if desc.count() > 0:
            try:
                desc.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                self._type_rich(page, caption)
            except Exception:
                pass

    def _resolve_product(self, mp4_path, rec, caption, match_text, folder_hint, cfg) -> tuple:
        default_kw = str(self.cfg(cfg, "default_product_kw", "") or "").strip()
        if default_kw:
            return default_kw, True
        from .product_matcher import product_catalog

        sku_hit = product_catalog.match_sku_for_platform(match_text, self.platform)
        if sku_hit:
            self.log(f"📦 命中已认证商品货盘 SKU【{sku_hit['name']}】→ 京东 SKU: {sku_hit['matched_id']}")
            return str(sku_hit["matched_id"]), True
        link = read_link_file(mp4_path, _LINK_FILE_NAMES)
        if jd_sku_from(link):
            self.log(f"🔗 读取到视频目录里的京东商品：{link[:60]}")
            return link, True
        return super()._resolve_product(mp4_path, rec, caption, match_text, folder_hint, cfg)

    def _mount_product(self, page, prod_kw, video_path, video_text, verify_visual, explicit, cfg) -> bool:
        try:
            entry = page.locator("button, span, a, div[role='button']").filter(
                has_text=re.compile(r"^\s*\+?\s*(添加商品|关联商品|挂载商品|插入商品|选择商品|添加SKU|添加宝贝|商品卡)\s*$")
            ).first
            if entry.count() == 0:
                entry = page.locator("text=/添加商品|关联商品|挂载商品|插入商品|选择商品/").first
            if entry.count() == 0:
                self.log("ℹ️ 京东发布页没找到【添加商品/关联商品】入口（账号可能未开通带货权限，或页面改版），已截图。")
                self._debug_snapshot(page, "京东无挂品入口")
                return False
            entry.scroll_into_view_if_needed(timeout=3000)
            entry.click()
            page.wait_for_timeout(1800)

            sku = jd_sku_from(prod_kw) if (explicit or "jd.com" in prod_kw) else ""
            exact = explicit
            if sku:
                keys = [sku]
            else:
                core = re.sub(r"[^一-鿿A-Za-z0-9]", "", prod_kw)[-4:]
                keys = [prod_kw] + ([core] if core and core != prod_kw else [])
            if self.mount_via_search_modal(page, keys, sku or prod_kw, video_path, video_text, verify_visual and not exact, exact, cfg):
                self.log(f"🛒 已在京东挂上商品：【{sku or prod_kw}】")
                return True
            self._close_dialogs(page)
            return False
        except Exception as e:
            self.log(f"ℹ️ 京东自动挂商品异常 ({str(e)[:100]})")
            return False


jd_publisher = JdPublisherManager()
