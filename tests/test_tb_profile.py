"""淘宝账号层级识别 + 赛道隔离 回归测试（不需要账号、不联网）。

    python tests/test_tb_profile.py
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

import core.tb_publisher as tbm  # noqa: E402
from core.account_profile import (  # noqa: E402
    DEFAULT_NICHES, load_meta, niche_allows, normalize_niche, parse_guanghe_api, parse_guanghe_profile,
    save_meta, sell_status, video_niche, write_niche_index,
)
from core.publish_ledger import PublishLedger  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" -> {detail}" if detail else ""))
    if not cond:
        FAILS.append(name)


# 与用户截图一致的光合首页右侧卡片（G 层级未解锁）
PROFILE_HTML = """<html><body>
<div class="main">
  <div class="goods">双12 狐狸毛双面羊绒短款披肩 ¥226.72 <div>开通权限可解锁佣金率</div><button>去创作</button></div>
  <div class="helper">G层级升级至G2及以上，开通CPS权限，发布内容挂载有佣金的商品即可开始赚钱</div>
</div>
<div class="side"><div class="card">
  <div class="row"><span class="nick">小v是家长</span><span>质量分 3</span></div>
  <div><span>普通达人</span></div>
  <div><span>账号正常</span> <a>查看记录</a></div>
  <div><span>逛逛号: 1000000002</span></div>
  <div><span>粉丝</span> <b>0</b> <span>关注</span> <b>20</b> <span>获赞</span> <b>10</b></div>
  <div><span>专注领域: 宠物</span>&gt;</div>
  <div class="tip">您尚未解锁分层，解锁G层级更多权益~ <a>查看详情</a></div>
</div></div>
</body></html>"""

PROFILE_G2_HTML = PROFILE_HTML.replace(
    '<span>普通达人</span>', '<span>进阶创作者</span><span class="lv">G2</span>'
).replace("您尚未解锁分层，解锁G层级更多权益~", "当前层级权益").replace(
    "<div>开通权限可解锁佣金率</div>", "<div>佣金率 20%</div>"
).replace("专注领域: 宠物", "专注领域: 家居").replace("<b>0</b>", "<b>1.2万</b>", 1)


def main() -> int:
    # 1) 文本解析
    info = parse_guanghe_profile(
        "小v是家长 质量分 3 普通达人 账号正常 逛逛号: 1000000002 粉丝 0 关注 20 获赞 10 专注领域: 宠物 > 您尚未解锁分层，解锁G层级更多权益~",
        "G层级升级至G2及以上，开通CPS权限 开通权限可解锁佣金率",
    )
    check("parse locked level=0", info.get("level") == 0, str(info))
    check("parse gg_id/focus/fans", info.get("gg_id") == "1000000002" and info.get("focus") == "宠物" and info.get("fans") == 0)
    check("locked -> cannot sell", not sell_status(info)["can_sell"], sell_status(info)["reason"])
    g2 = parse_guanghe_profile("G2 逛逛号: 1234567 粉丝 1.2万 专注领域: 家居 账号正常", "G层级升级至G2及以上")
    check("parse G2 ignoring '升级至G2及以上'", g2.get("level") == 2 and g2.get("fans") == 12000, str(g2))
    check("G2 -> can sell", sell_status(g2)["can_sell"])
    g1 = parse_guanghe_profile("G1 逛逛号: 1234567 粉丝 120", "")
    check("G1 -> cannot sell", g1.get("level") == 1 and not sell_status(g1)["can_sell"])
    check("override on", sell_status({"level": 0, "sell_override": "on"})["can_sell"])
    check("override off", not sell_status({"level": 3, "sell_override": "off"})["can_sell"])
    check("normalize focus", normalize_niche("宠物 >", DEFAULT_NICHES) == "宠物" and normalize_niche("家居", DEFAULT_NICHES) == "家居家电")

    # 2) 真实 DOM 上读卡片（与截图同结构）
    tb = tbm.TaobaoGuanghePublisherManager()
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_page()
        pg.set_content(PROFILE_HTML)
        r = tb._read_profile(pg)
        check("DOM locked card", r.get("level") == 0 and r.get("gg_id") == "1000000002" and r.get("cps_locked") is True, str(r))
        pg.set_content(PROFILE_G2_HTML)
        r2 = tb._read_profile(pg)
        check("DOM G2 card", r2.get("level") == 2 and r2.get("focus") == "家居" and r2.get("cps_locked") is False, str(r2))
        br.close()

    # 2b) 光合真实接口数据（来自用户 HAR，已脱敏）：G0、宠物、商品推广未开通
    import copy
    import json as _json
    fx = _json.loads((ROOT / "tests" / "fixtures" / "guanghe_api_g0.json").read_text(encoding="utf-8"))
    api = parse_guanghe_api(fx)
    check("api G0/宠物/fans", api.get("level") == 0 and api.get("focus") == "宠物" and api.get("fans") == 0 and api.get("quality") == "3", str(api))
    check("api cps not open", api.get("cps_open") is False and any("G2" in u for u in api.get("cps_unmet", [])))
    check("api G0 cannot sell", not sell_status(api)["can_sell"], sell_status(api)["reason"])
    fx2 = copy.deepcopy(fx)
    fx2["level"]["data"]["model"]["level"] = "G2"
    fx2["cps_invite"]["data"]["meetMandatoryCondition"] = True
    for c in fx2["cps_invite"]["data"]["conditions"]:
        c["meet"] = True
    st2 = sell_status(parse_guanghe_api(fx2))
    check("api G2 but not signed -> hint to open", not st2["can_sell"] and "基础权益" in st2["reason"], st2["reason"])
    fx2["cps_invite"]["data"]["hasAlreadySign"] = True
    st3 = sell_status(parse_guanghe_api(fx2))
    check("api G2 signed -> can sell", st3["can_sell"], st3["reason"])

    # 2c) 浏览时监听接口：模拟光合首页 + 基础权益页（路由拦截，返回真实结构的 JSONP）
    def _jsonp(obj, cb="mtopjsonp34"):
        return f"{cb}({_json.dumps(obj, ensure_ascii=False)})"

    home_html = PROFILE_HTML.replace("</body>", """<script>
      fetch('https://h5api.m.taobao.com/h5/mtop.taobao.guangguang.producer.growth.level.get/1.0/?jsv=2&callback=mtopjsonp34');
      fetch('https://h5api.m.taobao.com/h5/mtop.taobao.guangguang.creator.gateway.merge/1.0/?callback=mtopjsonp38');
      fetch('https://h5api.m.taobao.com/h5/mtop.taobao.guangguangsellermanager.ce.cps.right.get/1.0/', {method: 'POST'});
    </script></body>""")
    auth_html = """<html><body>商品推广 尚未满足条件<script>
      fetch('https://creator.guanghe.taobao.com/creator/commerce/v2/checkCpsInvite', {method: 'POST'});
    </script></body></html>"""

    def _router(route):
        u = route.request.url
        cors = {"Access-Control-Allow-Origin": "*"}
        if "growth.level.get" in u:
            return route.fulfill(status=200, headers=cors, content_type="application/json", body=_jsonp(fx["level"]))
        if "gateway.merge" in u:
            return route.fulfill(status=200, headers=cors, content_type="application/json", body=_jsonp(fx["merge"], "mtopjsonp38"))
        if "ce.cps.right.get" in u:
            return route.fulfill(status=200, headers=cors, content_type="application/json", body=_json.dumps(fx["cps_right"]))
        if "checkCpsInvite" in u:
            return route.fulfill(status=200, headers=cors, content_type="application/json", body=_json.dumps(fx["cps_invite"], ensure_ascii=False))
        if "/page/account/authorityOpen" in u:
            return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=auth_html)
        if "creator.guanghe.taobao.com/page/" in u:
            return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=home_html)
        return route.fulfill(status=404, body="")

    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        ctx = br.new_context()
        ctx.route("**/*", _router)
        pg = ctx.new_page()
        cap = tb._capture_profile(pg)
        check("capture via API", cap.get("source") == "api" and cap.get("level") == 0 and cap.get("cps_open") is False
              and cap.get("focus") == "宠物" and cap.get("gg_id") == "1000000001", str(cap))
        br.close()

    # 2d) 扫码登录流程：进首页 → 读接口 → 自动开「基础权益」读商品推广 → 关浏览器 → 改名并保存
    import time as _time
    import playwright.sync_api as _psa
    _real_sp = _psa.sync_playwright
    fx_login = copy.deepcopy(fx)
    fx_login["merge"]["data"]["model"]["mtop.taobao.guangguang.creator.content.center.homepage"]["model"]["model"]["personHeader"]["userNick"] = "测试宠物号"
    fx_ref = {"cur": fx_login}

    def _router_login(route):
        nonlocal_fx = fx_ref["cur"]
        u = route.request.url
        cors = {"Access-Control-Allow-Origin": "*"}
        if "gateway.merge" in u:
            return route.fulfill(status=200, headers=cors, content_type="application/json", body=_jsonp(nonlocal_fx["merge"], "mtopjsonp38"))
        return _router(route)

    class _CtxProxy:
        def __init__(self, ctx, deadline):
            self._c, self._d = ctx, deadline

        @property
        def pages(self):
            return [] if _time.time() > self._d else self._c.pages

        def __getattr__(self, n):
            return getattr(self._c, n)

    class _FakePW:
        def __enter__(self):
            self._cm = _real_sp()
            real_p = self._cm.__enter__()

            class _Ch:
                def launch_persistent_context(_self, user_data_dir, **kw):
                    ctx = real_p.chromium.launch_persistent_context(user_data_dir, headless=True)
                    ctx.route("**/*", _router_login)
                    return _CtxProxy(ctx, _time.time() + 14)

            self.chromium = _Ch()
            return self

        def __exit__(self, *a):
            return self._cm.__exit__(*a)

    with tempfile.TemporaryDirectory() as td_login:
        tbm.TB_ACCOUNTS_DIR = Path(td_login)
        _psa.sync_playwright = lambda: _FakePW()
        try:
            tbl = tbm.TaobaoGuanghePublisherManager()
            r = tbl.open_account_login_window("")
            t0 = _time.time()
            while tbl.login_open and _time.time() - t0 < 60:
                _time.sleep(0.5)
        finally:
            _psa.sync_playwright = _real_sp
        names = [d.name for d in Path(td_login).iterdir() if d.is_dir() and d.name != "默认淘宝逛逛号1"]
        logs = "\n".join(tbl.logs)
        check("login renamed by API nick", names == ["测试宠物号"], f"{names}")
        m = load_meta(Path(td_login) / "测试宠物号") if names == ["测试宠物号"] else {}
        check("login saved level+cps+niche", m.get("level") == 0 and m.get("cps_open") is False and m.get("niche") == "宠物" and m.get("source") == "api", str({k: m.get(k) for k in ("level", "cps_open", "niche", "source", "fans")}))
        check("login log shows summary", "已读到账号信息" in logs and "只发作品" in logs, logs[-400:])

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        # 3) 视频赛道：制作索引优先，其次文件夹名
        pet = tdp / "带货" / "宠物" / "制作成功"
        home = tdp / "带货" / "家居好物"
        misc = tdp / "带货" / "杂货"
        for d in (pet, home, misc):
            d.mkdir(parents=True)
        for i in range(3):
            (pet / f"猫条_{i}.mp4").write_bytes(b"pet%d" % i)
            (home / f"收纳盒_{i}.mp4").write_bytes(b"home%d" % i)
        (misc / "台灯_0.mp4").write_bytes(b"misc0")
        (misc / "台灯_1.mp4").write_bytes(b"misc1")
        write_niche_index(misc, ["台灯_1.mp4"], "家居家电")
        check("niche from folder", video_niche(pet / "猫条_0.mp4", DEFAULT_NICHES) == "宠物")
        check("niche from alias folder", video_niche(home / "收纳盒_0.mp4", DEFAULT_NICHES) == "家居家电")
        check("niche from index", video_niche(misc / "台灯_1.mp4", DEFAULT_NICHES) == "家居家电")
        check("no niche", video_niche(misc / "台灯_0.mp4", DEFAULT_NICHES) == "")
        check("allows", niche_allows("宠物", "宠物") and not niche_allows("宠物", "家居家电") and niche_allows("", "") and not niche_allows("", "宠物"))

        # 4) 发布分配：宠物号只拿宠物视频，家居号只拿家居视频，未设赛道号只拿未标视频
        accs = tdp / "tb_accounts"
        for name, meta in (("宠物号", {"niche": "宠物", "level": 0}), ("家居号", {"niche": "家居家电", "level": 2}), ("空白号", {})):
            (accs / name).mkdir(parents=True)
            if meta:
                save_meta(accs / name, meta)
        tbm.TB_ACCOUNTS_DIR = accs
        tbm.publish_ledger = PublishLedger(tdp / "ledger.db")
        captured = {}
        tb2 = tbm.TaobaoGuanghePublisherManager()
        tb2._publish_multi_worker = lambda batches: captured.update({a: [Path(x["output_path"]).name for x in b] for a, b in batches}) or setattr(tb2, "publishing", False)
        recs = []
        for d in (pet, home, misc):
            recs += tb2.collect_latest_batch_records(d)
        res = tb2.start_publish_batch(records=recs, account_names=["宠物号", "家居号", "空白号"])
        import time as _t
        _t.sleep(0.3)
        check("publish started", res.get("ok"), str(res))
        check("pet account only pet videos", sorted(captured.get("宠物号", [])) == ["猫条_0.mp4", "猫条_1.mp4", "猫条_2.mp4"], str(captured.get("宠物号")))
        check("home account only home videos", sorted(captured.get("家居号", [])) == ["台灯_1.mp4", "收纳盒_0.mp4", "收纳盒_1.mp4", "收纳盒_2.mp4"], str(captured.get("家居号")))
        check("blank account only untagged", captured.get("空白号", []) == ["台灯_0.mp4"], str(captured.get("空白号")))

        # 5) 账号列表带上层级/赛道/可带货
        det = {d["name"]: d for d in tb2.list_accounts_info()}
        check("list shows sell flags", det["家居号"]["can_sell"] and not det["宠物号"]["can_sell"], str({k: (v["level_label"], v["can_sell"]) for k, v in det.items()}))
        r = tb2.set_account_meta("宠物号", sell_override="on")
        check("manual override saved", r["ok"] and load_meta(accs / "宠物号").get("sell_override") == "on")
        tb2._save_profile("宠物号", {"focus": "家居", "level": 1})
        check("auto niche follows focus when not set by hand", load_meta(accs / "宠物号").get("niche") == "家居家电")
        tb2.set_account_meta("空白号", niche="宠物")
        tb2._save_profile("空白号", {"focus": "美食"})
        check("manual niche wins over focus", load_meta(accs / "空白号").get("niche") == "宠物")

    print("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
