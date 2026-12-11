import csv
import random
import shutil
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .asr_llm import (
    analyze_video_with_qwen_vl,
    generate_kuaishou_copy,
    parse_product_meta_from_filename,
    sanitize_filename,
    transcribe_local_whisper,
)
from .config import INPUT_DIR, OUTPUT_DIR, TEMP_DIR, load_config
from .dedup_renderer import render_dedup_video, select_and_order_clips
from .ffmpeg_utils import detect_scenes, probe_media
from .tts_subtitles import synthesize_script_and_subtitles

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


class BatchJobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.stop_requested = False
        self.total_tasks = 0
        self.completed_tasks = 0
        self.failed_tasks = 0
        self.current_batch_dir: Optional[Path] = None
        self.logs: List[str] = []
        self.results: List[Dict[str, Any]] = []
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            elapsed = 0.0
            if self.started_at:
                end_t = self.finished_at or time.time()
                elapsed = round(end_t - self.started_at, 1)
            return {
                "running": self.running,
                "stop_requested": self.stop_requested,
                "total": self.total_tasks,
                "completed": self.completed_tasks,
                "failed": self.failed_tasks,
                "elapsed_sec": elapsed,
                "batch_dir": str(self.current_batch_dir) if self.current_batch_dir else "",
                "logs": list(self.logs[-120:]),
                "results": list(self.results[-100:]),
            }

    def request_stop(self) -> None:
        with self._lock:
            if self.running:
                self.stop_requested = True
        self.log("⚠️ 已收到停止请求，正在等待当前渲染中的任务收尾...")

    def scan_input_folder(self, input_folder: Path, batch_mode: str, variants_per_item: int) -> List[Dict[str, Any]]:
        """
        Supports BOTH user scenarios seamlessly:
        1. `single_fission`: Every video file in `input_folder` (and subfolders) is an independent task -> outputs N variants each.
        2. `multi_pool`: Videos of the same product are pooled together -> cross-splices clips across videos to produce N outputs.
        3. `auto`: Subfolders containing >=2 videos become `multi_pool` product groups; top-level individual videos run `single_fission`.
        """
        if not input_folder.exists():
            return []

        top_videos = sorted([p for p in input_folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS])
        sub_dirs = sorted([d for d in input_folder.iterdir() if d.is_dir()])

        work_units: List[Dict[str, Any]] = []

        if batch_mode == "single_fission":
            all_vids = sorted([p for p in input_folder.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS])
            for vp in all_vids:
                parent_grp = vp.parent.name if vp.parent != input_folder else None
                for v_idx in range(1, variants_per_item + 1):
                    work_units.append({
                        "mode": "single_fission",
                        "videos": [vp],
                        "group_name": parent_grp,
                        "variant_idx": v_idx,
                    })
        elif batch_mode == "multi_pool":
            grouped = False
            for sd in sub_dirs:
                vids = sorted([p for p in sd.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS])
                if vids:
                    grouped = True
                    for v_idx in range(1, variants_per_item + 1):
                        work_units.append({
                            "mode": "multi_pool",
                            "videos": vids,
                            "group_name": sd.name,
                            "variant_idx": v_idx,
                        })
            if top_videos:
                # Top-level flat videos treated as one shared product pool
                grp_name = input_folder.name if grouped else None
                for v_idx in range(1, variants_per_item + 1):
                    work_units.append({
                        "mode": "multi_pool",
                        "videos": top_videos,
                        "group_name": grp_name,
                        "variant_idx": v_idx,
                    })
        else:
            # `auto` mode
            for vp in top_videos:
                for v_idx in range(1, variants_per_item + 1):
                    work_units.append({
                        "mode": "single_fission",
                        "videos": [vp],
                        "group_name": None,
                        "variant_idx": v_idx,
                    })
            for sd in sub_dirs:
                vids = sorted([p for p in sd.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS])
                if len(vids) >= 2:
                    for v_idx in range(1, variants_per_item + 1):
                        work_units.append({
                            "mode": "multi_pool",
                            "videos": vids,
                            "group_name": sd.name,
                            "variant_idx": v_idx,
                        })
                elif len(vids) == 1:
                    for v_idx in range(1, variants_per_item + 1):
                        work_units.append({
                            "mode": "single_fission",
                            "videos": vids,
                            "group_name": sd.name,
                            "variant_idx": v_idx,
                        })

        return work_units

    def start_batch(self, input_dir_str: Optional[str] = None, output_dir_str: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self.running:
                return {"ok": False, "error": "当前已有批量任务正在运行中。"}
            self.running = True
            self.stop_requested = False
            self.completed_tasks = 0
            self.failed_tasks = 0
            self.logs = []
            self.results = []
            self.started_at = time.time()
            self.finished_at = None

        t = threading.Thread(
            target=self._run_batch_worker,
            args=(input_dir_str, output_dir_str),
            daemon=True,
        )
        t.start()
        return {"ok": True}

    def _run_batch_worker(self, input_dir_str: Optional[str], output_dir_str: Optional[str]) -> None:
        try:
            cfg = load_config()
            in_dir = Path(input_dir_str) if input_dir_str else INPUT_DIR
            out_root = Path(output_dir_str) if output_dir_str else OUTPUT_DIR
            out_root.mkdir(parents=True, exist_ok=True)

            batch_stamp = datetime.now().strftime("batch_%Y%m%d_%H%M%S")
            batch_out_dir = out_root / batch_stamp
            batch_out_dir.mkdir(parents=True, exist_ok=True)
            self.current_batch_dir = batch_out_dir

            variants = max(1, int(cfg.get("variants_per_item", 1)))
            mode = cfg.get("batch_mode", "auto")
            units = self.scan_input_folder(in_dir, mode, variants)

            with self._lock:
                self.total_tasks = len(units)

            if not units:
                self.log(f"❌ 在输入目录 [{in_dir}] 中没有找到可处理的视频文件(.mp4/.mov/.mkv)。")
                return

            self.log(f"🚀 开始批量生产：共排入 {len(units)} 条输出视频任务 | 模式={mode} | 输出目录={batch_out_dir}")

            # Pre-cache scene detection & source analysis per unique product source set
            scene_cache: Dict[Path, List[Tuple[float, float]]] = {}
            analysis_cache: Dict[str, Tuple[Dict[str, str], Dict[str, Any], str, float]] = {}
            cache_lock = threading.Lock()

            def prepare_group_context(videos: List[Path], group_name: Optional[str], work_tmp: Path) -> Tuple[List[Tuple[Path, float, float]], Dict[str, str], Dict[str, Any], str, float]:
                cache_key = "|".join(str(v) for v in videos[:15]) + f"::{group_name or ''}"
                with cache_lock:
                    cached_ctx = analysis_cache.get(cache_key)

                sampled_videos = videos if len(videos) <= 25 else random.sample(videos, 25)
                clip_pool: List[Tuple[Path, float, float]] = []
                durations: List[float] = []
                for vp in sampled_videos:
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
                # Supports 8~10s short videos cleanly without over-stretching, up to 42s detailed reviews!
                target_sec = max(6.8, min(42.0, avg_dur * 0.90))

                if cached_ctx is not None:
                    p_meta, layout_info, orig_txt, cached_dur = cached_ctx
                    return clip_pool, p_meta, layout_info, orig_txt, cached_dur

                rep_video = videos[0]
                p_meta = parse_product_meta_from_filename(rep_video, group_name)
                layout_info: Dict[str, Any] = {
                    "summary": "",
                    "has_old_subtitle": True,
                    "old_subtitle_y_pct": 0.78,
                    "product_at_bottom": False,
                    "vl_model_used": "",
                }
                orig_txt = ""

                dashscope_key = (cfg.get("dashscope_api_key") or "").strip()
                if cfg.get("enable_qwen_vl", True) and dashscope_key:
                    try:
                        self.log(f"👁️ 正在用阿里千问视觉看片分析卖点与字幕布局: {rep_video.name[:28]}...")
                        layout_info = analyze_video_with_qwen_vl(
                            rep_video,
                            work_tmp / "vl_probe",
                            dashscope_key,
                            cfg,
                        )
                        mode_tip = "底部有商品(启用局部柔化护品模式)" if layout_info.get("product_at_bottom") else "桌面居中商品(启用23%底部裁字幕模式)"
                        self.log(f"✨ 千问视觉识别完成 ({layout_info.get('vl_model_used')}): {mode_tip}")
                    except Exception as e:
                        self.log(f"⚠️ 千问视觉分析跳过 ({str(e)[:80]})，改用默认布局与文件名信息")

                if cfg.get("enable_local_asr", False):
                    try:
                        self.log(f"🎙️ 正在本地识别原视频语音台词: {rep_video.name[:28]}...")
                        orig_txt = transcribe_local_whisper(rep_video, work_tmp / "asr_probe", cfg.get("asr_model_size", "base"))
                    except Exception:
                        orig_txt = ""

                with cache_lock:
                    analysis_cache[cache_key] = (p_meta, layout_info, orig_txt, target_sec)
                return clip_pool, p_meta, layout_info, orig_txt, target_sec

            def process_one_unit(task_index: int, unit: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if self.stop_requested:
                    return None

                rng = random.Random(int(time.time() * 1000) ^ (task_index * 7919))
                job_tmp = TEMP_DIR / f"{batch_stamp}_job_{task_index:04d}"
                job_tmp.mkdir(parents=True, exist_ok=True)

                try:
                    videos: List[Path] = unit["videos"]
                    group_name: Optional[str] = unit["group_name"]
                    v_idx: int = unit["variant_idx"]

                    clip_pool, p_meta, layout_info, orig_txt, target_sec = prepare_group_context(videos, group_name, job_tmp)

                    copy_data = generate_kuaishou_copy(
                        product_meta=p_meta,
                        visual_summary=layout_info.get("summary", ""),
                        orig_transcript=orig_txt,
                        target_sec=target_sec,
                        cfg=cfg,
                        variant_idx=task_index,
                        rng=rng,
                    )

                    # Align new subtitle right over the frosted band if protecting bottom product!
                    margin_v_override = None
                    if cfg.get("enable_smart_layout", True) and layout_info.get("product_at_bottom"):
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
                        source_video_for_clone=videos[0],
                    )

                    chosen_clips = select_and_order_clips(
                        clip_pool=clip_pool,
                        target_duration=voice_dur + 0.35,
                        shuffle_scenes=bool(cfg.get("shuffle_scenes", True)),
                        cross_video_priority=(unit["mode"] == "multi_pool"),
                        rng=rng,
                    )

                    # Format output filename cleanly for Kuaishou publisher software
                    tmpl = cfg.get("filename_template", "{product}_{title}") or "{product}_{title}"
                    rendered_name = tmpl.format(
                        index=f"{task_index:04d}",
                        product=p_meta["product_prefix"],
                        title=copy_data["title"],
                        orig_name= sanitize_filename(videos[0].stem, 24),
                    )
                    safe_stem = sanitize_filename(rendered_name, max_len=68)
                    out_mp4 = batch_out_dir / f"{safe_stem}.mp4"
                    if out_mp4.exists():
                        out_mp4 = batch_out_dir / f"{safe_stem}_{task_index:04d}.mp4"

                    render_stats = render_dedup_video(
                        selected_clips=chosen_clips,
                        voice_audio_path=voice_wav,
                        voice_duration=voice_dur,
                        ass_subtitle_path=ass_path,
                        output_mp4_path=out_mp4,
                        work_dir=job_tmp,
                        cfg=cfg,
                        rng=rng,
                        layout_info=layout_info,
                    )

                    tags_str = " ".join(copy_data["hashtags"])
                    full_caption = f"{copy_data['title']} {tags_str}".strip()

                    if cfg.get("export_sidecar_txt", True):
                        txt_path = out_mp4.with_suffix(".txt")
                        txt_path.write_text(full_caption, encoding="utf-8")

                    rec = {
                        "index": task_index,
                        "product": p_meta["product_prefix"],
                        "mode": unit["mode"],
                        "filename": out_mp4.name,
                        "output_path": str(out_mp4),
                        "rel_url": f"/outputs/{batch_stamp}/{out_mp4.name}",
                        "title": copy_data["title"],
                        "hashtags": tags_str,
                        "full_caption": full_caption,
                        "script": " | ".join(copy_data["script_lines"]),
                        "duration": render_stats["duration"],
                        "angle_deg": render_stats["angle_deg"],
                        "encoder": render_stats["encoder"],
                        "clips_used": render_stats["clips_used"],
                        "llm_used": copy_data["llm_used"],
                    }

                    with self._lock:
                        self.completed_tasks += 1
                        self.results.append(rec)

                    self.log(
                        f"✅ [{self.completed_tasks}/{self.total_tasks}] 导出成功: {out_mp4.name} "
                        f"({render_stats['duration']}s | 旋转{render_stats['angle_deg']}° | {render_stats['clips_used']}分镜 | {render_stats['encoder']})"
                    )
                    return rec
                except Exception as exc:
                    with self._lock:
                        self.failed_tasks += 1
                    self.log(f"❌ 第 {task_index} 条任务失败: {str(exc)[:180]}")
                    traceback.print_exc()
                    return None
                finally:
                    shutil.rmtree(job_tmp, ignore_errors=True)

            workers = max(1, min(4, int(cfg.get("max_workers", 2))))
            ordered_records: List[Dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(process_one_unit, idx + 1, u): idx + 1 for idx, u in enumerate(units)}
                for fut in as_completed(futures):
                    res_item = fut.result()
                    if res_item:
                        ordered_records.append(res_item)

            ordered_records.sort(key=lambda x: x["index"])
            if ordered_records:
                self._write_manifests(batch_out_dir, ordered_records, bool(cfg.get("export_excel_manifest", True)))
                self.log(f"📄 已生成快手一键发布匹配清单: {batch_out_dir / 'publish_manifest.csv'}")

            self.log(
                f"🎉 批量任务全部结束！成功 {self.completed_tasks} 条，失败 {self.failed_tasks} 条。成片目录: {batch_out_dir}"
            )

            # Seamless chaining: if auto-publish to Kuaishou is enabled, hand finished records directly to ks_publisher!
            if ordered_records and cfg.get("auto_publish_after_remix", False) and not self.stop_requested:
                from .ks_publisher import ks_publisher
                self.log("🚀 已开启【制作完自动发布快手】，正在自动唤起快手上传挂车队列...")
                ks_publisher.start_publish_batch(records=ordered_records, account_name=cfg.get("ks_default_account"))
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()

    def _write_manifests(self, batch_dir: Path, records: List[Dict[str, Any]], write_xlsx: bool) -> None:
        headers = ["序号", "商品标识", "模式", "视频文件名", "视频完整路径", "快手标题", "话题标签", "完整发布标题(含话题)", "时长(秒)", "口播文案"]
        csv_path = batch_dir / "publish_manifest.csv"
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for r in records:
                writer.writerow([
                    r["index"], r["product"], r["mode"], r["filename"], r["output_path"],
                    r["title"], r["hashtags"], r["full_caption"], r["duration"], r["script"],
                ])

        if write_xlsx:
            try:
                from openpyxl import Workbook
                wb = Workbook()
                ws = wb.active
                ws.title = "快手一键发布清单"
                ws.append(headers)
                for r in records:
                    ws.append([
                        r["index"], r["product"], r["mode"], r["filename"], r["output_path"],
                        r["title"], r["hashtags"], r["full_caption"], r["duration"], r["script"],
                    ])
                wb.save(str(batch_dir / "publish_manifest.xlsx"))
            except Exception:
                pass


job_manager = BatchJobManager()
