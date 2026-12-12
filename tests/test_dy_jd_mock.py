"""Regression test for the Douyin / JD publishers (no account, no internet needed).

Runs the real publisher code against tests/mock_dy_jd_publish.html:
  - 抖音：添加标签 → 购物车 → 粘贴商品链接 → 编辑商品短标题 → 完成编辑
  - 京东：添加商品 → 搜 SKU/关键词 → 读结果卡片智能选同款 → 确定
  - 整条发布流程（上传 → 填标题 → 等上传完成 → 挂车 → 点发布 → 账本状态）

    python tests/test_dy_jd_mock.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

import core.creator_publisher as cp  # noqa: E402
from core.dy_publisher import DouyinPublisherManager, douyin_product_link  # noqa: E402
from core.jd_publisher import JdPublisherManager, jd_sku_from  # noqa: E402
from core.publish_ledger import PublishLedger  # noqa: E402

MOCK = (ROOT / "tests" / "mock_dy_jd_publish.html").as_uri()
DY_ID = "3612345678901234567"

DY_CASES = [
    # mode, prod_kw, video_text, explicit, expect_ok
    ("ok", DY_ID, "", True, True),
    ("ok", "https://v.douyin.com/iAbCdEf/", "亚克力展示架", False, True),
    ("ok", "亚克力展示架", "亚克力展示架", False, False),      # keyword only: Douyin web needs a link
    ("nocart", DY_ID, "", True, False),                      # no 购物车 permission
    ("badlink", DY_ID, "", True, False),                     # link rejected
    ("spec", "https://v.douyin.com/x/", "保温杯 800ml", False, False),  # spec conflict 500ml vs 800ml
]

JD_CASES = [
    # prod_kw, video_text, explicit, expected sku (None = must refuse), mode
    ("100012043978", "", True, "100012043978", "ok"),
    ("https://item.jd.com/100012043978.html", "", True, "100012043978", "ok"),
    ("亚克力小卡展示架", "才三块多 桌面收纳", False, "100012043978", "ok"),
    ("保温杯", "这款保温杯 800ml 大容量", False, "100000000002", "ok"),
    ("电饭煲", "智能电饭煲", False, None, "ok"),
    ("100012043978", "", True, None, "noentry"),
]


def check(name: str, ok: bool, logs=None) -> int:
    print(("PASS" if ok else "FAIL"), name)
    if not ok and logs:
        print("    " + "\n    ".join(logs[-8:]))
    return 0 if ok else 1


def unit_checks() -> int:
    f = 0
    f += check("douyin_product_link(id)", douyin_product_link(DY_ID).endswith(f"id={DY_ID}"))
    f += check("douyin_product_link(keyword) is empty", douyin_product_link("保温杯") == "")
    f += check("jd_sku_from(link)", jd_sku_from("https://item.jd.com/100012043978.html") == "100012043978")
    f += check("jd_sku_from(m.link)", jd_sku_from("https://item.m.jd.com/product/100012043978.html?x=1") == "100012043978")
    return f


def mount_checks() -> int:
    failures = 0
    cfg = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for mode, kw, vt, explicit, expect in DY_CASES:
            m = DouyinPublisherManager()
            page = browser.new_page()
            page.goto(f"{MOCK}?plat=dy&mode={mode}&uploaded=1")
            res = m._mount_product(page, kw, None, vt, False, explicit, cfg)
            link = page.evaluate("window.__dy_link || null")
            short = page.evaluate("window.__dy_short || ''")
            ok = res == expect and (bool(link) == expect) and (not expect or 1 <= len(short) <= 10)
            failures += check(f"dy {mode} {kw[:30]} -> {res} {link} short={short!r}", ok, m.logs)
            page.close()

        for kw, vt, explicit, expect, mode in JD_CASES:
            m = JdPublisherManager()
            page = browser.new_page()
            page.goto(f"{MOCK}?plat=jd&mode={mode}&uploaded=1")
            res = m._mount_product(page, kw, None, vt, False, explicit, cfg)
            picked = page.evaluate("window.__jd_picked || null")
            ok = res == (expect is not None) and picked == expect
            failures += check(f"jd {mode} {kw[:30]} -> {res} {picked}", ok, m.logs)
            page.close()
        browser.close()
    return failures


def e2e(pub_cls, plat: str, cfg: dict, expect_state: str, tmp: Path) -> int:
    """Runs the whole per-account loop against the mock page with a temp ledger + temp browser profile."""
    ledger = PublishLedger(tmp / f"ledger_{plat}_{expect_state}.db")
    cp.publish_ledger = ledger
    cp.load_config = lambda: dict(cfg)
    mp4 = tmp / "亚克力小卡展示架_桌面收纳神器.mp4"
    mp4.write_bytes(b"\x00" * 2048)
    pub = pub_cls()
    pub.accounts_dir = tmp / f"acc_{plat}"
    pub.publish_page_markers = ("mock_dy_jd_publish",)
    pub.success_url_markers = ("page=manage",)
    pub._launch = lambda p, profile_dir: p.chromium.launch_persistent_context(str(profile_dir), headless=True)

    def _open(ctx, page):
        page.goto(f"{MOCK}?plat={plat}&mode=ok")
        pub._upload_started_at = None
        return page

    pub._open_publish_page = _open
    ledger.enqueue_if_new(platform=pub.platform, uid="测试号", output_path=str(mp4), title="桌面收纳神器",
                          full_caption="才三块多挖到的宝贝 #桌面收纳", product_kw="")
    items = ledger.claim_batch(pub.platform, "测试号", limit=5)
    pub._run_single_account_batch(items, "测试号")
    jobs = ledger.list_jobs(pub.platform, "测试号")
    state = jobs[0]["state"] if jobs else None
    return check(f"e2e {plat} auto={cfg.get(plat + '_auto_click_publish')} -> {state}", state == expect_state, pub.logs)


def main() -> int:
    failures = unit_checks() + mount_checks()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        base = {"enable_visual_mount_check": False}
        failures += e2e(DouyinPublisherManager, "dy", {**base, "dy_default_product_kw": DY_ID, "dy_auto_click_publish": True,
                                                       "dy_publish_interval_sec": 5}, "ACCEPTED", tmp)
        failures += e2e(JdPublisherManager, "jd", {**base, "jd_default_product_kw": "100012043978", "jd_auto_click_publish": True,
                                                   "jd_publish_interval_sec": 5}, "ACCEPTED", tmp)
        failures += e2e(JdPublisherManager, "jd", {**base, "jd_default_product_kw": "100012043978", "jd_auto_click_publish": False,
                                                   "jd_semi_auto_wait_sec": 3}, "WAIT_HUMAN", tmp)
    print("ALL PASS" if failures == 0 else f"{failures} FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
