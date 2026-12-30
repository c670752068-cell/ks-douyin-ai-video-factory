import csv
import os
import random
import shutil
import subprocess
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from .ai_video_gen import SUPPORTED_AI_VIDEO_MODELS, generate_ai_video_for_unit
from .asr_llm import (
    analyze_and_write_copy_once,
    analyze_video_with_qwen_vl,
    generate_kuaishou_copy,
    parse_product_meta_from_filename,
    sanitize_filename,
    transcribe_local_whisper,
)
from .budget_guard import HardQuotaCircuitError, budget_guard
from .clip_director import ClipDirector, clips_for_video
from .config import INPUT_DIR, TEMP_DIR, load_config, save_config
from .dedup_renderer import render_dedup_video, select_and_order_clips
from .ffmpeg_utils import check_capabilities, detect_scenes, probe_media
from .runtime_log import append_runtime_log
from .file_workflow import (
    SUCCESS_DIR_NAME,
    WORK_META_DIR,
    SingleFolderCommitter,
    list_images,
    list_videos,
    matching_images,
    safe_title,
)
from .preflight import isolated_preflight
from .publish_ledger import publish_ledger
from .tts_subtitles import synthesize_script_and_subtitles

SNAPSHOT_KEYS = (
    "include_subfolders",
    "create_success_folder",
    "process_qty",
    "max_workers",
    "copy_style",
    "platform_preset",
    "project_brief",
    "rename_only_mode",
    "ecommerce_track",
    "publish_niche",
    "batch_mode",
    "variants_per_item",
    "mix_target_sec",
    "ai_video_model",
    "ai_video_duration",
    "ai_video_resolution",
    "ai_video_ratio",
    "ai_video_audio",
    "ai_video_prompt_extend",
    "ai_video_group_images",
    "director_provider",
    "antigravity_model",
    "open_after_complete",
    "move_failed_to_subfolder",
    "keep_product_id_prefix",
    "export_sidecar_txt",
    "export_excel_manifest",
    "enable_local_asr",
)

STYLE_LABELS = {
    "seed_grass": "种草安利风",
    "promo_excited": "高能促销风",
    "pain_point": "痛点实测风",
    "calm_review": "品质好物风",
}

TRACK_LABELS = {
    "general": "通用百货",
    "footwear": "鞋靴穿搭(护底)",
    "beauty": "美妆个护",
    "digital": "数码小家电",
    "kitchen": "厨房居家",
    "clothing": "服装服饰",
}


def format_mode_label(cfg: Dict[str, Any]) -> str:
    style_txt = STYLE_LABELS.get(str(cfg.get("copy_style", "seed_grass")), "种草安利风")
    niche_txt = str(cfg.get("publish_niche") or "").strip()
    track_txt = niche_txt or TRACK_LABELS.get(str(cfg.get("ecommerce_track", "general")), "自动识别品类")
    out_txt = "输出制作成功" if cfg.get("create_success_folder") else "覆盖原文件"
    if cfg.get("batch_mode") == "ai_video_gen":
        mdl = str(cfg.get("ai_video_model") or "happywan")
        mdl_lbl = SUPPORTED_AI_VIDEO_MODELS.get(mdl, {}).get("label", mdl)
        return f"AI生视频·{mdl_lbl}·{track_txt}·{style_txt}·输出制作成功"
    if cfg.get("rename_only_mode"):
        return f"仅重命名·{track_txt}·{out_txt}"
    if cfg.get("batch_mode") == "multi_pool":
        ai_txt = {"qwen": "千问编排·", "antigravity": "反重力编排·"}.get(str(cfg.get("director_provider")), "")
        return f"跨片混剪·{ai_txt}{track_txt}·{style_txt}·输出制作成功"
    if cfg.get("director_provider") == "antigravity":
        return f"二次创作·反重力编排·{track_txt}·{style_txt}·输出制作成功"
    return f"完整重制·{track_txt}·{style_txt}·{out_txt}"


class BatchJobManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.running = False
        self.stop_requested = False
        self.active_work_folder: str = ""
        self.active_mode_label: str = ""
        self.total_tasks = 0
        self.completed_tasks = 0
        self.failed_tasks = 0
        self.stopped_tasks = 0
        self.logs: List[str] = []
        self.results: List[Dict[str, Any]] = []
        self.folder_queue: List[Dict[str, Any]] = []
        self.last_report: Optional[Dict[str, Any]] = None
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        append_runtime_log("做视频", msg)
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 500:
                self.logs = self.logs[-500:]

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            elapsed = 0.0
            if self.started_at:
                end_t = self.finished_at or time.time()
                elapsed = round(end_t - self.started_at, 1)
            return {
                "running": self.running,
                "stop_requested": self.stop_requested,
                "active_work_folder": self.active_work_folder,
                "mode_label": self.active_mode_label,
                "total": self.total_tasks,
                "completed": self.completed_tasks,
                "failed": self.failed_tasks,
                "stopped": self.stopped_tasks,
                "elapsed_sec": elapsed,
                "queue_count": len(self.folder_queue),
                "queue_items": list(self.folder_queue),
                "has_report": self.last_report is not None,
                "logs": list(self.logs[-160:]),
                "results": list(self.results[-120:]),
            }

    def get_last_report(self) -> Dict[str, Any]:
        with self._lock:
            if not self.last_report:
                return {"ok": False, "error": "当前还没有可查看的完成报告，请先执行一次处理任务。"}
            return {"ok": True, "report": self.last_report}

    def request_stop(self) -> None:
        with self._lock:
            if self.running:
                self.stop_requested = True
                q_len = len(self.folder_queue)
            else:
                q_len = 0
        msg = "⏹ 已请求停止：尚未保存的任务不会覆盖原文件"
        if q_len:
            msg += f"（排队中剩余 {q_len} 个文件夹已暂停，点「开始处理」可继续）"
        self.log(msg)

    # ── Multi-Folder Queue Management (发财树 +排队文件夹 / 排队N) ─────────────
    def snapshot_mode(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        return {k: cfg.get(k) for k in SNAPSHOT_KEYS if k in cfg}

    def list_queue(self) -> Dict[str, Any]:
        with self._lock:
            return {"ok": True, "count": len(self.folder_queue), "items": list(self.folder_queue)}

    def enqueue_folder(self, folder_str: str, cfg_override: Optional[Dict[str, Any]] = None, from_clipboard: bool = False) -> Dict[str, Any]:
        try:
            folder = Path(folder_str).expanduser().resolve()
        except OSError as e:
            return {"ok": False, "error": f"路径无效: {e}"}
        if not folder.is_dir():
            return {"ok": False, "error": f"文件夹不存在: {folder}"}

        cfg = load_config()
        if cfg_override:
            cfg.update(cfg_override)

        folder_key = str(folder).casefold()
        with self._lock:
            if self.running and self.active_work_folder and Path(self.active_work_folder).resolve().as_posix().casefold() == folder.as_posix().casefold():
                return {"ok": False, "error": f"该文件夹正在处理中: {folder}"}
            if any(Path(it["folder"]).resolve().as_posix().casefold() == folder.as_posix().casefold() for it in self.folder_queue):
                return {"ok": False, "error": f"该文件夹已在排队列表中: {folder}"}

            snap = self.snapshot_mode(cfg)
            inc_s = bool(snap.get("include_subfolders", True))
            vids = list_videos(folder, include_subfolders=inc_s)
            imgs = list_images(folder, include_subfolders=inc_s, exclude_video_covers=True) if snap.get("batch_mode") == "ai_video_gen" else []
            label = format_mode_label(cfg)
            item = {
                "id": uuid.uuid4().hex[:8],
                "folder": str(folder),
                "mode_snapshot": snap,
                "mode_label": label,
                "video_count": len(vids) + len(imgs),
                "added_at": datetime.now().strftime("%H:%M:%S"),
            }
            self.folder_queue.append(item)
            q_len = len(self.folder_queue)

        clip_tag = "（已从剪贴板自动识别粘贴）" if from_clipboard else ""
        media_desc = f"{len(vids)}个视频/{len(imgs)}张图" if imgs else f"{len(vids)}个视频"
        self.log(f"📋 已加入排队第 {q_len} 个{clip_tag}：【{label} · {media_desc}】{folder}")
        return {"ok": True, "item": item, "count": q_len, "from_clipboard": from_clipboard}

    def remove_queue_item(self, item_id: str) -> Dict[str, Any]:
        with self._lock:
            before = len(self.folder_queue)
            self.folder_queue = [it for it in self.folder_queue if it["id"] != item_id]
            return {"ok": True, "removed": before - len(self.folder_queue), "count": len(self.folder_queue), "items": list(self.folder_queue)}

    def clear_queue(self) -> Dict[str, Any]:
        with self._lock:
            self.folder_queue.clear()
        self.log("📋 已清空排队文件夹列表。")
        return {"ok": True, "count": 0, "items": []}

    # ── Folder Scanning ──────────────────────────────────────────────────────
    def scan_work_folder(
        self,
        work_folder: Path,
        include_subfolders: bool = True,
        batch_mode: str = "single_fission",
        variants_per_item: int = 1,
        process_qty: int = 0,
        group_images: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Path]]:
        raw_videos = list_videos(work_folder, include_subfolders=include_subfolders)
        variants = max(1, int(variants_per_item or 1))
        units: List[Dict[str, Any]] = []

        if batch_mode == "ai_video_gen":
            raw_images = list_images(work_folder, include_subfolders=include_subfolders, exclude_video_covers=True)
            for vp in raw_videos:
                covers = matching_images(vp)
                grp = vp.parent.name if vp.parent.resolve() != work_folder.resolve() else work_folder.name
                for v_idx in range(1, variants + 1):
                    units.append({
                        "mode": "ai_video_gen",
                        "media_kind": "video",
                        "videos": [vp],
                        "images": covers[:2],
                        "primary_video": vp,
                        "group_name": grp,
                        "variant_idx": v_idx,
                    })
            if raw_images:
                if group_images:
                    by_dir: Dict[Path, List[Path]] = {}
                    for ip in raw_images:
                        by_dir.setdefault(ip.parent, []).append(ip)
                    for parent_dir, imgs in by_dir.items():
                        grp = parent_dir.name if parent_dir.resolve() != work_folder.resolve() else work_folder.name
                        for v_idx in range(1, variants + 1):
                            units.append({
                                "mode": "ai_video_gen",
                                "media_kind": "image",
                                "videos": [],
                                "images": imgs[:6],
                                "primary_video": imgs[0],
                                "group_name": grp,
                                "variant_idx": v_idx,
                            })
                else:
                    for ip in raw_images:
                        grp = ip.parent.name if ip.parent.resolve() != work_folder.resolve() else work_folder.name
                        for v_idx in range(1, variants + 1):
                            units.append({
                                "mode": "ai_video_gen",
                                "media_kind": "image",
                                "videos": [],
                                "images": [ip],
                                "primary_video": ip,
                                "group_name": grp,
                                "variant_idx": v_idx,
                            })
            qty = max(0, int(process_qty or 0))
            if qty > 0:
                units = units[:qty]
            return units, raw_videos

        if not raw_videos:
            return [], []

        if batch_mode == "multi_pool":
            by_dir: Dict[Path, List[Path]] = {}
            for vp in raw_videos:
                by_dir.setdefault(vp.parent, []).append(vp)
            for parent_dir, vids in by_dir.items():
                grp = parent_dir.name if parent_dir.resolve() != work_folder.resolve() else work_folder.name
                for v_idx in range(1, variants + 1):
                    units.append({
                        "mode": "multi_pool",
                        "videos": vids,
                        "primary_video": vids[0],
                        "group_name": grp,
                        "variant_idx": v_idx,
                    })
        else:
            for vp in raw_videos:
                grp = vp.parent.name if vp.parent.resolve() != work_folder.resolve() else None
                for v_idx in range(1, variants + 1):
                    units.append({
                        "mode": "single_fission",
                        "videos": [vp],
                        "primary_video": vp,
                        "group_name": grp,
                        "variant_idx": v_idx,
                    })

        qty = max(0, int(process_qty or 0))
        if qty > 0:
            units = units[:qty]
        return units, raw_videos

    # ── Batch Execution & Auto-Queue Chaining ────────────────────────────────
    def start_batch(self, work_folder_str: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self.running:
                return {"ok": False, "error": "当前已有任务正在运行中。"}

            cfg = load_config()
            initial_folder = Path(work_folder_str or cfg.get("work_folder") or str(INPUT_DIR)).expanduser()
            initial_snap: Optional[Dict[str, Any]] = None

            # Follow 发财树 logic: if current folder has 0 media and queue has folders, jump directly to queue!
            inc_sub = bool(cfg.get("include_subfolders", True))
            cur_vids = list_videos(initial_folder, include_subfolders=inc_sub) if initial_folder.is_dir() else []
            cur_imgs = list_images(initial_folder, include_subfolders=inc_sub, exclude_video_covers=True) if (initial_folder.is_dir() and cfg.get("batch_mode") == "ai_video_gen") else []
            if not cur_vids and not cur_imgs and self.folder_queue:
                popped = self.folder_queue.pop(0)
                initial_folder = Path(popped["folder"])
                initial_snap = popped.get("mode_snapshot")
                save_config({"work_folder": str(initial_folder), **(initial_snap or {})})
            elif not initial_folder.is_dir():
                return {"ok": False, "error": f"请选择有效的工作文件夹（不存在: {initial_folder}）"}

            self.running = True
            self.stop_requested = False
            self.completed_tasks = 0
            self.failed_tasks = 0
            self.stopped_tasks = 0
            self.total_tasks = 0
            self.results = []
            self.started_at = time.time()
            self.finished_at = None
            self.active_work_folder = str(initial_folder.resolve())
            budget_guard.reset_circuit()

        t = threading.Thread(
            target=self._run_queue_worker,
            args=(initial_folder.resolve(), initial_snap),
            daemon=True,
        )
        t.start()
        return {"ok": True, "work_folder": str(initial_folder.resolve())}

    def _pop_next_valid_queued_folder(self) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
        with self._lock:
            while self.folder_queue:
                nxt = self.folder_queue.pop(0)
                p = Path(nxt["folder"])
                snap = nxt.get("mode_snapshot") or {}
                if not p.is_dir():
                    self.log(f"📋 排队的文件夹已不存在，自动跳过: {p}")
                    continue
                inc_s = bool(snap.get("include_subfolders", True))
                vids = list_videos(p, include_subfolders=inc_s)
                imgs = list_images(p, include_subfolders=inc_s, exclude_video_covers=True) if snap.get("batch_mode") == "ai_video_gen" else []
                if not vids and not imgs:
                    self.log(f"📋 排队的文件夹内没有可处理素材，自动跳过: {p}")
                    continue
                return p.resolve(), snap
        return None, None

    def _run_queue_worker(self, first_folder: Path, first_snap: Optional[Dict[str, Any]]) -> None:
        run_started_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        folder_reports: List[Dict[str, Any]] = []
        all_finished_records: List[Dict[str, Any]] = []

        cur_folder: Optional[Path] = first_folder
        cur_snap: Optional[Dict[str, Any]] = first_snap

        try:
            while cur_folder is not None:
                cfg = load_config()
                if cur_snap:
                    cfg.update(cur_snap)
                    cfg["work_folder"] = str(cur_folder)
                    save_config({"work_folder": str(cur_folder), **cur_snap})
                else:
                    cfg["work_folder"] = str(cur_folder)
                    save_config({"work_folder": str(cur_folder)})

                mode_lbl = format_mode_label(cfg)
                with self._lock:
                    self.active_work_folder = str(cur_folder)
                    self.active_mode_label = mode_lbl

                f_rep, f_recs = self._process_single_folder(cur_folder, cfg, mode_lbl)
                folder_reports.append(f_rep)
                all_finished_records.extend(f_recs)

                if self.stop_requested:
                    with self._lock:
                        rem = len(self.folder_queue)
                    if rem > 0:
                        self.log(f"📋 已按请求停止，排队里还有 {rem} 个文件夹未执行，点击「开始处理」可接着做。")
                    break

                nxt_folder, nxt_snap = self._pop_next_valid_queued_folder()
                if nxt_folder is not None:
                    with self._lock:
                        rem = len(self.folder_queue)
                    tail = f"（后面还有 {rem} 个排队文件夹）" if rem else "（这是队列最后一个文件夹）"
                    self.log(f"📋 排队自动接力：开始处理下一个文件夹 {nxt_folder} {tail}")
                cur_folder, cur_snap = nxt_folder, nxt_snap

            elapsed = round(time.time() - (self.started_at or time.time()), 1)
            report_obj = {
                "started_at": run_started_str,
                "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_sec": elapsed,
                "folders_processed": len(folder_reports),
                "total": self.total_tasks,
                "completed": self.completed_tasks,
                "failed": self.failed_tasks,
                "stopped": self.stopped_tasks,
                "qwen_model": load_config().get("qwen_vl_model", "qwen3.8-flash"),
                "folder_reports": folder_reports,
            }
            with self._lock:
                self.last_report = report_obj

            # Auto-publish chaining to Kuaishou / Taobao Guanghe if enabled
            final_cfg = load_config()
            if all_finished_records and final_cfg.get("auto_publish_after_remix", False) and not self.stop_requested:
                from .ks_publisher import ks_publisher
                self.log("🚀 已开启【完成后自动发布快手】，正在唤起快手上传挂车队列...")
                ks_publisher.start_publish_batch(
                    records=all_finished_records,
                    account_name=final_cfg.get("ks_default_account"),
                )
            if all_finished_records and final_cfg.get("auto_publish_tb_after_remix", False) and not self.stop_requested:
                from .tb_publisher import tb_publisher
                self.log("🛍️ 已开启【完成后自动发布淘宝光合】，正在唤起淘宝光合上传挂品队列...")
                tb_publisher.start_publish_batch(
                    records=all_finished_records,
                    account_name=final_cfg.get("tb_default_account"),
                )
            if all_finished_records and final_cfg.get("auto_publish_dy_after_remix", False) and not self.stop_requested:
                from .dy_publisher import dy_publisher
                self.log("🎵 已开启【完成后自动发布抖音】，正在唤起抖音上传挂车队列...")
                dy_publisher.start_publish_batch(
                    records=all_finished_records,
                    account_name=final_cfg.get("dy_default_account"),
                )
            if all_finished_records and final_cfg.get("auto_publish_jd_after_remix", False) and not self.stop_requested:
                from .jd_publisher import jd_publisher
                self.log("🐶 已开启【完成后自动发布京东】，正在唤起京东上传挂品队列...")
                jd_publisher.start_publish_batch(
                    records=all_finished_records,
                    account_name=final_cfg.get("jd_default_account"),
                )
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()

    def _process_single_folder(
        self,
        work_folder: Path,
        cfg: Dict[str, Any],
        mode_lbl: str,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        folder_t0 = time.time()
        inc_sub = bool(cfg.get("include_subfolders", True))
        batch_mode = str(cfg.get("batch_mode", "single_fission"))
        variants = max(1, int(cfg.get("variants_per_item", 1)))
        qty = max(0, int(cfg.get("process_qty", 0)))

        # In multi_pool, ai_video_gen, or multi-variant fission mode, force create_success_folder=True to protect originals
        create_succ = bool(cfg.get("create_success_folder", False))
        # 反重力编排的二次创作也不覆盖原视频
        single_directed = batch_mode not in ("multi_pool", "ai_video_gen") and cfg.get("director_provider") == "antigravity" and not cfg.get("rename_only_mode")
        if batch_mode in ("multi_pool", "ai_video_gen") or variants > 1 or single_directed:
            create_succ = True

        units, raw_videos = self.scan_work_folder(
            work_folder=work_folder,
            include_subfolders=inc_sub,
            batch_mode=batch_mode,
            variants_per_item=variants,
            process_qty=qty,
            group_images=bool(cfg.get("ai_video_group_images", True)),
        )

        if not units:
            self.log(f"⚠️ 工作文件夹 [{work_folder}] 中未找到可处理的{'图片或视频' if batch_mode == 'ai_video_gen' else '视频'}素材。")
            return {
                "folder": str(work_folder),
                "mode_label": mode_lbl,
                "total": 0,
                "completed": 0,
                "failed": 0,
                "stopped": 0,
                "items": [],
            }, []

        with self._lock:
            self.total_tasks += len(units)

        involved_folders = len({u["primary_video"].parent for u in units})
        out_rule_desc = "保留原文件，输出到「制作成功」子文件夹" if create_succ else "成功后直接覆盖原视频并同步改同名封面（不留备份）"
        self.log(
            f"🚀 开始处理 {len(units)} 个视频任务"
            + (f"（分布在 {involved_folders} 个文件夹）" if involved_folders > 1 else "")
            + f" | {mode_lbl} | {out_rule_desc}"
        )
        if not cfg.get("rename_only_mode") and cfg.get("burn_subtitles", True) and not check_capabilities()["libass"]:
            self.log("⚠️ 这台电脑的 ffmpeg 不带字幕组件（libass），做出来的视频会没有字幕，请换成完整版 ffmpeg（gyan.dev 的 full 或 essentials 版）")

        committer = SingleFolderCommitter(
            root=work_folder,
            files=[u["primary_video"] for u in units],
            create_success_folder=create_succ,
        )

        batch_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        scene_cache: Dict[Path, List[Tuple[float, float]]] = {}
        analysis_cache: Dict[str, Tuple[Dict[str, str], Dict[str, Any], str, float]] = {}
        cache_lock = threading.Lock()

        rename_only = bool(cfg.get("rename_only_mode", False))
        keep_pid = bool(cfg.get("keep_product_id_prefix", True))
        export_txt = bool(cfg.get("export_sidecar_txt", False))
        move_failed = bool(cfg.get("move_failed_to_subfolder", False))

        folder_done = 0
        folder_failed = 0
        folder_stopped = 0
        item_reports: List[Dict[str, Any]] = []
        ordered_records: List[Dict[str, Any]] = []
        item_lock = threading.Lock()

        # AI 剪辑导演：混剪时每个商品文件夹共用一份编排；单条视频二次创作（反重力）时每条视频一份
        directors: Dict[Path, ClipDirector] = {}
        director_lock = threading.Lock()
        director_ready = {
            "qwen": bool((cfg.get("dashscope_api_key") or "").strip()),
            "antigravity": True,
        }.get(str(cfg.get("director_provider") or "off"), False)
        use_director = single_directed or (batch_mode == "multi_pool" and not rename_only and director_ready)

        def director_key(unit: Dict[str, Any]) -> Path:
            return unit["primary_video"].parent if unit["mode"] == "multi_pool" else unit["primary_video"]

        def get_director(unit: Dict[str, Any], clip_pool: List[Tuple[Path, float, float]], product: str, target_sec: float) -> ClipDirector:
            key = director_key(unit)
            with director_lock:
                if key not in directors:
                    directors[key] = ClipDirector(
                        clip_pool=clip_pool,
                        product=product,
                        total_videos=sum(1 for u in units if director_key(u) == key),
                        target_sec=target_sec,
                        work_dir=TEMP_DIR / f"director_{batch_stamp}_{uuid.uuid4().hex[:6]}",
                        cfg=cfg,
                        log=self.log,
                        work_folder=work_folder,
                    )
                return directors[key]

        def prepare_context(videos: List[Path], group_name: Optional[str], work_tmp: Path) -> Tuple[List[Tuple[Path, float, float]], Dict[str, str], Dict[str, Any], str, float]:
            cache_key = "|".join(str(v) for v in videos[:15]) + f"::{group_name or ''}::ro={rename_only}"
            with cache_lock:
                cached = analysis_cache.get(cache_key)

            clip_pool: List[Tuple[Path, float, float]] = []
            avg_dur = 15.0
            if not rename_only:
                sampled = videos if len(videos) <= 25 else random.sample(videos, 25)
                durations: List[float] = []
                for vp in sampled:
                    with cache_lock:
                        segs = scene_cache.get(vp)
                    if segs is None:
                        segs = detect_scenes(vp)
                        with cache_lock:
                            scene_cache[vp] = segs
                    for s, e in segs:
                        clip_pool.append((vp, s, e))
                    durations.append(probe_media(vp)["duration"])
                avg_dur = sum(durations) / max(1, len(durations))
            else:
                avg_dur = probe_media(videos[0])["duration"]

            target_sec = max(6.8, min(42.0, avg_dur * 0.90))
            if cached is not None:
                p_meta, layout_info, orig_txt, c_dur = cached
                return clip_pool, p_meta, layout_info, orig_txt, c_dur

            rep_video = videos[0]
            p_meta = parse_product_meta_from_filename(rep_video, group_name)
            layout_info: Dict[str, Any] = {
                "summary": "",
                "has_old_subtitle": True,
                "old_subtitle_y_pct": 0.78,
                "product_at_bottom": cfg.get("ecommerce_track") == "footwear",
                "vl_model_used": "",
            }
            orig_txt = ""

            dashscope_key = (cfg.get("dashscope_api_key") or "").strip()
            if cfg.get("enable_qwen_vl", True) and dashscope_key:
                try:
                    layout_info = analyze_video_with_qwen_vl(
                        rep_video,
                        work_tmp / "vl_probe",
                        dashscope_key,
                        cfg,
                    )
                except Exception as e:
                    self.log(f"⚠️ 千问视觉分析跳过 ({rep_video.name[:20]}: {str(e)[:60]})")

            if not rename_only and cfg.get("enable_local_asr", False):
                try:
                    orig_txt = transcribe_local_whisper(rep_video, work_tmp / "asr_probe", cfg.get("asr_model_size", "base"))
                except Exception:
                    orig_txt = ""

            with cache_lock:
                analysis_cache[cache_key] = (p_meta, layout_info, orig_txt, target_sec)
            return clip_pool, p_meta, layout_info, orig_txt, target_sec

        def process_unit(task_index: int, unit: Dict[str, Any]) -> None:
            nonlocal folder_done, folder_failed, folder_stopped
            src_video: Path = unit["primary_video"]

            if self.stop_requested:
                with self._lock:
                    self.stopped_tasks += 1
                with item_lock:
                    folder_stopped += 1
                    item_reports.append({
                        "source": src_video.name,
                        "status": "stopped",
                        "target": "",
                        "reason": "用户手动停止，原文件未改动",
                    })
                return

            rng = random.Random(int(time.time() * 1000) ^ (task_index * 7919))
            job_tmp = TEMP_DIR / f"jb_{batch_stamp}_{task_index:04d}_{uuid.uuid4().hex[:6]}"
            job_tmp.mkdir(parents=True, exist_ok=True)

            try:
                videos: List[Path] = unit["videos"]
                group_name: Optional[str] = unit["group_name"]
                creative_id = f"c_{batch_stamp}_{task_index:04d}_{uuid.uuid4().hex[:6]}"

                # ── 3.3V HappyWan / Wan 3.0 AI 视频生成分支（自动识别图片或参考视频） ──
                if unit["mode"] == "ai_video_gen":
                    unit_images: List[Path] = unit.get("images") or []
                    staged_mp4 = job_tmp / "ai_gen_output.mp4"
                    gen_res = generate_ai_video_for_unit(
                        images=unit_images,
                        videos=videos,
                        primary_media=src_video,
                        group_name=group_name,
                        work_dir=job_tmp,
                        staged_mp4=staged_mp4,
                        cfg=cfg,
                        work_folder=work_folder,
                        variant_idx=int(unit.get("variant_idx") or 1),
                        stop_check=lambda: self.stop_requested,
                        log=self.log,
                    )
                    if self.stop_requested:
                        raise InterruptedError("用户请求停止")

                    p_meta = gen_res["product_meta"]
                    tmpl = (cfg.get("filename_template") or "{title}").strip()
                    if tmpl == "{title}":
                        if keep_pid and p_meta.get("product_id"):
                            desired_title = f"{p_meta['product_id']}_{gen_res['title']}"
                        else:
                            desired_title = gen_res["title"]
                    else:
                        desired_title = tmpl.format(
                            index=f"{task_index:04d}",
                            product=p_meta["product_prefix"],
                            title=gen_res["title"],
                            orig_name=sanitize_filename(src_video.stem, 24),
                        )
                    desired_title = safe_title(desired_title, max_len=74)
                    tags_str = " ".join(gen_res["hashtags"])
                    full_caption = f"{gen_res['title']} {tags_str}".strip()

                    commit_info = committer.commit_rendered_video(
                        source_video=src_video,
                        staged_mp4=staged_mp4,
                        desired_title=desired_title,
                        sidecar_caption=full_caption,
                        export_txt=export_txt,
                        enable_smart_cover=True,
                        rebuild_cover_from_video=True,
                        cover_add_title_banner=bool(cfg.get("cover_add_title_banner", False)),
                    )
                    out_path_str = commit_info["output_path"]
                    cov_note = f" + 同步封面×{commit_info['cover_count']}" if int(commit_info.get("cover_count", "0")) > 0 else ""
                    rec = {
                        "index": task_index,
                        "creative_id": creative_id,
                        "source_name": src_video.name,
                        "product": p_meta["product_prefix"],
                        "product_kw": p_meta.get("product_id") or p_meta.get("product_name", ""),
                        "mode": "ai_video_gen",
                        "filename": commit_info["filename"],
                        "output_path": out_path_str,
                        "rel_url": f"/api/media?path={quote(out_path_str)}",
                        "title": gen_res["title"],
                        "hashtags": tags_str,
                        "full_caption": full_caption,
                        "script": gen_res["prompt"],
                        "duration": gen_res["duration"],
                        "angle_deg": 0.0,
                        "encoder": f"{gen_res['model']}({gen_res['resolution']})",
                        "clips_used": len(unit_images) + len(videos),
                        "llm_used": gen_res["llm_used"],
                        "prompt_profile": gen_res.get("prompt_profile_label", "通用百货"),
                        "project_brief_source": gen_res.get("project_brief_source", ""),
                        "platform_preset_label": gen_res.get("media_kind", ""),
                    }
                    try:
                        ks_acc = str(cfg.get("ks_default_account") or "默认快手号1")
                        tb_acc = str(cfg.get("tb_default_account") or "默认淘宝逛逛号1")
                        publish_ledger.enqueue_if_new("kuaishou", ks_acc, out_path_str, rec["title"], full_caption, rec["product_kw"], creative_id)
                        publish_ledger.enqueue_if_new("taobao", tb_acc, out_path_str, rec["title"], full_caption, rec["product_kw"], creative_id)
                    except Exception:
                        pass

                    with self._lock:
                        self.completed_tasks += 1
                        self.results.append(rec)
                        cur_done = self.completed_tasks
                        cur_tot = self.total_tasks

                    with item_lock:
                        folder_done += 1
                        ordered_records.append(rec)
                        item_reports.append({
                            "source": f"[{gen_res['media_kind']}] {src_video.name}",
                            "status": "ok",
                            "target": commit_info["filename"],
                            "reason": f"{gen_res['duration']}s · {gen_res['model']} {gen_res['resolution']}{cov_note}",
                        })
                    self.log(f"✅ [{cur_done}/{cur_tot}] [{gen_res['media_kind']}] {src_video.name[:22]} → {commit_info['filename']} ({gen_res['model']} {gen_res['resolution']}){cov_note}")
                    return

                # 2.1V P0-04: Pre-AI Media Preflight (¥0 AI cost for NO_MAIN_VIDEO / CORRUPT_FRAME / TRUNCATED!)
                pf = isolated_preflight(src_video, timeout=45.0, minimum=2.0)
                if pf.get("status") == "QUARANTINE":
                    raise RuntimeError(f"预检拦截({pf.get('reason', 'BAD_MEDIA')})：源视频无有效视频流或损坏，已跳过以节省AI费用")

                # Prepare clips & basic metadata
                clip_pool: List[Tuple[Path, float, float]] = []
                if not rename_only:
                    sampled = videos if len(videos) <= 25 else random.sample(videos, 25)
                    durations: List[float] = []
                    for vp in sampled:
                        with cache_lock:
                            segs = scene_cache.get(vp)
                        if segs is None:
                            segs = detect_scenes(vp)
                            with cache_lock:
                                scene_cache[vp] = segs
                        for s, e in segs:
                            clip_pool.append((vp, s, e))
                        durations.append(probe_media(vp)["duration"])
                    avg_dur = sum(durations) / max(1, len(durations))
                else:
                    avg_dur = float(pf.get("seconds") or probe_media(src_video)["duration"])

                target_sec = max(6.8, min(42.0, avg_dur * 0.90))
                want_sec = float(cfg.get("mix_target_sec") or 0)
                if (unit["mode"] == "multi_pool" or use_director) and clip_pool and want_sec > 0:
                    # 素材总长不够时按素材来，不硬凑
                    target_sec = max(6.8, min(42.0, want_sec, sum(e - s for _, s, e in clip_pool) * 0.90))
                p_meta = parse_product_meta_from_filename(src_video, group_name)
                orig_txt = ""
                if not rename_only and cfg.get("enable_local_asr", False) and pf.get("has_audio_stream", True):
                    try:
                        orig_txt = transcribe_local_whisper(src_video, job_tmp / "asr_probe", cfg.get("asr_model_size", "base"))
                    except Exception:
                        orig_txt = ""

                if self.stop_requested:
                    raise InterruptedError("用户请求停止")

                directed: Optional[Dict[str, Any]] = None
                if use_director:
                    director = get_director(unit, clip_pool, group_name or p_meta["product_name"], target_sec)
                    directed, plan = director.get(unit["variant_idx"] - 1)
                    layout_info = {
                        "summary": "",
                        "has_old_subtitle": plan["has_old_subtitle"],
                        "old_subtitle_y_pct": 0.78,
                        "product_at_bottom": False,
                        "vl_model_used": director.used_model,
                    }
                    copy_data = {
                        "title": directed["title"],
                        "hashtags": directed["hashtags"] or [f"#{p_meta['product_name']}"],
                        "script_lines": [ln["text"] for ln in directed["lines"]],
                        "llm_used": f"{director.used_model}(AI 编排)",
                    }
                else:
                    # 2.1V P0-06: Single-call merged Vision + Copywriting with micro-yuan budget & circuit breaker!
                    layout_info, copy_data = analyze_and_write_copy_once(
                        video_path=src_video,
                        work_dir=job_tmp,
                        product_meta=p_meta,
                        orig_transcript=orig_txt,
                        target_sec=target_sec,
                        cfg=cfg,
                        creative_id=creative_id,
                        variant_idx=task_index,
                        rng=rng,
                        work_folder=work_folder,
                    )

                if self.stop_requested:
                    raise InterruptedError("用户请求停止")

                # Build clean output title (preserving numeric product_id prefix if present & enabled)
                tmpl = (cfg.get("filename_template") or "{title}").strip()
                if tmpl == "{title}":
                    if keep_pid and p_meta.get("product_id"):
                        desired_title = f"{p_meta['product_id']}_{copy_data['title']}"
                    else:
                        desired_title = copy_data["title"]
                else:
                    desired_title = tmpl.format(
                        index=f"{task_index:04d}",
                        product=p_meta["product_prefix"],
                        title=copy_data["title"],
                        orig_name=sanitize_filename(src_video.stem, 24),
                    )
                desired_title = safe_title(desired_title, max_len=74)
                tags_str = " ".join(copy_data["hashtags"])
                full_caption = f"{copy_data['title']} {tags_str}".strip()

                if rename_only:
                    commit_info = committer.commit_rename_only(
                        source_video=src_video,
                        desired_title=desired_title,
                        sidecar_caption=full_caption,
                        export_txt=export_txt,
                    )
                    render_stats = {
                        "duration": round(probe_media(Path(commit_info["output_path"]))["duration"], 2),
                        "angle_deg": 0.0,
                        "encoder": "copy(仅改名)",
                        "clips_used": 1,
                    }
                else:
                    margin_v_override = None
                    if cfg.get("enable_smart_layout", True) and (layout_info.get("product_at_bottom") or cfg.get("ecommerce_track") == "footwear"):
                        out_h = int(cfg.get("target_height", 1920))
                        old_y = float(layout_info.get("old_subtitle_y_pct", 0.78))
                        mapped_y = int(out_h * min(0.90, old_y / 0.95))
                        margin_v_override = max(200, min(750, out_h - mapped_y - 32))

                    voice_wav, voice_dur, ass_path = synthesize_script_and_subtitles(
                        script_lines=copy_data["script_lines"],
                        work_dir=job_tmp,
                        cfg=cfg,
                        rng=rng,
                        margin_v_override=margin_v_override,
                        source_video_for_clone=src_video,
                        preferred_personas=copy_data.get("recommended_personas"),
                    )

                    if self.stop_requested:
                        raise InterruptedError("用户请求停止")

                    render_cfg = cfg
                    if directed is not None:
                        chosen_clips = clips_for_video(directed, plan, director.shots, voice_dur + 0.35)
                        # AI 编排靠真实镜头做出不同视频，画面保持原样：不旋转、不加噪点、不翻转、不偏色
                        render_cfg = dict(
                            cfg, rotate_min_deg=0, rotate_max_deg=0, noise_strength=0, color_jitter_strength=0,
                            allow_horizontal_flip=False, platform_preset="kuaishou",
                        )
                        if not plan["has_old_subtitle"]:
                            render_cfg.update(crop_bottom_pct=0.0, enable_bottom_blur_shield=False)
                    else:
                        chosen_clips = select_and_order_clips(
                            clip_pool=clip_pool,
                            target_duration=voice_dur + 0.35,
                            shuffle_scenes=bool(cfg.get("shuffle_scenes", True)),
                            cross_video_priority=(unit["mode"] == "multi_pool"),
                            rng=rng,
                        )

                    staged_mp4 = job_tmp / "staged_output.mp4"
                    render_stats = render_dedup_video(
                        selected_clips=chosen_clips,
                        voice_audio_path=voice_wav,
                        voice_duration=voice_dur,
                        ass_subtitle_path=ass_path,
                        output_mp4_path=staged_mp4,
                        work_dir=job_tmp,
                        cfg=render_cfg,
                        rng=rng,
                        layout_info=layout_info,
                    )

                    if self.stop_requested:
                        raise InterruptedError("用户请求停止")

                    commit_info = committer.commit_rendered_video(
                        source_video=src_video,
                        staged_mp4=staged_mp4,
                        desired_title=desired_title,
                        sidecar_caption=full_caption,
                        export_txt=export_txt,
                        enable_smart_cover=bool(cfg.get("enable_smart_cover", True)),
                        rebuild_cover_from_video=bool(cfg.get("rebuild_cover_from_video", False)),
                        cover_add_title_banner=bool(cfg.get("cover_add_title_banner", False)),
                    )

                out_path_str = commit_info["output_path"]
                cov_note = f" + 同步封面×{commit_info['cover_count']}" if int(commit_info.get("cover_count", "0")) > 0 else ""

                rec = {
                    "index": task_index,
                    "creative_id": creative_id,
                    "source_name": src_video.name,
                    "product": p_meta["product_prefix"],
                    "product_kw": p_meta.get("product_id") or p_meta.get("product_name", ""),
                    "mode": "rename_only" if rename_only else unit["mode"],
                    "filename": commit_info["filename"],
                    "output_path": out_path_str,
                    "rel_url": f"/api/media?path={quote(out_path_str)}",
                    "title": copy_data["title"],
                    "hashtags": tags_str,
                    "full_caption": full_caption,
                    "script": " | ".join(copy_data["script_lines"]),
                    "duration": render_stats["duration"],
                    "angle_deg": render_stats["angle_deg"],
                    "encoder": render_stats["encoder"],
                    "clips_used": render_stats["clips_used"],
                    "llm_used": copy_data["llm_used"],
                    "prompt_profile": copy_data.get("prompt_profile_label", "通用百货"),
                    "project_brief_source": copy_data.get("project_brief_source", ""),
                    "platform_preset_label": copy_data.get("platform_preset_label", ""),
                }

                # 2.1V P0-02: Persist into SQLite publish ledger immediately (never truncated by results[-120:]!)
                try:
                    ks_acc = str(cfg.get("ks_default_account") or "默认快手号1")
                    tb_acc = str(cfg.get("tb_default_account") or "默认淘宝逛逛号1")
                    publish_ledger.enqueue_if_new("kuaishou", ks_acc, out_path_str, rec["title"], full_caption, rec["product_kw"], creative_id)
                    publish_ledger.enqueue_if_new("taobao", tb_acc, out_path_str, rec["title"], full_caption, rec["product_kw"], creative_id)
                except Exception:
                    pass

                with self._lock:
                    self.completed_tasks += 1
                    self.results.append(rec)
                    cur_done = self.completed_tasks
                    cur_tot = self.total_tasks

                with item_lock:
                    folder_done += 1
                    ordered_records.append(rec)
                    item_reports.append({
                        "source": src_video.name,
                        "status": "ok",
                        "target": commit_info["filename"],
                        "reason": f"{render_stats['duration']}s · {render_stats['encoder']}{cov_note}",
                    })

                prof_note = f" · 提示词:{copy_data.get('prompt_profile_label')}" if copy_data.get("prompt_profile_label") else ""
                brief_note = f" · 要点:{copy_data.get('project_brief_source')}" if copy_data.get("project_brief_source") else ""
                self.log(f"✅ [{cur_done}/{cur_tot}] {src_video.name[:22]} → {commit_info['filename']}{cov_note}{prof_note}{brief_note}")

            except HardQuotaCircuitError as q_err:
                with self._lock:
                    self.failed_tasks += 1
                    self.stop_requested = True
                with item_lock:
                    folder_failed += 1
                    item_reports.append({
                        "source": src_video.name,
                        "status": "failed",
                        "target": "",
                        "reason": str(q_err)[:180],
                    })
                self.log(f"🛑 熔断停止 [{src_video.name}]: {str(q_err)[:160]}（剩余任务已自动暂停，避免无效扣费）")
            except InterruptedError:
                with self._lock:
                    self.stopped_tasks += 1
                with item_lock:
                    folder_stopped += 1
                    item_reports.append({
                        "source": src_video.name,
                        "status": "stopped",
                        "target": "",
                        "reason": "用户手动停止，原文件未改动",
                    })
                self.log(f"⏹ 已停止：{src_video.name}（原文件未改动）")
            except Exception as exc:
                if self.stop_requested:
                    with self._lock:
                        self.stopped_tasks += 1
                    with item_lock:
                        folder_stopped += 1
                        item_reports.append({
                            "source": src_video.name,
                            "status": "stopped",
                            "target": "",
                            "reason": "用户手动停止，原文件未改动",
                        })
                    self.log(f"⏹ 已停止：{src_video.name}（原文件未改动）")
                else:
                    with self._lock:
                        self.failed_tasks += 1
                    moved_path = None
                    try:
                        moved_path = committer.handle_failed(
                            # 混剪和 AI 生视频素材都不要挪走原文件
                            src_video, move_to_failed_dir=move_failed and unit["mode"] not in ("multi_pool", "ai_video_gen") and not use_director
                        )
                    except Exception:
                        pass
                    move_tip = f"（已移入 制作失败/{moved_path.name}）" if moved_path else "（原视频和同名封面保持原位不动）"
                    with item_lock:
                        folder_failed += 1
                        item_reports.append({
                            "source": src_video.name,
                            "status": "failed",
                            "target": str(moved_path) if moved_path else "",
                            "reason": str(exc)[:180],
                        })
                    self.log(f"❌ 失败 {src_video.name}: {str(exc)[:140]} {move_tip}")
                    traceback.print_exc()
            finally:
                shutil.rmtree(job_tmp, ignore_errors=True)

        workers = max(1, min(12, int(cfg.get("max_workers", 2))))
        if batch_mode == "ai_video_gen":
            workers = min(workers, 3)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(process_unit, idx + 1, u) for idx, u in enumerate(units)]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    pass

        for d in directors.values():
            shutil.rmtree(d.work_dir, ignore_errors=True)

        ordered_records.sort(key=lambda x: x["index"])
        if ordered_records:
            # Save lightweight product keyword index so Kuaishou 1-click auto-match knows exact product per video
            try:
                import json as _json
                idx_dir = committer.primary_output_dir
                idx_path = idx_dir / ".product_index.json"
                existing_idx: Dict[str, str] = {}
                if idx_path.is_file():
                    try:
                        existing_idx = _json.loads(idx_path.read_text(encoding="utf-8"))
                    except Exception:
                        existing_idx = {}
                for r in ordered_records:
                    kw = str(r.get("product_kw") or r.get("product") or "").strip()
                    if kw:
                        existing_idx[r["filename"]] = kw
                idx_path.write_text(_json.dumps(existing_idx, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        niche = str(cfg.get("publish_niche") or "").strip()
        if ordered_records and niche:
            # 记下本批成片属于哪个赛道，发布时只发给同赛道账号
            try:
                from .account_profile import write_niche_index
                by_dir: Dict[str, List[str]] = {}
                for r in ordered_records:
                    op = Path(str(r.get("output_path") or ""))
                    if op.name:
                        by_dir.setdefault(str(op.parent), []).append(op.name)
                for d, names in by_dir.items():
                    write_niche_index(Path(d), names, niche)
                self.log(f"🏷️ 本批 {len(ordered_records)} 条成片已标记赛道【{niche}】，发布时只会发到【{niche}】赛道的账号")
            except Exception as e:
                self.log(f"⚠️ 写入赛道标记失败: {str(e)[:120]}")
        if ordered_records and cfg.get("export_excel_manifest", False):
            manifest_dir = committer.primary_output_dir if create_succ else (work_folder / WORK_META_DIR)
            manifest_dir.mkdir(parents=True, exist_ok=True)
            self._write_manifests(manifest_dir, ordered_records)
            self.log(f"📄 已导出发布清单: {manifest_dir / 'publish_manifest.xlsx'}")

        self.log(
            f"🎉 本文件夹结束 [{work_folder.name}]：成功 {folder_done} · 失败 {folder_failed} · 停止 {folder_stopped} / 共 {len(units)}"
        )

        if folder_done > 0 and cfg.get("open_after_complete", False) and not self.stop_requested:
            try:
                if os.name == "nt":
                    subprocess.Popen(["explorer.exe", str(committer.primary_output_dir)])
            except Exception:
                pass

        return {
            "folder": str(work_folder),
            "mode_label": mode_lbl,
            "elapsed_sec": round(time.time() - folder_t0, 1),
            "total": len(units),
            "completed": folder_done,
            "failed": folder_failed,
            "stopped": folder_stopped,
            "output_dir": str(committer.primary_output_dir),
            "items": item_reports,
        }, ordered_records

    def _write_manifests(self, target_dir: Path, records: List[Dict[str, Any]]) -> None:
        headers = ["序号", "原文件名", "商品标识", "模式", "新视频文件名", "视频完整路径", "快手标题", "话题标签", "完整发布标题", "时长(秒)", "口播文案"]
        csv_path = target_dir / "publish_manifest.csv"
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for r in records:
                writer.writerow([
                    r["index"], r.get("source_name", ""), r["product"], r["mode"], r["filename"], r["output_path"],
                    r["title"], r["hashtags"], r["full_caption"], r["duration"], r["script"],
                ])
        try:
            from openpyxl import Workbook
            wb = Workbook()
            ws = wb.active
            ws.title = "快手抖音发布清单"
            ws.append(headers)
            for r in records:
                ws.append([
                    r["index"], r.get("source_name", ""), r["product"], r["mode"], r["filename"], r["output_path"],
                    r["title"], r["hashtags"], r["full_caption"], r["duration"], r["script"],
                ])
            wb.save(str(target_dir / "publish_manifest.xlsx"))
        except Exception:
            pass


job_manager = BatchJobManager()
