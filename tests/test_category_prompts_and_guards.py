"""Regression tests for category prompt routing (家电/家居/宠物零食),
spec/species conflict guards, and cross-platform niche isolation (快手/抖音)."""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.account_profile import DEFAULT_NICHES, save_meta, write_niche_index
from core.asr_llm import (
    CATEGORY_PROMPT_PROFILES,
    build_project_brief_template,
    load_project_brief_for_video,
    resolve_platform_tone,
    resolve_project_brief,
    resolve_prompt_profile,
    scan_folder_project_briefs,
)
from core.ks_publisher import extract_product_search_keyword
from core.product_matcher import check_spec_conflict

FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAIL
    if cond:
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} -- {detail}")


def test_prompt_routing() -> None:
    print("[1] Category prompt routing (家电 / 家居 / 宠物零食)")

    p1 = resolve_prompt_profile({"publish_niche": "宠物零食"}, {"product_name": "好物"})
    check("explicit 宠物零食 -> pet_snack", p1["key"] == "pet_snack", str(p1))

    p2 = resolve_prompt_profile(
        {"publish_niche": "宠物"},
        {"product_name": "冻干鸡肉粒", "raw_hint": "猫条冻干鸡胸肉"},
    )
    check("宠物 + 冻干 -> pet_snack", p2["key"] == "pet_snack", str(p2))

    p3 = resolve_prompt_profile(
        {"publish_niche": "宠物"},
        {"product_name": "豆腐猫砂", "raw_hint": "除臭结团猫砂"},
    )
    check("宠物 + 猫砂 -> pet_general", p3["key"] == "pet_general", str(p3))

    p4 = resolve_prompt_profile(
        {"publish_niche": "家居家电"},
        {"product_name": "空气炸锅", "raw_hint": "家用大容量空气炸锅"},
    )
    check("家居家电 + 空气炸锅 -> appliance", p4["key"] == "appliance", str(p4))

    p5 = resolve_prompt_profile(
        {"publish_niche": "家居家电"},
        {"product_name": "桌面收纳盒", "raw_hint": "透明抽屉收纳箱"},
    )
    check("家居家电 + 收纳盒 -> home", p5["key"] == "home", str(p5))

    p6 = resolve_prompt_profile({"publish_niche": "家电"}, {"product_name": "好物"})
    check("explicit 家电 -> appliance", p6["key"] == "appliance", str(p6))

    p7 = resolve_prompt_profile({"publish_niche": "家居日用"}, {"product_name": "好物"})
    check("explicit 家居日用 -> home", p7["key"] == "home", str(p7))

    p8 = resolve_prompt_profile(
        {"publish_niche": ""},
        {"product_name": "好物"},
        video_path=Path("/tmp/素材/宠物零食/demo.mp4"),
    )
    check("auto-detect from folder 宠物零食", p8["key"] == "pet_snack", str(p8))

    p9 = resolve_prompt_profile(
        {"publish_niche": ""},
        {"product_name": "好物"},
        video_path=Path("/tmp/素材/家电/demo.mp4"),
    )
    check("auto-detect from folder 家电", p9["key"] == "appliance", str(p9))

    p10 = resolve_prompt_profile({"publish_niche": ""}, {"product_name": "普通好物"})
    check("fallback general", p10["key"] == "general", str(p10))

    # Prompt safety guardrails
    pet_prof = CATEGORY_PROMPT_PROFILES["pet_snack"]
    check("pet_snack forbids medical claims & human eating", "治病" in pet_prof["compliance_rules"] and "铲屎官" in pet_prof["audience_tone"])
    app_prof = CATEGORY_PROMPT_PROFILES["appliance"]
    check("appliance forbids fabricated wattage/capacity", "功率" in app_prof["compliance_rules"] and "除菌率" in app_prof["compliance_rules"])


def test_spec_and_species_guards() -> None:
    print("[2] Appliance power & pet species conflict guards")
    check("500W vs 2000W blocked", bool(check_spec_conflict("500W迷你暖风机", "2000W大功率取暖器")))
    check("1.5kW vs 800W blocked", bool(check_spec_conflict("1.5kW空气炸锅", "800瓦小容量炸锅")))
    check("1500W vs 1.5kW allowed", check_spec_conflict("1500W电吹风", "1.5kW高速吹风机") is None)
    check("猫条 vs 狗粮 blocked", bool(check_spec_conflict("鲜肉猫条零食", "幼犬狗粮冻干")))
    check("狗零食 vs 猫罐头 blocked", bool(check_spec_conflict("狗狗专用磨牙棒狗零食", "成猫专用猫罐头")))
    check("猫狗通用 vs 狗零食 allowed", check_spec_conflict("冻干鸡肉粒猫狗通用", "狗狗专用磨牙肉干") is None)
    check("keyword extracts pet snack noun", "猫条" in extract_product_search_keyword("这款鲜肉猫条太香了", "", {}))
    check("keyword extracts appliance noun", "空气炸锅" in extract_product_search_keyword("这个大容量空气炸锅太省心了", "", {}))


def test_cross_platform_niche_isolation() -> None:
    print("[3] Kuaishou & Douyin publisher cross-niche isolation")
    import core.ks_publisher as ksp
    import core.dy_publisher as dyp
    from core.publish_ledger import PublishLedger

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        v_dir = tmp / "videos"
        v_dir.mkdir()
        p_pet = v_dir / "冻干猫条.mp4"
        p_app = v_dir / "高速吹风机.mp4"
        p_misc = v_dir / "普通支架.mp4"
        for f in (p_pet, p_app, p_misc):
            f.write_bytes(b"0" * 64)
        write_niche_index(v_dir, [p_pet.name], "宠物零食")
        write_niche_index(v_dir, [p_app.name], "家电")

        recs = [
            {"output_path": str(p_pet), "title": "冻干猫条", "full_caption": "冻干猫条", "product_kw": "猫条"},
            {"output_path": str(p_app), "title": "高速吹风机", "full_caption": "高速吹风机", "product_kw": "吹风机"},
            {"output_path": str(p_misc), "title": "普通支架", "full_caption": "普通支架", "product_kw": "支架"},
        ]

        # Test Kuaishou niche isolation
        ks_accs = tmp / "ks_accs"
        save_meta(ks_accs / "快手宠物号", {"niche": "宠物零食"})
        save_meta(ks_accs / "快手家电号", {"niche": "家电"})
        save_meta(ks_accs / "快手空白号", {"niche": ""})

        orig_ks_dir = ksp.KS_ACCOUNTS_DIR
        orig_ks_ledger = ksp.publish_ledger
        captured_ks = {}
        try:
            ksp.KS_ACCOUNTS_DIR = ks_accs
            ksp.publish_ledger = PublishLedger(tmp / "ks_ledger.db")
            pub = ksp.KuaishouPublisherManager()
            pub._publish_multi_worker = lambda batches: (
                captured_ks.update({a: [Path(x["output_path"]).name for x in items] for a, items in batches}),
                setattr(pub, "publishing", False),
            )
            res = pub.start_publish_batch(records=recs, account_names=["快手宠物号", "快手家电号", "快手空白号"])
            check("ks publish started", bool(res.get("ok")), str(res))
            import time
            time.sleep(0.15)
            check("ks pet acct -> only pet snack", captured_ks.get("快手宠物号") == ["冻干猫条.mp4"], str(captured_ks))
            check("ks appliance acct -> only appliance", captured_ks.get("快手家电号") == ["高速吹风机.mp4"], str(captured_ks))
            check("ks blank acct -> only untagged", captured_ks.get("快手空白号") == ["普通支架.mp4"], str(captured_ks))
        finally:
            ksp.KS_ACCOUNTS_DIR = orig_ks_dir
            ksp.publish_ledger = orig_ks_ledger

        # Test Douyin (CreatorPublisher) niche isolation
        import core.creator_publisher as cp
        dy_accs = tmp / "dy_accs"
        save_meta(dy_accs / "抖音宠物号", {"niche": "宠物零食"})
        save_meta(dy_accs / "抖音家电号", {"niche": "家电"})

        orig_cp_ledger = cp.publish_ledger
        captured_dy = {}
        try:
            cp.publish_ledger = PublishLedger(tmp / "dy_ledger.db")
            dy_pub = dyp.DouyinPublisherManager()
            dy_pub.accounts_dir = dy_accs
            dy_pub._publish_multi_worker = lambda batches: (
                captured_dy.update({a: [Path(x["output_path"]).name for x in items] for a, items in batches}),
                setattr(dy_pub, "publishing", False),
            )
            res = dy_pub.start_publish_batch(records=recs, account_names=["抖音宠物号", "抖音家电号"])
            check("dy publish started", bool(res.get("ok")), str(res))
            time.sleep(0.15)
            check("dy pet acct -> only pet snack", captured_dy.get("抖音宠物号") == ["冻干猫条.mp4"], str(captured_dy))
            check("dy appliance acct -> only appliance", captured_dy.get("抖音家电号") == ["高速吹风机.mp4"], str(captured_dy))
        finally:
            cp.publish_ledger = orig_cp_ledger


def test_three_layer_and_project_brief_txt() -> None:
    print("[4] 3-Layer Prompt Overlay & 项目要点.txt (UTF-8 / Windows GBK / Subfolder priority)")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "宠物零食总目录"
        sub_cat = root / "鲜肉猫条"
        sub_dog = root / "冻干鸡肉粒"
        sub_cat.mkdir(parents=True)
        sub_dog.mkdir(parents=True)

        # Root-level UTF-8 brief with # comments
        (root / "项目要点.txt").write_text(
            "# 说明注释行应该被自动忽略\n通用要求：不要提具体价格\n",
            encoding="utf-8",
        )
        # Subfolder 1: Windows GBK encoded 项目要点.txt (overrides root!)
        (sub_cat / "项目要点.txt").write_bytes(
            "# 猫条专属注释\n核心卖点：羊奶鲜肉猫条、骗猫喝水神器\n受众：养猫铲屎官\n".encode("gb18030")
        )
        v_cat = sub_cat / "01.mp4"
        v_dog = sub_dog / "02.mp4"
        v_cat.write_bytes(b"00")
        v_dog.write_bytes(b"00")

        b_cat, src_cat = load_project_brief_for_video(v_cat, work_folder=root)
        check("GBK subfolder 项目要点.txt overrides root & strips #", "骗猫喝水神器" in b_cat and "说明注释" not in b_cat, f"{b_cat} ({src_cat})")
        check("subfolder source label includes folder", src_cat == "鲜肉猫条/项目要点.txt", src_cat)

        b_dog, src_dog = load_project_brief_for_video(v_dog, work_folder=root)
        check("subfolder without own txt falls back to root 项目要点.txt", "不要提具体价格" in b_dog and src_dog == "项目要点.txt", f"{b_dog} ({src_dog})")

        merged, m_src = resolve_project_brief(
            {"work_folder": str(root), "project_brief": "结尾提醒趁活动囤货"},
            video_path=v_cat,
        )
        check("merges folder 项目要点.txt + UI project_brief", "骗猫喝水神器" in merged and "趁活动囤货" in merged and "界面要点" in m_src, f"{merged} ({m_src})")

        scanned = scan_folder_project_briefs(root, include_subfolders=True)
        check("scan_folder_project_briefs detects root + subfolder txts", scanned["count"] == 2, str(scanned))

        tmpl = build_project_brief_template("宠物零食")
        check("template tailored to 宠物零食", "冻干" in tmpl and tmpl.startswith("#"), tmpl[:80])

        pk, pl, pt = resolve_platform_tone({"platform_preset": "auto_multi"})
        check("Layer 3 auto_multi avoids single-platform jargon", pk == "auto_multi" and pl == "抖快淘通用" and "同时发抖音、快手和淘宝光合" in pt, pt)
        pk2, pl2, _ = resolve_platform_tone({"platform_preset": "taobao"})
        check("Layer 3 taobao preset", pk2 == "taobao" and pl2 == "淘宝光合")


if __name__ == "__main__":
    test_prompt_routing()
    test_spec_and_species_guards()
    test_cross_platform_niche_isolation()
    test_three_layer_and_project_brief_txt()
    print(f"\nSummary: {'ALL PASS' if FAIL == 0 else f'{FAIL} FAILED'}")
    sys.exit(0 if FAIL == 0 else 1)
