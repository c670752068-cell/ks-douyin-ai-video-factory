import os
import signal
import subprocess
import threading
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.asr_llm import test_api_connections
from core.config import BASE_DIR, INPUT_DIR, KS_ACCOUNTS_DIR, OUTPUT_DIR, VOICES_DIR, ensure_dirs, load_config, save_config
from core.downloader import download_manager
from core.ffmpeg_utils import check_capabilities
from core.ks_publisher import ks_publisher
from core.pipeline import job_manager

ensure_dirs()
app = FastAPI(title="抖音快手 AI 带货视频全自动工厂")

app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


class FolderReq(BaseModel):
    path: Optional[str] = None
    target: Optional[str] = "input"


class StartBatchReq(BaseModel):
    input_dir: Optional[str] = None
    output_dir: Optional[str] = None
    config_updates: Optional[Dict[str, Any]] = None


class DownloadLinksReq(BaseModel):
    links_text: str
    target_dir: Optional[str] = None
    auto_start_remix: bool = True
    max_profile_videos: int = 30


class ScraperLoginReq(BaseModel):
    platform: str


class KsAccountReq(BaseModel):
    account_name: str
    config_updates: Optional[Dict[str, Any]] = None


@app.on_event("startup")
def on_startup() -> None:
    download_manager.sync_watcher(
        INPUT_DIR,
        lambda: bool(job_manager.start_batch().get("ok")),
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(BASE_DIR / "static" / "index.html"))


@app.get("/api/env")
def api_env() -> Dict[str, Any]:
    caps = check_capabilities()
    cfg = load_config()
    units = job_manager.scan_input_folder(
        INPUT_DIR,
        cfg.get("batch_mode", "auto"),
        int(cfg.get("variants_per_item", 1)),
    )
    return {
        "capabilities": caps,
        "default_input_dir": str(INPUT_DIR),
        "default_output_dir": str(OUTPUT_DIR),
        "detected_tasks": len(units),
        "ks_accounts": ks_publisher.list_accounts(),
    }


@app.get("/api/config")
def api_get_config() -> Dict[str, Any]:
    return load_config()


@app.post("/api/config")
def api_save_config(payload: Dict[str, Any]) -> Dict[str, Any]:
    updated = save_config(payload)
    download_manager.sync_watcher(
        INPUT_DIR,
        lambda: bool(job_manager.start_batch().get("ok")),
    )
    return {"ok": True, "config": updated}


@app.post("/api/test_keys")
def api_test_keys(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = save_config(payload)
    res = test_api_connections(cfg)
    return {"ok": True, "results": res}


@app.post("/api/scan")
def api_scan(payload: Dict[str, Any]) -> Dict[str, Any]:
    in_dir = Path(payload.get("input_dir") or str(INPUT_DIR))
    mode = payload.get("batch_mode") or "auto"
    variants = max(1, int(payload.get("variants_per_item") or 1))
    if not in_dir.exists():
        return {"ok": False, "error": f"目录不存在: {in_dir}", "tasks": 0}
    units = job_manager.scan_input_folder(in_dir, mode, variants)
    multi_cnt = sum(1 for u in units if u["mode"] == "multi_pool")
    single_cnt = sum(1 for u in units if u["mode"] == "single_fission")
    return {
        "ok": True,
        "tasks": len(units),
        "multi_pool_tasks": multi_cnt,
        "single_fission_tasks": single_cnt,
    }


@app.post("/api/pick_folder")
def api_pick_folder(req: FolderReq) -> Dict[str, Any]:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        initial = req.path if (req.path and Path(req.path).exists()) else str(INPUT_DIR)
        chosen = filedialog.askdirectory(initialdir=initial, title="选择视频文件夹")
        root.destroy()
        if chosen:
            return {"ok": True, "path": str(Path(chosen))}
        return {"ok": False, "path": ""}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/open_folder")
def api_open_folder(req: FolderReq) -> Dict[str, Any]:
    if req.path:
        target_path = Path(req.path)
    elif req.target == "output":
        target_path = OUTPUT_DIR
    elif req.target == "voices":
        target_path = VOICES_DIR
    elif req.target == "ks_accounts":
        target_path = KS_ACCOUNTS_DIR
    else:
        target_path = INPUT_DIR
    target_path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.Popen(["explorer.exe", str(target_path)])
    return {"ok": True, "opened": str(target_path)}


@app.post("/api/start")
def api_start(req: StartBatchReq) -> JSONResponse:
    if req.config_updates:
        save_config(req.config_updates)
        download_manager.sync_watcher(
            Path(req.input_dir) if req.input_dir else INPUT_DIR,
            lambda: bool(job_manager.start_batch(req.input_dir, req.output_dir).get("ok")),
        )
    res = job_manager.start_batch(req.input_dir, req.output_dir)
    return JSONResponse(res)


@app.post("/api/stop")
def api_stop() -> Dict[str, Any]:
    job_manager.request_stop()
    return {"ok": True}


@app.get("/api/status")
def api_status() -> Dict[str, Any]:
    return job_manager.get_status()


# --- Link Downloader & Hot-Folder Endpoints ---
@app.post("/api/download_links")
def api_download_links(req: DownloadLinksReq) -> Dict[str, Any]:
    t_dir = Path(req.target_dir) if req.target_dir else INPUT_DIR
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
@app.post("/api/ks/login")
def api_ks_login(req: KsAccountReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    return ks_publisher.open_account_login_window(req.account_name)


@app.post("/api/ks/publish")
def api_ks_publish(req: KsAccountReq) -> Dict[str, Any]:
    if req.config_updates:
        save_config(req.config_updates)
    return ks_publisher.start_publish_batch(account_name=req.account_name)


@app.post("/api/ks/stop")
def api_ks_stop() -> Dict[str, Any]:
    ks_publisher.request_stop()
    return {"ok": True}


@app.get("/api/ks/status")
def api_ks_status() -> Dict[str, Any]:
    return ks_publisher.get_status()


@app.post("/api/shutdown")
def api_shutdown() -> Dict[str, Any]:
    def _exit_soon() -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Timer(0.4, _exit_soon).start()
    return {"ok": True}


if __name__ == "__main__":
    port = int(os.environ.get("KS_FACTORY_PORT", "7865"))
    if os.environ.get("NO_BROWSER") != "1":
        webbrowser.open(f"http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
