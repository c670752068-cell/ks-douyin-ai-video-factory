"""混剪 AI 编排测试：不联网、不消耗额度（用假的 agy 和假的配音）。运行：python tests/test_clip_director.py"""
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import sample_footage
from core import antigravity_cli, clip_director as cd, pipeline
from core.config import DEFAULT_CONFIG
from core.ffmpeg_utils import detect_scenes, probe_media

FAILS = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    if not ok:
        FAILS.append(name)


FAKE_AGY = '''#!%s
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
mode = os.environ.get("FAKE_AGY", "ok")
with open(os.environ["FAKE_AGY_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(a, ensure_ascii=False) + "\\n")
if a[:2] == ["login", "--status"]:
    print("Signed in as tester@example.com (Google OAuth)." if mode != "signed_out" else "Not signed in."); sys.exit(0 if mode != "signed_out" else 1)
if a[0] == "usage":
    print(json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.3, "reset_time": "x"}]}, {"name": "Claude and GPT models", "buckets": [{"window": "5h", "remaining_fraction": 0}]}]}}})); sys.exit()
if a[0] == "models":
    print("Fetching available models...\\ngemini-helium-low\\tGemini Helium (Low)\\nclaude-x\\tClaude"); sys.exit()
if mode == "signed_out":
    print("Error: authentication required", file=sys.stderr); sys.exit(1)
if mode == "quota":
    print(json.dumps({"status": "ERROR", "response": "", "error": "RESOURCE_EXHAUSTED: quota exceeded"})); sys.exit(1)
if mode == "flaky" and sum('"-p"' in x for x in open(os.environ["FAKE_AGY_LOG"], encoding="utf-8")) %% 2:
    print(json.dumps({"status": "ERROR", "error": "tool was auto-denied"})); sys.exit(1)
assert Path("sheet_1.jpg").is_file() and json.loads(Path(a[a.index("--json-schema") + 1]).read_text(encoding="utf-8"))
def video(n, ids):
    return {"title": f"白色陶瓷马克杯第{n}款拍法", "hashtags": ["马克杯", "#好物"], "lines": [{"text": f"第{n}条开头看这个杯子", "shots": [ids[0], "S013"]}, {"text": "放在桌面刚刚好", "shots": [ids[1], "S999"]}, {"text": "全网最低快来买", "shots": []}, {"text": "喜欢就点购物车看看", "shots": [ids[2]]}]}
shots = [{"id": f"S{i:03d}", "role": "unusable" if i > 12 else ("hook", "scene", "detail")[i %% 3], "score": i %% 10, "desc": "杯子"} for i in range(1, 15)]
plan = {"has_old_subtitle": False, "shortage": "缺手持镜头", "shots": shots, "videos": [video(1, ["S003", "S001", "S005"]), video(2, ["S007", "S002", "S009"])]}
print(json.dumps({"status": "SUCCESS", "response": "", "structured_output": plan}, ensure_ascii=False))
''' % sys.executable


def fake_voice(script_lines, work_dir, **kw):
    import subprocess
    wav, ass = Path(work_dir) / "v.wav", Path(work_dir) / "v.ass"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=8", str(wav)], check=True)
    fake_voice.scripts.append(script_lines)
    return wav, 8.0, ass


fake_voice.scripts = []


def main():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        exe, log = tmp / "agy", tmp / "calls.log"
        exe.write_text(FAKE_AGY, encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_AGY_LOG"] = str(log)
        antigravity_cli.find_agy = lambda: str(exe)

        def calls():
            return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if '"-p"' in x] if log.exists() else []

        # 状态
        st = antigravity_cli.get_status()
        check("状态：已登录、额度、只列 Gemini 模型", st["signed_in"] and st["account"] == "tester@example.com" and st["quota"][0]["remaining_pct"] == 30 and len(st["quota"]) == 1 and [m["id"] for m in st["models"]] == ["gemini-helium-low"], st)
        os.environ["FAKE_AGY"] = "signed_out"
        check("状态：未登录", not antigravity_cli.get_status()["signed_in"])

        # 素材
        src = tmp / "工作" / "陶瓷杯"
        sample_footage.make(src)
        pool = [(v, s, e) for v in sorted(src.glob("*.mp4")) for s, e in detect_scenes(v)]
        shots = cd.sample_shots(pool)
        check("镜头编号连续且不超过上限", len(shots) == 14 and shots[0]["id"] == "S001" and len(cd.sample_shots(pool, 5)) == 5 and len({s["clip"][0] for s in cd.sample_shots(pool, 5)}) == 3)
        prompt = cd.build_prompt("陶瓷杯", 3, 15, DEFAULT_CONFIG, ["旧开头"])
        check("提示词占位符全部替换", "{{" not in prompt and "旧开头" in prompt and "陶瓷杯" in prompt)
        (src / "项目要点.txt").write_text("容量 350 毫升，可进微波炉", encoding="utf-8")
        prompt = cd.build_prompt("陶瓷杯", 3, 15, dict(DEFAULT_CONFIG, publish_niche="宠物零食", platform_preset="taobao"), [], pool[0][0], tmp / "工作")
        check("提示词带上赛道、平台和项目要点", "铲屎官" in prompt and "兽药" in prompt and "淘宝光合" in prompt and "350 毫升" in prompt)

        cfg = dict(DEFAULT_CONFIG, director_provider="antigravity", dashscope_api_key="")

        def fails(mode, **over):
            os.environ["FAKE_AGY"] = mode
            logs = []
            d = cd.ClipDirector(pool, "陶瓷杯", 1, 8, tmp / f"w_{mode}", dict(cfg, **over), logs.append)
            try:
                return d.get(0), logs
            except Exception as e:
                return e, logs

        e, _ = fails("signed_out")
        check("未登录时给出中文提示", isinstance(e, antigravity_cli.AntigravityError) and e.kind == "not_signed_in" and "登录反重力" in str(e), e)
        e, _ = fails("quota")
        check("额度用完时给出中文提示", isinstance(e, antigravity_cli.AntigravityError) and e.kind == "quota", e)
        real_qwen = cd._ask_qwen
        cd._ask_qwen = lambda prompt, sheets, c, n: ({"shots": [{"id": s["id"], "role": "hook", "score": 5} for s in shots], "videos": [{"title": "备用编排", "hashtags": [], "lines": [{"text": f"第{i}句口播文字", "shots": [f"S00{i}"]} for i in (1, 2, 3)]}]}, "千问测试")
        r, logs = fails("quota", dashscope_api_key="k")
        check("额度用完且有千问 Key 时改用千问", not isinstance(r, Exception) and r[0]["title"] == "备用编排" and any("改用千问" in x for x in logs), r)
        cd._ask_qwen = real_qwen

        before = len(calls())
        if before % 2:
            log.write_text(log.read_text(encoding="utf-8") + json.dumps(["-p"]) + "\n", encoding="utf-8")
            before += 1
        r, _ = fails("flaky")
        check("反重力偶发失败时自动重试一次", not isinstance(r, Exception) and len(calls()) - before == 2, r)

        # 编排清洗和镜头分配
        os.environ["FAKE_AGY"] = "ok"
        d = cd.ClipDirector(pool, "陶瓷杯", 3, 8, tmp / "w_ok", cfg, lambda m: None)
        before = len(calls())
        v, plan = d.get(0)
        v2, _ = d.get(1)
        used = [x for ln in v["lines"] for x in ln["shots"]]
        check("剔除水印镜头和不存在的镜头", used == ["S003", "S001", "S005"], used)
        check("删掉含极限词的口播", len(v["lines"]) == 3 and all("最低" not in ln["text"] for ln in v["lines"]))
        check("多条视频只调用一次 AI", len(calls()) - before == 1)
        check("两条视频开头不同", v["lines"][0] != v2["lines"][0])
        try:
            d.get(2)
            check("素材不够时少做", False)
        except cd.ShortageError as e:
            check("素材不够时少做并说明原因", "只够做 2 条" in str(e) and "缺手持镜头" in str(e), e)
        clips = cd.clips_for_video(v, plan, d.shots, 8.0)
        total = sum(e - s for _, s, e in clips)
        check("镜头总长贴合口播", abs(total - 8.0) < 0.85, total)
        check("同一条视频不重复用镜头", len({(c[0], c[1]) for c in clips}) == len(clips))
        bad = {s["clip"][:2] for s in d.shots if s["id"] in ("S013", "S014")}
        check("补镜头时也不用水印镜头", not bad & {(c[0], c[1]) for c in cd.clips_for_video(v, plan, d.shots, 25.0)})

        # 整条制作流程（真实渲染）
        pipeline.synthesize_script_and_subtitles = fake_voice
        pipeline.publish_ledger.enqueue_if_new = lambda *a, **k: None
        mgr = pipeline.BatchJobManager()
        run_logs = []
        mgr.log = run_logs.append
        pipeline.check_capabilities = lambda: {"libass": False}
        seen = {}
        real_render = pipeline.render_dedup_video

        def render(**kw):
            seen.update(kw["cfg"])
            return real_render(**kw)

        pipeline.render_dedup_video = render
        run_cfg = dict(cfg, batch_mode="multi_pool", variants_per_item=3, mix_target_sec=15, max_workers=2, target_width=270, target_height=480, move_failed_to_subfolder=True, enable_bgm=False)
        before = len(calls())
        report, recs = mgr._process_single_folder(tmp / "工作", run_cfg, "测试")
        outs = [Path(r["output_path"]) for r in recs]
        check("流程：做出 2 条，第 3 条因素材不够跳过", report["completed"] == 2 and report["failed"] == 1 and "素材只够做 2 条" in str(report["items"]), report)
        check("流程：ffmpeg 缺字幕组件时有提示", any("没有字幕" in x for x in run_logs), run_logs)
        check("流程：只调用一次 AI", len(calls()) - before == 1)
        check("流程：成片可播放", all(p.is_file() and abs(probe_media(p)["duration"] - 8.35) < 0.4 for p in outs), [probe_media(p)["duration"] for p in outs])
        prompt = calls()[-1]["prompt"] if isinstance(calls()[-1], dict) and "prompt" in calls()[-1] else str(calls()[-1])
        check("流程：按设置的秒数编排", "约 15 秒" in prompt, prompt[:200])
        check("流程：画面保持原样", seen["rotate_max_deg"] == 0 and seen["noise_strength"] == 0 and seen["crop_bottom_pct"] == 0.0)
        check("流程：素材原地未动", len(list(src.glob("*.mp4"))) == 3)
        check("流程：口播来自 AI 编排", any("开头看这个杯子" in s[0] for s in fake_voice.scripts))

        # 单条视频二次创作：一条做一条，不覆盖原视频
        import shutil as _sh
        own = tmp / "自己的视频"
        own.mkdir()
        for n in ("杯子A", "杯子B"):
            _sh.copy(src / "01.mp4", own / f"{n}.mp4")
        sizes = {p.name: p.stat().st_size for p in own.glob("*.mp4")}
        before = len(calls())
        report, recs = mgr._process_single_folder(own, dict(run_cfg, batch_mode="single_fission", variants_per_item=1, create_success_folder=False), "测试")
        check("单条：两条视频各做出一条", report["completed"] == 2 and len({r["output_path"] for r in recs}) == 2, report)
        check("单条：每条视频调用一次 AI", len(calls()) - before == 2)
        check("单条：原视频没有被覆盖或移动", {p.name: p.stat().st_size for p in own.glob("*.mp4")} == sizes and all(Path(r["output_path"]).parent.name == "制作成功" for r in recs))
        check("单条：选千问时仍走原流程", pipeline.format_mode_label(dict(run_cfg, batch_mode="single_fission", director_provider="qwen")).startswith("完整重制"))
        if len(sys.argv) > 1 and outs:
            import shutil
            shutil.copy(outs[0], sys.argv[1])
    print("ALL PASS" if not FAILS else f"FAILED: {FAILS}")
    return 1 if FAILS else 0



if __name__ == "__main__":
    sys.exit(main())
