import html
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from .asr_llm import sanitize_filename
from .config import INPUT_DIR, WORKSPACE_DIR, load_config

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)


def _extract_url_and_prefix(raw_line: str) -> Optional[Tuple[str, str]]:
    """
    Parses lines like:
      - `https://v.kuaishou.com/xxxxxx`
      - `10088 | 0.53 复制打开快手看看... https://v.kuaishou.com/xxxxxx`
    Returns: (product_prefix, clean_url)
    """
    line = raw_line.strip()
    if not line:
        return None

    prefix = ""
    if "|" in line:
        left, right = line.split("|", 1)
        cand_prefix = sanitize_filename(left.strip(), max_len=24)
        if cand_prefix and not cand_prefix.startswith("http"):
            prefix = cand_prefix
            line = right.strip()

    m_url = re.search(r"https?://[^\s\"'<>，。！!？?）)]+", line)
    if not m_url:
        return None
    return prefix, m_url.group(0).strip()


def _try_direct_short_video_parse(url: str) -> Optional[Tuple[str, str]]:
    """
    Attempts lightweight mobile HTML extraction for Kuaishou / Douyin / direct MP4 share links.
    Returns (direct_mp4_url, title) or None.
    """
    if re.search(r"\.(mp4|mov)(\?|$)", url, re.I):
        return url, "采集好物视频"

    headers = {
        "User-Agent": MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        with httpx.Client(follow_redirects=True, timeout=18.0, headers=headers) as client:
            resp = client.get(url)
            page = resp.text

            # Extract title hint
            title = "采集好物视频"
            m_title = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
            if m_title:
                t_clean = html.unescape(m_title.group(1)).strip()
                t_clean = re.sub(r"-\s*(快手|抖音|小红书).*$", "", t_clean).strip()
                if t_clean:
                    title = sanitize_filename(t_clean, max_len=36)

            # 1. Kuaishou mobile H5 JSON patterns (`photoUrl` / `mainMvUrls`)
            m_ks = re.search(r'"photoUrl"\s*:\s*"([^"]+\.mp4[^"]*)"', page)
            if not m_ks:
                m_ks = re.search(r'"url"\s*:\s*"(https?:[^"]+upic[^"]+\.mp4[^"]*)"', page)
            if not m_ks:
                m_ks = re.search(r'"srcNoMark"\s*:\s*"([^"]+)"', page)
            if m_ks:
                v_url = m_ks.group(1).encode("utf-8").decode("unicode_escape")
                v_url = html.unescape(v_url).replace("\\u002F", "/").replace("\\/", "/")
                if v_url.startswith("http"):
                    return v_url, title

            # 2. Douyin mobile router data (`play_addr` -> replace `playwm` with `play` for no-watermark)
            m_dy = re.search(r'"play_addr"\s*:\s*\{[^}]*"url_list"\s*:\s*\[\s*"([^"]+)"', page)
            if m_dy:
                v_url = m_dy.group(1).encode("utf-8").decode("unicode_escape")
                v_url = v_url.replace("\\u002F", "/").replace("\\/", "/").replace("playwm", "play")
                if v_url.startswith("http"):
                    return v_url, title
    except Exception:
        pass
    return None


def download_single_url(url: str, prefix: str, save_dir: Path, idx: int) -> Path:
    save_dir.mkdir(parents=True, exist_ok=True)

    # Tier 1: Direct mobile HTML parser
    parsed = _try_direct_short_video_parse(url)
    if parsed:
        mp4_url, title = parsed
        stem = f"{prefix}_{title}" if prefix else f"{idx:03d}_{title}"
        out_file = save_dir / f"{sanitize_filename(stem, 52)}.mp4"
        headers = {"User-Agent": MOBILE_UA, "Referer": url}
        with httpx.Client(follow_redirects=True, timeout=45.0, headers=headers) as client:
            r = client.get(mp4_url)
            if r.status_code == 200 and len(r.content) > 50_000:
                out_file.write_bytes(r.content)
                return out_file

    # Tier 2: yt-dlp universal video extractor
    import yt_dlp

    tag_prefix = f"{prefix}_" if prefix else ""
    out_tmpl = str(save_dir / f"{tag_prefix}%(title).36s_%(id)s.%(ext)s")
    ydl_opts = {
        "outtmpl": out_tmpl,
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "http_headers": {"User-Agent": MOBILE_UA},
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded = Path(ydl.prepare_filename(info))
        if not downloaded.exists() and downloaded.with_suffix(".mp4").exists():
            downloaded = downloaded.with_suffix(".mp4")
        if downloaded.exists():
            return downloaded

    raise RuntimeError("未能解析出无水印视频流（若平台链接受登录保护，建议配合现有采集器放入热监听目录）。")


class DownloadAndWatchManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.downloading = False
        self.logs: List[str] = []
        self.total = 0
        self.completed = 0
        self.failed = 0
        self.downloaded_files: List[str] = []

        self._watch_thread: Optional[threading.Thread] = None
        self._watch_stop = False
        self._history_path = WORKSPACE_DIR / "watch_processed.json"

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def get_status(self) -> Dict[str, Any]:
        cfg = load_config()
        with self._lock:
            return {
                "downloading": self.downloading,
                "watch_enabled": bool(cfg.get("watch_folder_enabled", False)),
                "total": self.total,
                "completed": self.completed,
                "failed": self.failed,
                "logs": list(self.logs[-80:]),
                "downloaded_files": list(self.downloaded_files[-50:]),
            }

    def start_url_download(
        self,
        raw_text: str,
        target_dir: Path,
        auto_start_remix: bool = False,
        on_done_callback: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        items: List[Tuple[str, str]] = []
        for ln in (raw_text or "").splitlines():
            parsed = _extract_url_and_prefix(ln)
            if parsed:
                items.append(parsed)

        if not items:
            return {"ok": False, "error": "未识别到有效的 http/https 视频链接，请每行粘贴一条分享链接。"}

        with self._lock:
            if self.downloading:
                return {"ok": False, "error": "当前已有下载队列正在运行中。"}
            self.downloading = True
            self.total = len(items)
            self.completed = 0
            self.failed = 0
            self.downloaded_files = []

        def _worker() -> None:
            try:
                self.log(f"📥 开始批量解析下载：共 {len(items)} 条链接 -> {target_dir}")
                for idx, (pref, u) in enumerate(items, start=1):
                    try:
                        saved = download_single_url(u, pref, target_dir, idx)
                        with self._lock:
                            self.completed += 1
                            self.downloaded_files.append(str(saved))
                        self.log(f"✅ [{idx}/{len(items)}] 下载成功: {saved.name}")
                    except Exception as e:
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ [{idx}/{len(items)}] 下载失败 ({u[:42]}...): {str(e)[:120]}")

                self.log(f"🎉 链接下载结束：成功 {self.completed} 条，失败 {self.failed} 条。")
                if auto_start_remix and self.completed > 0 and on_done_callback:
                    self.log("⚡ 已自动触发下一步：开始 AI 批量制作消重！")
                    on_done_callback()
            finally:
                with self._lock:
                    self.downloading = False

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "queued": len(items)}

    def sync_watcher(self, watch_dir: Path, trigger_callback: Callable[[], bool]) -> None:
        """Starts or stops background hot-folder monitoring according to config."""
        cfg = load_config()
        enabled = bool(cfg.get("watch_folder_enabled", False))
        if not enabled:
            self._watch_stop = True
            return

        if self._watch_thread and self._watch_thread.is_alive():
            return

        self._watch_stop = False

        def _watch_loop() -> None:
            self.log(f"👀 热目录自动监听已开启，正在实时监控新落盘视频: {watch_dir}")
            known: Dict[str, int] = {}
            if self._history_path.exists():
                try:
                    known = json.loads(self._history_path.read_text(encoding="utf-8"))
                except Exception:
                    known = {}
            # Snapshot existing files on startup so only NEWLY added files auto-trigger unless empty
            for p in watch_dir.rglob("*"):
                if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".mkv"}:
                    known.setdefault(str(p.resolve()), p.stat().st_size)

            pending_sizes: Dict[str, int] = {}
            while not self._watch_stop:
                time.sleep(3.0)
                if not load_config().get("watch_folder_enabled", False):
                    break
                if not watch_dir.exists():
                    continue

                ready_new: List[Path] = []
                for p in watch_dir.rglob("*"):
                    if not p.is_file() or p.suffix.lower() not in {".mp4", ".mov", ".mkv"}:
                        continue
                    key = str(p.resolve())
                    sz = p.stat().st_size
                    if sz < 50_000 or key in known:
                        continue
                    # Wait until file size stops growing between two 3s polls (download finished!)
                    if pending_sizes.get(key) == sz:
                        ready_new.append(p)
                        known[key] = sz
                        pending_sizes.pop(key, None)
                    else:
                        pending_sizes[key] = sz

                if ready_new:
                    try:
                        self._history_path.write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                    self.log(f"🔔 监听到 {len(ready_new)} 条新下载完成的视频，自动启动 AI 批量重制！")
                    trigger_callback()

            self.log("⏹ 热目录自动监听已关闭。")

        self._watch_thread = threading.Thread(target=_watch_loop, daemon=True)
        self._watch_thread.start()


download_manager = DownloadAndWatchManager()
