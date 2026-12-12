"""Regression test for the Kuaishou / Taobao product-mount automation (no account needed).

Runs the real publisher code against a local mock page built with antd 4 Select (the same component family
cp.kuaishou.com uses for 选择服务类型 / 关联商品). Needs internet for the antd CDN.

    python tests/test_publish_mount_mock.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

from core.ks_publisher import KuaishouPublisherManager, publish_button_locator  # noqa: E402
from core.tb_publisher import TaobaoGuanghePublisherManager  # noqa: E402

MOCK = (ROOT / "tests" / "mock_ks_publish.html").as_uri()

KS_CASES = [
    # mode, keyword, video text, explicit, expected picked value (None = must refuse)
    ("ok", "亚克力小卡展示架", "才三块多挖到的宝贝 多格设计 桌面立马清爽", False, "88990011"),
    ("ok", "88990011", "", True, "88990011"),
    ("ok", "保温杯", "304不锈钢 保温杯 500ml 真的好用", False, "20001"),
    ("ok", "保温杯", "这款保温杯 800ml 大容量", False, None),  # spec conflict 500ml vs 800ml
    ("ok", "电饭煲", "智能电饭煲 一键煮饭", False, None),  # not on shelf
    ("single", "亚克力小卡展示架", "桌面收纳", False, "5551"),  # single shelf item fallback
    ("empty", "亚克力小卡展示架", "", False, None),  # empty shelf
    ("noperm", "亚克力小卡展示架", "", False, None),  # no 关联商品 permission
]


def main() -> int:
    failures = 0
    cfg = {}  # no LLM key: exercises the deterministic matching path
    with sync_playwright() as p:
        browser = p.chromium.launch()

        for mode, kw, vt, explicit, expect in KS_CASES:
            m = KuaishouPublisherManager()
            page = browser.new_page(viewport={"width": 1100, "height": 700})
            page.goto(f"{MOCK}?mode={mode}")
            page.wait_for_function("window.antd !== undefined", timeout=30000)
            page.wait_for_timeout(500)
            res = m._try_mount_kuaishou_product(page, kw, video_text=vt, explicit=explicit, cfg=cfg)
            picked = page.evaluate("window.__picked || null")
            ok = res == (expect is not None) and picked == expect
            failures += 0 if ok else 1
            print(("PASS" if ok else "FAIL"), "ks", mode, kw, "->", res, picked)
            if not ok:
                print("   ", *m.logs, sep="\n    ")
            page.close()

        # 【发布】button must be found even with antd's auto space ("发 布")
        page = browser.new_page()
        page.goto(f"{MOCK}?mode=ok")
        page.wait_for_function("window.antd !== undefined", timeout=30000)
        page.wait_for_timeout(500)
        n = publish_button_locator(page).count()
        ok = n >= 1
        failures += 0 if ok else 1
        print(("PASS" if ok else "FAIL"), "ks publish-button found ->", n)
        page.close()

        # leftover-draft dialog must be discarded, not resumed
        m = KuaishouPublisherManager()
        page = browser.new_page()
        page.goto(f"{MOCK}?mode=draft")
        page.wait_for_timeout(1500)
        m._dismiss_blockers(page)
        page.wait_for_timeout(500)
        draft = page.evaluate("window.__draft || null")
        ok = draft == "discarded"
        failures += 0 if ok else 1
        print(("PASS" if ok else "FAIL"), "ks draft-dialog ->", draft)
        page.close()

        # Taobao modal: must pick the matching card, not the first one
        t = TaobaoGuanghePublisherManager()
        page = browser.new_page()
        page.goto(f"{MOCK}?mode=tb")
        page.wait_for_timeout(300)
        # skip the "click 添加宝贝 entry" step: call the inner search+pick through a page that already shows the modal
        page.evaluate("document.body.insertAdjacentHTML('afterbegin', '<button id=entry>添加宝贝</button>')")
        res = t._try_mount_taobao_product(page, "亚克力小卡展示架", video_text="多格桌面收纳 小卡展示")
        picked = page.evaluate("window.__picked || null")
        ok = res and picked == "tb1"
        failures += 0 if ok else 1
        print(("PASS" if ok else "FAIL"), "tb modal ->", res, picked)
        if not ok:
            print("   ", *t.logs, sep="\n    ")
        page.close()
        browser.close()

    print("ALL PASS" if failures == 0 else f"{failures} FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
