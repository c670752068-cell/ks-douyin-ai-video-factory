import os
import signal
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core import antigravity_cli, cloud_updater, runtime_log
from core.asr_llm import build_project_brief_template, scan_folder_project_briefs, test_api_connections
from core.budget_guard import budget_guard
from core.config import BASE_DIR, DY_ACCOUNTS_DIR, INPUT_DIR, JD_ACCOUNTS_DIR, KS_ACCOUNTS_DIR, OUTPUT_DIR, TB_ACCOUNTS_DIR, VOICES_DIR, ensure_dirs, load_config, redact_config_for_ui, save_config
from core.downloader import download_manager
from core.ffmpeg_utils import check_capabilities
from core.file_workflow import IMAGE_EXTS, VIDEO_EXTS, list_images, list_videos, matching_images
from core.ks_publisher import ks_publisher
from core.pipeline import job_manager
from core.product_matcher import product_catalog
from core.publish_ledger import publish_ledger
from core.tb_publisher import tb_publisher
from core.dy_publisher import dy_publisher
from core.jd_publisher import jd_publisher

ensure_dirs()
app = FastAPI(title="抖音快手 AI 带货视频工作台")

app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


class FolderReq(BaseModel):
    path: Optional[str] = None
    target: Optional[str] = "work"


class AgyLoginReq(BaseModel):
    switch_account: bool = False


class QueueAddReq(BaseModel):
    path: Optional[str] = None
    use_clipboard_first: bool = True
    config_updates: Optional[Dict[str, Any]] = None


class QueueRemoveReq(BaseModel):
    id: str


class StartBatchReq(BaseModel):
    work_folder: Optional[str] = None
    input_dir: Optional[str] = None  # Legacy compat
    config_updates: Optional[Dict[str, Any]] = None


class DownloadLinksReq(BaseModel):
    links_text: str
    target_dir: Optional[str] = None
    auto_start_remix: bool = True
    max_profile_videos: int = 30


class ScraperLoginReq(BaseModel):
    platform: str


class KsAccountReq(BaseModel):
    account_name: str = ""
    account_names: Optional[list[str]] = None
    config_updates: Optional[Dict[str, Any]] = None


class AccountMetaReq(BaseModel):
    niche: Optional[str] = None
    sell_override: Optional[str] = None


class NichesReq(BaseModel):
    niches: list[str]


class LedgerActionReq(BaseModel):
    job_id: Optional[int] = None
    platform: Optional[str] = None
    uid: Optional[str] = None
    action: str = "reset"


class CatalogSkuReq(BaseModel):
    id: Optional[str] = None
    name: str
    keywords: Optional[str] = ""
    ks_item_id: Optional[str] = ""
    tb_item_id: Optional[str] = ""
    dy_item_id: Optional[str] = ""
    jd_item_id: Optional[str] = ""
    spec_hint: Optional[str] = ""


class LogClearReq(BaseModel):
    tab: str = "all"


class LogUploadReq(BaseModel):
    note: str = ""
    tab: str = "batch"
    memory_log: str = ""


def _resolve_work_folder(cfg: Optional[Dict[str, Any]] = None) -> Path:
    c = cfg or load_config()
    wf = (c.get("work_folder") or "").strip()
    if wf and Path(wf).expanduser().is_dir():
        return Path(wf).expanduser().resolve()
    return INPUT_DIR


def _read_clipboard_text_win32() -> str:
    """Thread-safe native Win32 clipboard reader (never spins up Tk inside FastAPI worker threads)."""
    if os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetClipboardData.restype = wintypes.HANDLE
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

        if not user32.OpenClipboard(None):
            return ""
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr) or ""
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception:
        return ""


def _read_clipboard_folder(exclude_paths: list[str]) -> str:
    """Checks Windows clipboard for a valid existing directory path (excluding already queued/running folders)."""
    raw = _read_clipboard_text_win32()
    txt = str(raw or "").strip().strip('"').strip("'").strip()
    if not txt or "\n" in txt or "\r" in txt or len(txt) > 400:
        return ""
    try:
        p = Path(txt).expanduser()
        if not p.is_absolute() or not p.is_dir():
            return ""
        resolved = str(p.resolve())
    except OSError:
        return ""

    skip = set()
    for ex in exclude_paths:
        if ex and str(ex).strip():
            try:
                skip.add(str(Path(ex).expanduser().resolve()).casefold())
            except OSError:
                pass
    return "" if resolved.casefold() in skip else resolved


def _native_pick_directory(initial_dir: Optional[str] = None, title: str = "选择工作文件夹") -> str:
    """Runs tkinter folder dialog in an isolated main-thread child process so repeated clicks never hang."""
    init = initial_dir if (initial_dir and Path(initial_dir).is_dir()) else str(_resolve_work_folder())
    helper = (
        "import sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.lift()\n"
        "root.attributes('-topmost', True)\n"
        "root.focus_force()\n"
        "p = filedialog.askdirectory(initialdir=sys.argv[1], title=sys.argv[2], parent=root)\n"
        "root.destroy()\n"
        "if p:\n"
        "    sys.stdout.buffer.write(p.encode('utf-8'))\n"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [sys.executable, "-c", helper, init, title],
        capture_output=True,
        creationflags=creation_flags,
        timeout=180,
    )
    chosen = res.stdout.decode("utf-8", errors="ignore").strip()
    return str(Path(chosen).resolve()) if chosen else ""


@app.on_event("startup")
def on_startup() -> None:
    runtime_log.append_runtime_log(
        "系统",
        f"🚀 带货发财树 AI {cloud_updater.current_version()}V 启动就绪（端口 {os.environ.get('KS_FACTORY_PORT', '7865')}）",
    )
    wf = _resolve_work_folder()
    download_manager.sync_watcher(
        wf,
        lambda: bool(job_manager.start_batch(str(wf)).get("ok")),
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(BASE_DIR / "static" / "index.html"))


@app.get("/api/env")
def api_env() -> Dict[str, Any]:
    try:
        caps = check_capabilities()
    except FileNotFoundError as e:
        # 缺 ffmpeg 时界面照常打开，并明确告诉用户缺什么
        caps = {"ffmpeg_path": "", "nvenc": False, "libass": False, "error": str(e)}
    cfg = load_config()
    wf = _resolve_work_folder(cfg)
    units, raw_vids = job_manager.scan_work_folder(
        work_folder=wf,
        include_subfolders=bool(cfg.get("include_subfolders", True)),
        batch_mode=str(cfg.get("batch_mode", "single_fission")),
        variants_per_item=int(cfg.get("variants_per_item", 1)),
        process_qty=int(cfg.get("process_qty", 0)),
        group_images=bool(cfg.get("ai_video_group_images", True)),
    )
    raw_imgs = list_images(wf, include_subfolders=bool(cfg.get("include_subfolders", True)), exclude_video_covers=True)
    return {
        "capabilities": caps,
        "work_folder": str(wf),
        "default_input_dir": str(INPUT_DIR),
        "detected_videos": len(raw_vids),
        "detected_images": len(raw_imgs),
        "detected_tasks": len(units),
        "queue_count": len(job_manager.folder_queue),
        "ks_accounts": ks_publisher.list_accounts(),
        "ks_account_details": ks_publisher.list_accounts_info(),
        "tb_accounts": tb_publisher.list_accounts(),
        "tb_account_details": tb_publisher.list_accounts_info(),
        "dy_account_details": dy_publisher.list_accounts_info(),
        "jd_account_details": jd_publisher.list_accounts_info(),
        "budget_today": budget_guard.get_today_summary(),
        "app_version": cloud_updater.current_version(),
        "app_sha": cloud_updater.local_commit_sha(),
        "github_repo": cloud_updater.REPO,
        "backup_count": len(cloud_updater.list_backups()),
        "launcher_outdated": cloud_updater.launcher_outdated(),
    }


@app.get("/api/config")
def api_get_config() -> Dict[str, Any]:
    cfg = load_config()
    if not cfg.get("work_folder") or not Path(cfg["work_folder"]).is_dir():
        cfg["work_folder"] = str(INPUT_DIR)
    return redact_config_for_ui(cfg)


@app.post("/api/config")
def api_save_config(payload: Dict[str, Any]) -> Dict[str, Any]:
    updated = save_config(payload)
    wf = _resolve_work_folder(updated)
    download_manager.sync_watcher(
        wf,
        lambda: bool(job_manager.start_batch(str(wf)).get("ok")),
    )
    return {"ok": True, "config": redact_config_for_ui(updated)}


@app.post("/api/test_keys")
def api_test_keys(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = save_config(payload)
    res = test_api_connections(cfg)
    return {"ok": True, "results": res}


@app.get("/api/agy/status")
def api_agy_status() -> Dict[str, Any]:
    return {"ok": True, **antigravity_cli.get_status()}


@app.post("/api/agy/login")
def api_agy_login(req: AgyLoginReq) -> Dict[str, Any]:
    return antigravity_cli.open_login(switch_account=req.switch_account)


@app.post("/api/scan")
def api_scan(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    folder_str = (payload.get("work_folder") or payload.get("input_dir") or cfg.get("work_folder") or str(INPUT_DIR)).strip()
    wf = Path(folder_str).expanduser()
    if not wf.is_dir():
        return {"ok": False, "error": f"文件夹不存在: {wf}", "videos": 0, "tasks": 0, "sample_files": []}

    inc_sub = payload.get("include_subfolders")
    if inc_sub is None:
        inc_sub = cfg.get("include_subfolders", True)
    mode = payload.get("batch_mode") or cfg.get("batch_mode", "single_fission")
    variants = max(1, int(payload.get("variants_per_item") or cfg.get("variants_per_item", 1)))
    qty = max(0, int(payload.get("process_qty") if payload.get("process_qty") is not None else cfg.get("process_qty", 0)))

    group_imgs = payload.get("ai_video_group_images")
    if group_imgs is None:
        group_imgs = cfg.get("ai_video_group_images", True)

    units, raw_vids = job_manager.scan_work_folder(
        work_folder=wf,
        include_subfolders=bool(inc_sub),
        batch_mode=mode,
        variants_per_item=variants,
        process_qty=qty,
        group_images=bool(group_imgs),
    )
    raw_imgs = list_images(wf, include_subfolders=bool(inc_sub), exclude_video_covers=True)
    def _pack_sample(vp: Path, is_finished: bool = False) -> Dict[str, Any]:
        is_img = vp.suffix.lower() in IMAGE_EXTS
        imgs = [] if is_img else matching_images(vp)
        return {
            "name": vp.name,
            "stem": vp.stem,
            "folder": vp.parent.name,
            "path": str(vp.resolve()),
            "url": f"/api/media?path={quote(str(vp.resolve()))}",
            "cover_url": f"/api/media?path={quote(str(vp.resolve()))}" if is_img else (f"/api/media?path={quote(str(imgs[0].resolve()))}" if imgs else ""),
            "is_image": is_img,
            "is_finished": is_finished,
        }

    samples = [_pack_sample(vp, False) for vp in raw_vids[:24]]
    if mode == "ai_video_gen" and len(samples) < 24:
        samples.extend(_pack_sample(ip, False) for ip in raw_imgs[: 24 - len(samples)])
    finished_samples: list[Dict[str, Any]] = []
    succ_dir = wf / "制作成功"
    if succ_dir.is_dir():
        fin_vids = list_videos(succ_dir, include_subfolders=bool(inc_sub))
        fin_vids.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        finished_samples = [_pack_sample(vp, True) for vp in fin_vids[:18]]
    sub_folders = len({vp.parent for vp in (raw_vids + raw_imgs)})
    project_briefs = scan_folder_project_briefs(wf, include_subfolders=bool(inc_sub))
    return {
        "ok": True,
        "work_folder": str(wf.resolve()),
        "videos": len(raw_vids),
        "images": len(raw_imgs),
        "tasks": len(units),
        "finished_count": len(list_videos(succ_dir, include_subfolders=bool(inc_sub))) if succ_dir.is_dir() else 0,
        "folder_spread": sub_folders,
        "sample_files": samples,
        "finished_samples": finished_samples,
        "project_briefs": project_briefs,
    }


@app.post("/api/project_brief/init")
def api_init_project_brief(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    folder_str = str(payload.get("work_folder") or cfg.get("work_folder") or str(INPUT_DIR)).strip()
    wf = Path(folder_str).expanduser()
    if not wf.is_dir():
        return {"ok": False, "error": f"请先选择有效的工作文件夹（不存在: {wf}）"}
    niche = str(payload.get("publish_niche") if payload.get("publish_niche") is not None else (cfg.get("publish_niche") or "")).strip()
    target_txt = wf / "项目要点.txt"
    created = False
    if not target_txt.exists():
        target_txt.write_text(build_project_brief_template(niche), encoding="utf-8")
        created = True
    if payload.get("open_file", True):
        try:
            if os.name == "nt":
                os.startfile(str(target_txt))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target_txt)])
        except Exception:
            pass
    info = scan_folder_project_briefs(wf, include_subfolders=bool(cfg.get("include_subfolders", True)))
    return {
        "ok": True,
        "created": created,
        "path": str(target_txt.resolve()),
        "project_briefs": info,
    }


@app.post("/api/pick_folder")
def api_pick_folder(req: FolderReq) -> Dict[str, Any]:
    try:
        chosen = _native_pick_directory(initial_dir=req.path, title="选择视频工作文件夹")
        if chosen:
            return {"ok": True, "path": chosen}
        return {"ok": False, "path": ""}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/open_folder")
def api_open_folder(req: FolderReq) -> Dict[str, Any]:
    cfg = load_config()
    raw_path = (req.path or "").strip().strip('"').strip("'")
    if raw_path:
        p = Path(raw_path).expanduser()
        if not p.exists():
            return {"ok": False, "error": f"文件夹不存在: {raw_path}"}
        target_path = p.resolve()
    elif req.target == "voices":
        target_path = VOICES_DIR
        target_path.mkdir(parents=True, exist_ok=True)
    elif req.target == "ks_accounts":
        target_path = KS_ACCOUNTS_DIR
        target_path.mkdir(parents=True, exist_ok=True)
    elif req.target == "tb_accounts":
        target_path = TB_ACCOUNTS_DIR
        target_path.mkdir(parents=True, exist_ok=True)
    elif req.target == "dy_accounts":
        target_path = DY_ACCOUNTS_DIR
        target_path.mkdir(parents=True, exist_ok=True)
    elif req.target == "jd_accounts":
        target_path = JD_ACCOUNTS_DIR
        target_path.mkdir(parents=True, exist_ok=True)
    else:
        target_path = _resolve_work_folder(cfg)
        target_path.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        try:
            os.startfile(str(target_path))
        except Exception:
            subprocess.Popen(["explorer.exe", str(target_path)])
    return {"ok": True, "opened": str(target_path)}


# --- Multi-Folder Queue Endpoints (发财树 +排队文件夹 / 排队N) ---
@app.get("/api/queue")
def api_queue_list() -> Dict[str, Any]:
    return job_manager.list_queue()


@app.post("/api/queue/add")
def api_queue_add(req: QueueAddReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    cfg = load_config()

    folder_path = (req.path or "").strip()
    from_clip = False
    if not folder_path and req.use_clipboard_first:
        st = job_manager.get_status()
        excludes = [it["folder"] for it in st["queue_items"]]
        if st["running"] and st["active_work_folder"]:
            excludes.append(st["active_work_folder"])
        elif cfg.get("work_folder"):
            excludes.append(cfg["work_folder"])
        clip_dir = _read_clipboard_folder(excludes)
        if clip_dir:
            folder_path = clip_dir
            from_clip = True

    if not folder_path:
        try:
            folder_path = _native_pick_directory(
                initial_dir=cfg.get("work_folder"),
                title="选择要加入排队的文件夹（可连续添加多个）",
            )
        except Exception as e:
            return {"ok": False, "error": str(e)}

    if not folder_path:
        return {"ok": False, "cancelled": True, "error": ""}

    return job_manager.enqueue_folder(folder_path, cfg_override=req.config_updates, from_clipboard=from_clip)


@app.post("/api/queue/remove")
def api_queue_remove(req: QueueRemoveReq) -> Dict[str, Any]:
    return job_manager.remove_queue_item(req.id)


@app.post("/api/queue/clear")
def api_queue_clear() -> Dict[str, Any]:
    return job_manager.clear_queue()


# --- Batch Execution & Completion Report ---
@app.post("/api/start")
def api_start(req: StartBatchReq) -> JSONResponse:
    target_wf = req.work_folder or req.input_dir
    updates = dict(req.config_updates or {})
    if target_wf:
        updates["work_folder"] = target_wf
    if updates:
        save_config(updates)
        wf = _resolve_work_folder()
        download_manager.sync_watcher(
            wf,
            lambda: bool(job_manager.start_batch(str(wf)).get("ok")),
        )
    res = job_manager.start_batch(target_wf)
    return JSONResponse(res)


@app.post("/api/stop")
def api_stop() -> Dict[str, Any]:
    job_manager.request_stop()
    return {"ok": True}


@app.get("/api/status")
def api_status() -> Dict[str, Any]:
    return job_manager.get_status()


@app.get("/api/report")
def api_report() -> Dict[str, Any]:
    return job_manager.get_last_report()


@app.get("/api/media")
def api_media(path: str = Query(..., description="Absolute local path to video or cover file")) -> FileResponse:
    try:
        p = Path(path).resolve()
    except OSError:
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not p.is_file() or p.suffix.lower() not in (VIDEO_EXTS | IMAGE_EXTS | {".mp3", ".wav", ".m4a"}):
        raise HTTPException(status_code=404, detail="Media file not found")

    # 2.1V Fix F12: Restrict media streaming strictly to workspace, current work_folder, active folder, or queued folders!
    allowed_roots = [BASE_DIR.resolve(), _resolve_work_folder().resolve()]
    if job_manager.active_work_folder:
        try:
            allowed_roots.append(Path(job_manager.active_work_folder).resolve())
        except OSError:
            pass
    for qi in job_manager.folder_queue:
        try:
            allowed_roots.append(Path(qi["folder"]).resolve())
        except OSError:
            pass
    if not any(root == p or root in p.parents for root in allowed_roots):
        raise HTTPException(status_code=403, detail="Access outside authorized work folders denied")
    return FileResponse(str(p))


# --- Link Downloader & Hot-Folder Endpoints ---
@app.post("/api/download_links")
def api_download_links(req: DownloadLinksReq) -> Dict[str, Any]:
    t_dir = Path(req.target_dir).expanduser() if req.target_dir else _resolve_work_folder()
    t_dir.mkdir(parents=True, exist_ok=True)
    return download_manager.start_url_download(
        raw_text=req.links_text,
        target_dir=t_dir,
        auto_start_remix=req.auto_start_remix,
        max_profile_videos=req.max_profile_videos,
        on_done_callback=lambda: job_manager.start_batch(str(t_dir)),
    )


@app.post("/api/scraper_login")
def api_scraper_login(req: ScraperLoginReq) -> Dict[str, Any]:
    return download_manager.open_scraper_login(req.platform)


@app.get("/api/download_status")
def api_download_status() -> Dict[str, Any]:
    return download_manager.get_status()


# --- Kuaishou Multi-Account Login & Auto-Publish Endpoints ---
@app.post("/api/ks/accounts/add")
def api_ks_account_add(req: KsAccountReq) -> Dict[str, Any]:
    return ks_publisher.add_account(req.account_name)


@app.delete("/api/ks/accounts/{account_name}")
def api_ks_account_delete(account_name: str) -> Dict[str, Any]:
    return ks_publisher.delete_account(account_name)


@app.post("/api/ks/accounts/{account_name}/meta")
def api_ks_account_meta(account_name: str, req: AccountMetaReq) -> Dict[str, Any]:
    return ks_publisher.set_account_meta(account_name, niche=req.niche, sell_override=req.sell_override)


@app.post("/api/ks/login")
def api_ks_login(req: KsAccountReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    return ks_publisher.open_account_login_window(req.account_name)


@app.post("/api/ks/publish")
def api_ks_publish(req: KsAccountReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    return ks_publisher.start_publish_batch(account_name=req.account_name, account_names=req.account_names)


@app.post("/api/ks/stop")
def api_ks_stop() -> Dict[str, Any]:
    ks_publisher.request_stop()
    return {"ok": True}


@app.get("/api/ks/status")
def api_ks_status() -> Dict[str, Any]:
    return ks_publisher.get_status()


# --- Taobao Guanghe (淘宝光合平台) Multi-Account Login & Auto-Publish Endpoints ---
@app.post("/api/tb/accounts/add")
def api_tb_account_add(req: KsAccountReq) -> Dict[str, Any]:
    return tb_publisher.add_account(req.account_name)


@app.delete("/api/tb/accounts/{account_name}")
def api_tb_account_delete(account_name: str) -> Dict[str, Any]:
    return tb_publisher.delete_account(account_name)


@app.post("/api/tb/login")
def api_tb_login(req: KsAccountReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    return tb_publisher.open_account_login_window(req.account_name)


@app.post("/api/tb/publish")
def api_tb_publish(req: KsAccountReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    return tb_publisher.start_publish_batch(account_name=req.account_name, account_names=req.account_names)


@app.post("/api/tb/stop")
def api_tb_stop() -> Dict[str, Any]:
    tb_publisher.request_stop()
    return {"ok": True}


@app.get("/api/tb/status")
def api_tb_status() -> Dict[str, Any]:
    return tb_publisher.get_status()


@app.post("/api/tb/accounts/refresh")
def api_tb_accounts_refresh(req: KsAccountReq) -> Dict[str, Any]:
    """逐个打开淘宝号光合首页，识别 G 层级 / 粉丝 / 专注领域。"""
    return tb_publisher.refresh_profiles(req.account_names)


@app.post("/api/tb/accounts/{account_name}/meta")
def api_tb_account_meta(account_name: str, req: AccountMetaReq) -> Dict[str, Any]:
    """手动设置淘宝号的赛道 / 带货开关（auto=按层级自动, on=强制带货, off=只发作品）。"""
    return tb_publisher.set_account_meta(account_name, niche=req.niche, sell_override=req.sell_override)


@app.get("/api/niches")
def api_niches_get() -> Dict[str, Any]:
    from core.account_profile import niche_list
    cfg = load_config()
    return {"ok": True, "niches": niche_list(cfg), "publish_niche": cfg.get("publish_niche") or ""}


@app.post("/api/niches")
def api_niches_set(req: NichesReq) -> Dict[str, Any]:
    from core.account_profile import niche_list
    clean: list[str] = []
    for n in req.niches:
        t = str(n or "").strip()[:12]
        if t and t not in clean:
            clean.append(t)
    if not clean:
        return {"ok": False, "error": "至少保留 1 个赛道"}
    save_config({"niches": clean})
    return {"ok": True, "niches": niche_list(load_config())}


# --- 抖音 / 京东 Multi-Account Login & Auto-Publish Endpoints (/api/dy/*, /api/jd/*) ---
_EXTRA_PUBLISHERS = {"dy": dy_publisher, "jd": jd_publisher}


def _register_publisher_routes(prefix: str, pub: Any) -> None:
    def _add(req: KsAccountReq) -> Dict[str, Any]:
        return pub.add_account(req.account_name)

    def _delete(account_name: str) -> Dict[str, Any]:
        return pub.delete_account(account_name)

    def _login(req: KsAccountReq) -> Dict[str, Any]:
        if req.config_updates:
            save_config(req.config_updates)
        return pub.open_account_login_window(req.account_name)

    def _publish(req: KsAccountReq) -> Dict[str, Any]:
        if req.config_updates:
            save_config(req.config_updates)
        return pub.start_publish_batch(account_name=req.account_name, account_names=req.account_names)

    def _stop() -> Dict[str, Any]:
        pub.request_stop()
        return {"ok": True}

    def _status() -> Dict[str, Any]:
        return pub.get_status()

    def _meta(account_name: str, req: AccountMetaReq) -> Dict[str, Any]:
        return pub.set_account_meta(account_name, niche=req.niche, sell_override=req.sell_override)

    app.add_api_route(f"/api/{prefix}/accounts/add", _add, methods=["POST"])
    app.add_api_route(f"/api/{prefix}/accounts/{{account_name}}", _delete, methods=["DELETE"])
    app.add_api_route(f"/api/{prefix}/accounts/{{account_name}}/meta", _meta, methods=["POST"])
    app.add_api_route(f"/api/{prefix}/login", _login, methods=["POST"])
    app.add_api_route(f"/api/{prefix}/publish", _publish, methods=["POST"])
    app.add_api_route(f"/api/{prefix}/stop", _stop, methods=["POST"])
    app.add_api_route(f"/api/{prefix}/status", _status, methods=["GET"])


for _prefix, _pub in _EXTRA_PUBLISHERS.items():
    _register_publisher_routes(_prefix, _pub)


# --- 2.2V Publish Ledger Review & SKU Product Catalog Endpoints ---
@app.get("/api/ledger/list")
def api_ledger_list(platform: str = "kuaishou", uid: str = "默认快手号1") -> Dict[str, Any]:
    return {
        "ok": True,
        "counts": publish_ledger.get_counts(platform, uid),
        "jobs": publish_ledger.list_jobs(platform, uid, limit=200),
    }


@app.post("/api/ledger/action")
def api_ledger_action(req: LedgerActionReq) -> Dict[str, Any]:
    if req.action == "reset" and req.job_id is not None:
        ok = publish_ledger.reset_job_to_ready(req.job_id)
        return {"ok": ok}
    if req.action == "mark_done" and req.job_id is not None:
        ok = publish_ledger.mark_job_done_manual(req.job_id)
        return {"ok": ok}
    if req.action == "reset_review_all" and req.platform and req.uid:
        n = publish_ledger.reset_all_review(req.platform, req.uid)
        return {"ok": True, "reset": n}
    if req.action == "clear_pending" and req.platform and req.uid:
        n = publish_ledger.clear_non_published(req.platform, req.uid)
        return {"ok": True, "removed": n}
    return {"ok": False, "error": "无效的账本操作"}


@app.get("/api/catalog")
def api_catalog_list() -> Dict[str, Any]:
    return {"ok": True, "items": product_catalog.list_skus()}


@app.post("/api/catalog")
def api_catalog_upsert(req: CatalogSkuReq) -> Dict[str, Any]:
    try:
        rec = product_catalog.upsert_sku(req.model_dump())
        return {"ok": True, "item": rec, "items": product_catalog.list_skus()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.delete("/api/catalog/{sku_id}")
def api_catalog_delete(sku_id: str) -> Dict[str, Any]:
    ok = product_catalog.delete_sku(sku_id)
    return {"ok": ok, "items": product_catalog.list_skus()}


@app.post("/api/preview_voice")
def api_preview_voice(payload: Dict[str, Any]) -> Dict[str, Any]:
    from core.config import TEMP_DIR
    from core.tts_subtitles import synthesize_script_and_subtitles

    cfg = load_config()
    persona = str(payload.get("qwen3_persona") or cfg.get("qwen3_persona") or "girl_excited").strip()
    cache_dir = TEMP_DIR / "voice_previews"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_wav = cache_dir / f"preview_{persona}.wav"
    if cached_wav.is_file() and cached_wav.stat().st_size > 4000:
        return {"ok": True, "url": f"/api/media?path={quote(str(cached_wav.resolve()))}", "cached": True}

    try:
        preview_cfg = dict(cfg)
        preview_cfg["qwen3_persona"] = persona
        work = cache_dir / f"build_{persona}"
        work.mkdir(parents=True, exist_ok=True)
        out_wav, _, _, _ = synthesize_script_and_subtitles(
            script_lines=["姐妹们看过来，十几块钱做到一物多用，真的太实用啦！"],
            work_dir=work,
            cfg=preview_cfg,
        )
        if out_wav and Path(out_wav).is_file():
            import shutil as _sh
            _sh.copy2(str(out_wav), str(cached_wav))
            return {"ok": True, "url": f"/api/media?path={quote(str(cached_wav.resolve()))}", "cached": False}
        return {"ok": False, "error": "试听音频生成为空"}
    except Exception as e:
        return {"ok": False, "error": f"试听合成失败：{str(e)[:120]}"}


@app.post("/api/shutdown")
def api_shutdown() -> Dict[str, Any]:
    def _exit_soon() -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Timer(0.4, _exit_soon).start()
    return {"ok": True}


# --- 3.2V 云端检查更新 / 热升级 / 回退 / 平滑重启 & 日志落盘与回传 GitHub ---
def _busy_task_reason() -> str:
    if job_manager.running:
        return "当前正在批量制作视频，请先等任务完成或停止后再执行版本更新。"
    for name, pub in (("快手", ks_publisher), ("淘宝", tb_publisher), ("抖音", dy_publisher), ("京东", jd_publisher)):
        if getattr(pub, "publishing", False):
            return f"当前正在执行{name}自动发布任务，请先停止后再执行版本更新。"
    if getattr(download_manager, "downloading", False):
        return "当前正在下载链接素材，请等待完成后再执行版本更新。"
    return ""


def _build_runtime_summary() -> str:
    parts: list[str] = []
    try:
        caps = check_capabilities()
        parts.append(f"- 渲染加速：`{'NVENC 显卡加速' if caps.get('nvenc') else 'CPU 软编'}` · FFmpeg `{caps.get('ffmpeg')}`")
    except Exception:
        pass
    try:
        b = budget_guard.get_today_summary()
        parts.append(f"- 今日 AI 费用：`¥{float(b.get('spent_yuan', 0.0)):.2f}` · 熔断 `{bool(b.get('circuit_open'))}`")
    except Exception:
        pass
    try:
        st = job_manager.get_status()
        parts.append(
            f"- 批产状态：`{'运行中' if st.get('running') else '空闲'}` · 完成 `{st.get('completed', 0)}/{st.get('total', 0)}` · 失败 `{st.get('failed', 0)}` · 排队文件夹 `{st.get('queue_count', 0)}`"
        )
    except Exception:
        pass
    try:
        parts.append(
            f"- 账号数量：快手 `{len(ks_publisher.list_accounts())}` · 淘宝 `{len(tb_publisher.list_accounts())}` · 抖音 `{len(dy_publisher.list_accounts())}` · 京东 `{len(jd_publisher.list_accounts())}`"
        )
    except Exception:
        pass
    try:
        agy = antigravity_cli.get_status()
        parts.append(
            f"- 反重力状态：`{'已安装' if agy.get('installed') else '未安装'}` · 登录 `{agy.get('logged_in')}`"
        )
    except Exception:
        pass
    return "\n".join(parts)


@app.get("/api/update/check")
def api_update_check() -> Dict[str, Any]:
    return cloud_updater.check_update()


@app.get("/api/update/status")
def api_update_status() -> Dict[str, Any]:
    return {"ok": True, **cloud_updater.update_manager.get_status()}


@app.post("/api/update/apply")
def api_update_apply() -> Dict[str, Any]:
    busy = _busy_task_reason()
    if busy:
        return {"ok": False, "error": busy}
    return cloud_updater.update_manager.start_upgrade()


@app.post("/api/update/rollback")
def api_update_rollback() -> Dict[str, Any]:
    busy = _busy_task_reason()
    if busy:
        return {"ok": False, "error": busy}
    return cloud_updater.rollback_last_backup()


@app.post("/api/update/launcher")
def api_update_launcher() -> Dict[str, Any]:
    return cloud_updater.update_launcher()


@app.post("/api/update/restart")
def api_update_restart() -> Dict[str, Any]:
    busy = _busy_task_reason()
    if busy:
        return {"ok": False, "error": busy}
    try:
        cloud_updater.schedule_backend_restart()
    except Exception as e:
        return {"ok": False, "error": f"启动重启助手失败：{e}"}

    def _exit_soon() -> None:
        os._exit(0)

    threading.Timer(0.35, _exit_soon).start()
    return {"ok": True, "message": "正在重启后台引擎并加载新版本…"}


@app.get("/api/logs/recent")
def api_logs_recent(max_lines: int = Query(300, ge=20, le=2000)) -> Dict[str, Any]:
    latest = runtime_log.get_latest_daily_log_path()
    return {
        "ok": True,
        "log_dir": str(runtime_log.get_log_dir().resolve()),
        "latest_file": str(latest.resolve()) if latest else "",
        "latest_name": latest.name if latest else "",
        "daily_log": runtime_log.tail_daily_log(max_lines),
        "backend_log": runtime_log.tail_backend_log(120),
        "files": runtime_log.list_daily_logs()[:14],
    }


@app.post("/api/logs/clear")
def api_logs_clear(req: LogClearReq) -> Dict[str, Any]:
    tab = (req.tab or "all").strip().lower()
    targets = {
        "batch": job_manager,
        "ks": ks_publisher,
        "tb": tb_publisher,
        "dy": dy_publisher,
        "jd": jd_publisher,
        "dl": download_manager,
    }
    if tab == "all":
        for obj in targets.values():
            with obj._lock:
                obj.logs.clear()
        return {"ok": True, "cleared": "all"}
    obj = targets.get(tab)
    if obj is not None:
        with obj._lock:
            obj.logs.clear()
        return {"ok": True, "cleared": tab}
    return {"ok": False, "error": f"未知日志分类：{tab}"}


@app.post("/api/logs/open_dir")
def api_logs_open_dir() -> Dict[str, Any]:
    log_dir = runtime_log.get_log_dir().resolve()
    if os.name == "nt":
        try:
            os.startfile(str(log_dir))  # type: ignore[attr-defined]
        except Exception:
            subprocess.Popen(["explorer.exe", str(log_dir)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(log_dir)])
    return {"ok": True, "opened": str(log_dir)}


@app.get("/api/logs/export")
def api_logs_export(tab: str = Query("daily")) -> Response:
    import time as _t

    tab_k = (tab or "daily").strip().lower()
    tab_map = {
        "batch": ("做视频", job_manager.get_status().get("logs") or []),
        "ks": ("快手", ks_publisher.get_status().get("logs") or []),
        "tb": ("淘宝", tb_publisher.get_status().get("logs") or []),
        "dy": ("抖音", dy_publisher.get_status().get("logs") or []),
        "jd": ("京东", jd_publisher.get_status().get("logs") or []),
        "dl": ("链接采集", download_manager.get_status().get("logs") or []),
    }
    parts: list[str] = [
        f"带货发财树 AI {cloud_updater.current_version()}V 导出日志",
        f"导出时间：{_t.strftime('%Y-%m-%d %H:%M:%S')}",
        "=" * 56,
    ]
    if tab_k in tab_map:
        cn, lines = tab_map[tab_k]
        parts.append(f"[{cn}实时日志]")
        parts.append("\n".join(lines) if lines else "（当前页签暂无实时日志）")
    else:
        daily = runtime_log.tail_daily_log(2000)
        parts.append("[今日按天落盘日志]")
        parts.append(daily or "（暂无落盘日志）")
        be = runtime_log.tail_backend_log(120)
        if be:
            parts.extend(["", "[后台引擎 backend.log]", be])

    content = cloud_updater.redact_secrets("\n".join(parts))
    fname = f"带货发财树日志_{_t.strftime('%Y%m%d_%H%M%S')}.txt"
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"}
    return Response(content=content.encode("utf-8"), media_type="text/plain; charset=utf-8", headers=headers)


@app.post("/api/logs/upload")
def api_logs_upload(req: LogUploadReq) -> Dict[str, Any]:
    tab_labels = {
        "batch": "做视频",
        "ks": "快手",
        "tb": "淘宝",
        "dy": "抖音",
        "jd": "京东",
        "dl": "链接采集",
        "daily": "今日落盘日志",
    }
    tab_key = (req.tab or "batch").strip().lower()
    mem_text = (req.memory_log or "").strip()
    if not mem_text:
        if tab_key == "batch":
            mem_text = "\n".join(job_manager.get_status().get("logs") or [])
        elif tab_key == "ks":
            mem_text = "\n".join(ks_publisher.get_status().get("logs") or [])
        elif tab_key == "tb":
            mem_text = "\n".join(tb_publisher.get_status().get("logs") or [])
        elif tab_key == "dy":
            mem_text = "\n".join(dy_publisher.get_status().get("logs") or [])
        elif tab_key == "jd":
            mem_text = "\n".join(jd_publisher.get_status().get("logs") or [])
        elif tab_key == "dl":
            mem_text = "\n".join(download_manager.get_status().get("logs") or [])
    return cloud_updater.upload_diagnostic_log(
        note=req.note,
        memory_log=mem_text,
        tab_label=tab_labels.get(tab_key, tab_key),
        runtime_summary=_build_runtime_summary(),
    )


@app.get("/api/logs/issues")
def api_logs_issues(limit: int = Query(8, ge=1, le=20)) -> Dict[str, Any]:
    return cloud_updater.list_recent_log_issues(limit=limit)


if __name__ == "__main__":
    port = int(os.environ.get("KS_FACTORY_PORT", "7865"))
    if os.environ.get("NO_BROWSER") != "1":
        webbrowser.open(f"http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
