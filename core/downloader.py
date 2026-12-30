import html
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

import httpx

from .asr_llm import sanitize_filename
from .network_route import edge_launch_options
from .config import INPUT_DIR, WORKSPACE_DIR, load_config
from .runtime_log import append_runtime_log

DL_SESSIONS_DIR = WORKSPACE_DIR / "dl_sessions"
LEGACY_FINDER_DIR = Path.home() / ".douyin_finder"  # Strictly READ-ONLY fallback seed if present

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"
)

_FILENAME_TRANSLATION = str.maketrans({
    "/": "／", "\\": "＼", ":": "：", "*": "＊",
    "?": "？", '"': "＂", "<": "＜", ">": "＞", "|": "｜",
})


@dataclass
class ParsedVideoItem:
    vid_id: str
    title: str
    play_url: str
    platform: str
    author_name: str = ""
    source_url: str = ""
    hashtags: List[str] = field(default_factory=list)


def _slugify_keep_tags(text: str, max_len: int = 110) -> str:
    if not text:
        return "采集好物视频"
    s = str(text).replace("\u200b", "").replace("\ufeff", "")
    s = s.translate(_FILENAME_TRANSLATION)
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip().strip("._＿ ")
    return (s[:max_len].strip("._＿ ")) or "采集好物视频"


def _headers_for_cdn_url(url: str, platform: str = "") -> Dict[str, str]:
    """Per-CDN Referer routing adapted from 00A downloader to avoid HTTP 403."""
    u = (url or "").lower()
    host = (urlparse(url or "").hostname or "").lower()
    base = {"User-Agent": DESKTOP_UA, "Accept": "*/*"}
    if host.endswith(".xhscdn.com") or host == "xhscdn.com" or platform == "xiaohongshu":
        base["Referer"] = "https://www.xiaohongshu.com/"
    elif any(k in u for k in ("kwaicdn.com", "kwimgs.com", "yximgs.com", "kuaishou.com")) or platform == "kuaishou":
        base["Referer"] = "https://www.kuaishou.com/"
    elif any(k in u for k in ("toutiaovod.com", "toutiao.com")):
        base["Referer"] = "https://www.toutiao.com/"
    else:
        base["Referer"] = "https://www.douyin.com/"
    return base


def _get_readonly_storage_state(platform: str) -> Optional[str]:
    """
    Returns saved Playwright storage_state JSON path for `douyin` / `kuaishou` / `xiaohongshu`.
    Prefers our own `workspace/dl_sessions/{platform}_state.json`; if absent, checks `~/.douyin_finder`
    strictly READ-ONLY without ever modifying external files.
    """
    DL_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    own_file = DL_SESSIONS_DIR / f"{platform}_state.json"
    if own_file.exists() and own_file.stat().st_size > 50:
        return str(own_file)

    # Read-only check of existing machine session if available
    legacy_map = {
        "douyin": LEGACY_FINDER_DIR / "browser_state.json",
        "kuaishou": LEGACY_FINDER_DIR / "accounts" / "plat_kuaishou.json",
        "xiaohongshu": LEGACY_FINDER_DIR / "accounts" / "plat_xiaohongshu.json",
    }
    cand = legacy_map.get(platform)
    if cand and cand.exists() and cand.stat().st_size > 50:
        return str(cand)
    return None


# ---------------------------------------------------------------------------
# 1. Douyin 1080p Bitrate Selector & Single / Profile XHR Scraper
# ---------------------------------------------------------------------------
def _bitrate_height(br: dict) -> int:
    pa = br.get("play_addr") or {}
    h = int(pa.get("height") or 0)
    if h > 0:
        return h
    gn = str(br.get("gear_name") or "")
    for tok in gn.replace("p", "_").split("_"):
        if tok.isdigit() and 240 <= int(tok) <= 4320:
            return int(tok)
    return 0


def _pick_best_douyin_play_url(video_dict: dict, quality: str = "1080p") -> str:
    if not isinstance(video_dict, dict):
        return ""
    bit_rates = list(video_dict.get("bit_rate") or [])
    if bit_rates:
        try:
            bit_rates.sort(key=lambda b: int(b.get("bit_rate", 0) or 0), reverse=True)
        except Exception:
            pass

        def _u(br: dict) -> str:
            for cand in (br.get("play_addr") or {}).get("url_list") or []:
                if isinstance(cand, str) and cand.startswith("http"):
                    return cand
            return ""

        targets = [1080, 720] if quality == "1080p" else [720, 1080]
        for th in targets:
            for br in bit_rates:
                if _bitrate_height(br) == th and _u(br):
                    return _u(br)
        for br in bit_rates:
            if _u(br):
                return _u(br)

    for key in ("play_addr", "download_addr"):
        for cand in (video_dict.get(key) or {}).get("url_list") or []:
            if isinstance(cand, str) and cand.startswith("http"):
                return cand.replace("playwm", "play")
    return ""


def _canonicalize_douyin_url(url: str) -> str:
    orig = html.unescape(url.strip())
    m_modal = re.search(r"[?&](?:modal_id|aweme_id)=(\d{12,})", orig, re.I)
    if m_modal and "/user/" not in orig:
        return f"https://www.douyin.com/video/{m_modal.group(1)}"
    return orig


def _parse_douyin_aweme_item(item: dict) -> Optional[ParsedVideoItem]:
    if not isinstance(item, dict):
        return None
    if item.get("images") and not (item.get("video") or {}).get("bit_rate"):
        return None  # Skip image-gallery notes
    aid = str(item.get("aweme_id") or "")
    vid = item.get("video") or {}
    play_url = _pick_best_douyin_play_url(vid, "1080p")
    if not aid or not play_url:
        return None
    desc = str(item.get("desc") or aid).strip()
    author_nick = str((item.get("author") or {}).get("nickname") or "抖音达人")
    return ParsedVideoItem(
        vid_id=aid,
        title=desc,
        play_url=play_url,
        platform="douyin",
        author_name=author_nick,
        source_url=f"https://www.douyin.com/video/{aid}",
    )


def _scrape_douyin_via_playwright(url: str, max_videos: int, log_fn: Callable[[str], None]) -> List[ParsedVideoItem]:
    from playwright.sync_api import sync_playwright

    state_path = _get_readonly_storage_state("douyin")
    results: Dict[str, ParsedVideoItem] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="msedge",
            headless=True,
            **edge_launch_options("--no-sandbox", "--disable-blink-features=AutomationControlled", "--disable-infobars"),
        )
        ctx_kwargs: Dict[str, Any] = {"viewport": {"width": 1280, "height": 900}, "locale": "zh-CN"}
        if state_path:
            ctx_kwargs["storage_state"] = state_path
        context = browser.new_context(**ctx_kwargs)
        page = context.new_page()

        def _on_resp(resp: Any) -> None:
            try:
                ru = resp.url
                if "aweme/detail" in ru:
                    data = resp.json()
                    it = data.get("aweme_detail") or data.get("aweme_info")
                    if not it:
                        lst = data.get("aweme_details") or data.get("aweme_list") or []
                        it = lst[0] if lst else None
                    parsed = _parse_douyin_aweme_item(it)
                    if parsed:
                        results[parsed.vid_id] = parsed
                elif "aweme/post" in ru:
                    data = resp.json()
                    for it in data.get("aweme_list") or []:
                        parsed = _parse_douyin_aweme_item(it)
                        if parsed and len(results) < max_videos:
                            results[parsed.vid_id] = parsed
            except Exception:
                pass

        page.on("response", _on_resp)
        try:
            target_url = _canonicalize_douyin_url(url)
            if "v.douyin.com" in target_url.lower():
                page.goto(target_url, wait_until="commit", timeout=22_000)
                page.wait_for_timeout(2000)
                target_url = _canonicalize_douyin_url(page.url)

            is_profile = "/user/" in target_url and "/video/" not in target_url
            if is_profile and "from_tab_name" not in target_url:
                sep = "&" if "?" in target_url else "?"
                target_url = f"{target_url}{sep}from_tab_name=main"

            page.goto(target_url, wait_until="domcontentloaded", timeout=25_000)

            if is_profile:
                log_fn(f"📜 识别为抖音达人主页，正在自动翻页提取前 {max_videos} 条 1080P 无水印作品...")
                stagnant = 0
                prev_cnt = 0
                for _ in range(max(4, max_videos // 6 + 4)):
                    page.wait_for_timeout(1600)
                    if len(results) >= max_videos:
                        break
                    if len(results) == prev_cnt:
                        stagnant += 1
                        if stagnant >= 3:
                            break
                    else:
                        stagnant = 0
                        prev_cnt = len(results)
                    page.keyboard.press("PageDown")
            else:
                for _ in range(18):
                    if results:
                        break
                    page.wait_for_timeout(500)
        finally:
            try:
                context.close()
                browser.close()
            except Exception:
                pass

    return list(results.values())[:max_videos]


# ---------------------------------------------------------------------------
# 2. Kuaishou Single Video & Native PageDown Profile Scraper
# ---------------------------------------------------------------------------
def _iter_dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _iter_dicts(v)
    elif isinstance(obj, list):
        for it in obj:
            yield from _iter_dicts(it)


def _collect_kuaishou_video_urls(obj: Any) -> List[str]:
    urls: List[str] = []

    def _walk(v: Any, hint: str = "") -> None:
        if isinstance(v, str):
            low = v.lower()
            if not low.startswith("http"):
                return
            if any(x in low for x in (".jpg", ".jpeg", ".png", ".webp", "cover", "poster", "avatar")):
                return
            if any(x in low for x in (".mp4", "kwaicdn.com", "upic", "video")):
                if v not in urls:
                    urls.append(v)
        elif isinstance(v, list):
            for it in v:
                _walk(it, hint)
        elif isinstance(v, dict):
            for kk, vv in v.items():
                _walk(vv, f"{hint}.{kk}".lower())

    _walk(obj)
    return urls


def _extract_kuaishou_items_from_json(data: Any) -> List[ParsedVideoItem]:
    found: Dict[str, ParsedVideoItem] = {}
    for d in _iter_dicts(data):
        cand = d.get("photo") if isinstance(d.get("photo"), dict) else d
        if not isinstance(cand, dict):
            continue
        pid = str(cand.get("photoId") or cand.get("photo_id") or cand.get("id") or "")
        if not pid or len(pid) < 6:
            continue
        if not any(k in cand for k in ("caption", "photoUrl", "videoResource", "mainMvUrls", "manifest", "duration")):
            continue
        v_urls = _collect_kuaishou_video_urls(cand)
        if not v_urls:
            continue
        caption = str(cand.get("caption") or cand.get("title") or cand.get("desc") or pid).strip()
        author_nick = str((d.get("author") or cand.get("author") or {}).get("name") or "快手达人")
        found[pid] = ParsedVideoItem(
            vid_id=pid,
            title=caption,
            play_url=v_urls[0],
            platform="kuaishou",
            author_name=author_nick,
            source_url=f"https://www.kuaishou.com/short-video/{pid}",
        )
    return list(found.values())


def _scrape_kuaishou_via_playwright(url: str, max_videos: int, log_fn: Callable[[str], None]) -> List[ParsedVideoItem]:
    from playwright.sync_api import sync_playwright

    state_path = _get_readonly_storage_state("kuaishou")
    results: Dict[str, ParsedVideoItem] = {}

    with sync_playwright() as p:
        # Native browser UA & Client Hints preserved (no fake Mac UA override, per 00A Kuaishou strategy!)
        browser = p.chromium.launch(
            channel="msedge",
            headless=True,
            **edge_launch_options("--disable-blink-features=AutomationControlled"),
        )
        ctx_kwargs: Dict[str, Any] = {"viewport": {"width": 1280, "height": 900}, "locale": "zh-CN"}
        if state_path:
            ctx_kwargs["storage_state"] = state_path
        context = browser.new_context(**ctx_kwargs)
        page = context.new_page()

        def _on_resp(resp: Any) -> None:
            try:
                ru = resp.url
                if any(k in ru for k in ("/graphql", "/rest/v/profile/feed", "/live_api/profile/public", "short-video")):
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "json" in ct:
                        items = _extract_kuaishou_items_from_json(resp.json())
                        for it in items:
                            if len(results) < max_videos:
                                results[it.vid_id] = it
            except Exception:
                pass

        page.on("response", _on_resp)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(2000)
            final_u = page.url

            is_profile = "/profile/" in final_u
            if is_profile:
                log_fn(f"📜 识别为快手达人主页，原生网页模式每 1.5 秒翻页采集前 {max_videos} 条作品...")
                stagnant = 0
                prev_cnt = 0
                for _ in range(max(4, max_videos // 8 + 5)):
                    if len(results) >= max_videos:
                        break
                    page.keyboard.press("PageDown")
                    page.wait_for_timeout(1500)
                    if len(results) == prev_cnt:
                        stagnant += 1
                        if stagnant >= 3:
                            break
                    else:
                        stagnant = 0
                        prev_cnt = len(results)
            else:
                # Single Kuaishou video: also check <video src> or inline APOLLO_STATE / INIT_STATE in HTML
                for _ in range(10):
                    if results:
                        break
                    page.wait_for_timeout(500)
                if not results:
                    html_doc = page.content()
                    v_src = page.evaluate("() => { const v = document.querySelector('video'); return v ? v.src : ''; }") or ""
                    title_txt = page.title().replace("- 快手", "").strip() or "快手好物视频"
                    if v_src.startswith("http"):
                        pid = urlparse(final_u).path.rstrip("/").split("/")[-1] or str(int(time.time()))
                        results[pid] = ParsedVideoItem(
                            vid_id=pid,
                            title=title_txt,
                            play_url=v_src,
                            platform="kuaishou",
                            source_url=final_u,
                        )
                    else:
                        m_mp4 = re.search(r'"photoUrl"\s*:\s*"([^"]+\.mp4[^"]*)"', html_doc)
                        if m_mp4:
                            raw_u = html.unescape(m_mp4.group(1)).replace("\\u002F", "/").replace("\\/", "/")
                            pid = urlparse(final_u).path.rstrip("/").split("/")[-1] or "ks"
                            results[pid] = ParsedVideoItem(
                                vid_id=pid, title=title_txt, play_url=raw_u, platform="kuaishou", source_url=final_u
                            )
        finally:
            try:
                context.close()
                browser.close()
            except Exception:
                pass

    return list(results.values())[:max_videos]


# ---------------------------------------------------------------------------
# 3. Xiaohongshu No-Watermark Original-Key / EF4-EF5 1080p Extractor
# ---------------------------------------------------------------------------
def _select_xhs_stream_url(video_obj: dict) -> str:
    """Prioritizes `originVideoKey` raw master stream, then highest-res EF4/EF5 backup/master stream."""
    consumer = video_obj.get("consumer") or {}
    orig_key = consumer.get("originVideoKey") if isinstance(consumer, dict) else None
    if isinstance(orig_key, str) and orig_key.strip():
        k = orig_key.strip()
        dec = unquote(k)
        if not k.startswith(("/", "\\")) and ".." not in dec and "?" not in dec:
            return "https://sns-video-bd.xhscdn.com/" + quote(dec, safe="/-_.~")

    streams = (video_obj.get("media") or {}).get("stream") or {}
    best_url = ""
    best_pixels = -1
    if isinstance(streams, dict):
        for group_entries in streams.values():
            if not isinstance(group_entries, list):
                continue
            for entry in group_entries:
                if not isinstance(entry, dict):
                    continue
                backups = entry.get("backupUrls") if isinstance(entry.get("backupUrls"), list) else []
                for cand in [*backups, entry.get("masterUrl")]:
                    if isinstance(cand, str) and cand.startswith("http"):
                        px = int(entry.get("width") or 0) * int(entry.get("height") or 0)
                        if px > best_pixels:
                            best_pixels = px
                            best_url = cand
                        break
    return best_url


def _scrape_xiaohongshu_single(url: str) -> List[ParsedVideoItem]:
    from yt_dlp.utils import js_to_json

    headers = {
        "User-Agent": DESKTOP_UA,
        "Referer": "https://www.xiaohongshu.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    cookies_dict: Dict[str, str] = {}
    st_path = _get_readonly_storage_state("xiaohongshu")
    if st_path:
        try:
            st_data = json.loads(Path(st_path).read_text(encoding="utf-8"))
            for c in st_data.get("cookies") or []:
                if "xiaohongshu.com" in str(c.get("domain", "")) and c.get("name") and c.get("value"):
                    cookies_dict[c["name"]] = c["value"]
        except Exception:
            pass

    with httpx.Client(follow_redirects=True, timeout=20.0, headers=headers, cookies=cookies_dict) as client:
        resp = client.get(url)
        m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(.*?)</script>", resp.text, re.S)
        if not m:
            return []
        data = json.loads(js_to_json(m.group(1).strip().rstrip(";")))
        note_id = urlparse(str(resp.url)).path.rstrip("/").split("/")[-1]
        note = ((data.get("note") or {}).get("noteDetailMap") or {}).get(note_id, {}).get("note") or {}
        if not note or note.get("type") != "video":
            return []
        v_url = _select_xhs_stream_url(note.get("video") or {})
        if not v_url:
            return []
        title = str(note.get("title") or note.get("desc") or note_id).strip()
        nick = str((note.get("user") or {}).get("nickname") or "小红书作者")
        return [ParsedVideoItem(vid_id=note_id, title=title, play_url=v_url, platform="xiaohongshu", author_name=nick, source_url=str(resp.url))]


# ---------------------------------------------------------------------------
# 4. Atomic `.part` Streaming Downloader with 3x Retry
# ---------------------------------------------------------------------------
def _stream_download_with_retry(play_url: str, dest_mp4: Path, platform: str, max_attempts: int = 3) -> Path:
    dest_mp4.parent.mkdir(parents=True, exist_ok=True)
    if dest_mp4.exists() and dest_mp4.stat().st_size > 50_000:
        return dest_mp4

    tmp_part = dest_mp4.with_suffix(".mp4.part")
    headers = _headers_for_cdn_url(play_url, platform)
    last_err = "unknown"

    for att in range(1, max_attempts + 1):
        try:
            tmp_part.unlink(missing_ok=True)
            with httpx.Client(follow_redirects=True, timeout=90.0, headers=headers) as client:
                with client.stream("GET", play_url) as r:
                    if r.status_code != 200:
                        last_err = f"HTTP {r.status_code}"
                        continue
                    written = 0
                    with open(tmp_part, "wb") as f:
                        for chunk in r.iter_bytes(chunk_size=64 * 1024):
                            if chunk:
                                f.write(chunk)
                                written += len(chunk)
                    if written < 15_000:
                        last_err = f"file too small ({written}B)"
                        continue
            tmp_part.replace(dest_mp4)
            return dest_mp4
        except Exception as e:
            last_err = str(e)[:100]
            tmp_part.unlink(missing_ok=True)
            if att < max_attempts:
                time.sleep(1.2)

    raise RuntimeError(f"CDN 视频流下载失败 ({last_err})")


def _extract_url_and_prefix(raw_line: str) -> Optional[Tuple[str, str]]:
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


def resolve_and_download_entry(
    url: str,
    prefix: str,
    save_root: Path,
    idx: int,
    max_profile_videos: int,
    log_fn: Callable[[str], None],
) -> List[Path]:
    """
    Unified multi-platform resolver & downloader (Douyin / Kuaishou / Xiaohongshu / TikTok / YouTube / MP4).
    Supports BOTH single video share links AND creator profile URLs!
    """
    low = url.lower()
    saved_paths: List[Path] = []
    parsed_items: List[ParsedVideoItem] = []

    if re.search(r"\.(mp4|mov)(\?|$)", low):
        stem = f"{prefix}_直链视频_{idx:03d}" if prefix else f"{idx:03d}_直链视频"
        out_p = _stream_download_with_retry(url, save_root / f"{_slugify_keep_tags(stem)}.mp4", "direct")
        return [out_p]

    if "douyin.com" in low or "iesdouyin.com" in low:
        parsed_items = _scrape_douyin_via_playwright(url, max_profile_videos, log_fn)
    elif "kuaishou.com" in low or "chenzhongtech.com" in low:
        parsed_items = _scrape_kuaishou_via_playwright(url, max_profile_videos, log_fn)
    elif "xiaohongshu.com" in low or "xhslink.com" in low:
        parsed_items = _scrape_xiaohongshu_single(url)

    if parsed_items:
        # If multiple videos came from an author profile, group them into a subfolder for cross-video remixing!
        target_dir = save_root
        if len(parsed_items) >= 2:
            folder_label = prefix or sanitize_filename(parsed_items[0].author_name or "同行达人合集", 28)
            target_dir = save_root / folder_label
            target_dir.mkdir(parents=True, exist_ok=True)

        for sub_i, item in enumerate(parsed_items, start=1):
            title_slug = _slugify_keep_tags(item.title, max_len=95)
            if prefix:
                fname = f"{prefix}_{title_slug}.mp4" if len(parsed_items) == 1 else f"{prefix}_{sub_i:03d}_{title_slug}.mp4"
            else:
                fname = f"{idx:03d}_{title_slug}.mp4" if len(parsed_items) == 1 else f"{sub_i:03d}_{title_slug}.mp4"
            out_p = _stream_download_with_retry(item.play_url, target_dir / fname, item.platform)
            saved_paths.append(out_p)
        return saved_paths

    # Universal fallback: yt-dlp (TikTok / YouTube / Bilibili / Weibo / generic H5)
    import yt_dlp

    tag_prefix = f"{prefix}_" if prefix else ""
    out_tmpl = str(save_root / f"{tag_prefix}%(title).60s_%(id)s.%(ext)s")
    ydl_opts = {
        "outtmpl": out_tmpl,
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "http_headers": {"User-Agent": DESKTOP_UA},
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded = Path(ydl.prepare_filename(info))
        if not downloaded.exists() and downloaded.with_suffix(".mp4").exists():
            downloaded = downloaded.with_suffix(".mp4")
        if downloaded.exists():
            return [downloaded]

    raise RuntimeError("未能捕获无水印视频地址（如遇平台访客限制，可先点击上方【采集登录】扫码保存该平台Cookie后重试）。")


class DownloadAndWatchManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.downloading = False
        self.login_open = False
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
        append_runtime_log("链接采集", msg)
        with self._lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]

    def get_status(self) -> Dict[str, Any]:
        cfg = load_config()
        sessions = {
            plat: bool(_get_readonly_storage_state(plat))
            for plat in ("douyin", "kuaishou", "xiaohongshu")
        }
        with self._lock:
            return {
                "downloading": self.downloading,
                "login_open": self.login_open,
                "watch_enabled": bool(cfg.get("watch_folder_enabled", False)),
                "sessions": sessions,
                "total": self.total,
                "completed": self.completed,
                "failed": self.failed,
                "logs": list(self.logs[-100:]),
                "downloaded_files": list(self.downloaded_files[-60:]),
            }

    def open_scraper_login(self, platform: str) -> Dict[str, Any]:
        """Opens visible Edge browser to save Douyin / Kuaishou / Xiaohongshu scraping cookies into workspace/dl_sessions."""
        url_map = {
            "douyin": ("抖音", "https://www.douyin.com/"),
            "kuaishou": ("快手", "https://www.kuaishou.com/"),
            "xiaohongshu": ("小红书", "https://www.xiaohongshu.com/"),
        }
        if platform not in url_map:
            return {"ok": False, "error": f"不支持的平台: {platform}"}

        with self._lock:
            if self.login_open or self.downloading:
                return {"ok": False, "error": "当前已有采集浏览器或下载任务正在运行。"}
            self.login_open = True

        label, home_url = url_map[platform]
        DL_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        out_state = DL_SESSIONS_DIR / f"{platform}_state.json"

        def _worker() -> None:
            try:
                from playwright.sync_api import sync_playwright

                self.log(f"📱 已弹出【{label}】网页窗口，请扫码登录；看到登录成功后关闭该浏览器窗口即可自动保存采集会话！")
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        channel="msedge",
                        headless=False,
                        **edge_launch_options("--disable-blink-features=AutomationControlled"),
                    )
                    ctx_kw: Dict[str, Any] = {"viewport": {"width": 1280, "height": 860}, "locale": "zh-CN"}
                    existing = _get_readonly_storage_state(platform)
                    if existing:
                        ctx_kw["storage_state"] = existing
                    ctx = browser.new_context(**ctx_kw)
                    page = ctx.new_page()
                    page.goto(home_url, timeout=60_000)

                    last_snapshot: Optional[dict] = None
                    while len(ctx.pages) > 0 and not ctx.pages[0].is_closed():
                        try:
                            ctx.pages[0].wait_for_timeout(1500)
                            last_snapshot = ctx.storage_state()
                        except Exception:
                            break

                    if last_snapshot and last_snapshot.get("cookies"):
                        out_state.write_text(json.dumps(last_snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
                        self.log(f"✅ 【{label}】采集登录 Cookie 已保存（共 {len(last_snapshot['cookies'])} 项），后续单链接与达人主页均可免扫码高速解析！")
                    try:
                        ctx.close()
                        browser.close()
                    except Exception:
                        pass
            except Exception as e:
                self.log(f"❌ 打开【{label}】登录窗口异常: {str(e)[:160]}")
            finally:
                with self._lock:
                    self.login_open = False

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def start_url_download(
        self,
        raw_text: str,
        target_dir: Path,
        auto_start_remix: bool = False,
        max_profile_videos: int = 30,
        on_done_callback: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        items: List[Tuple[str, str]] = []
        for ln in (raw_text or "").splitlines():
            parsed = _extract_url_and_prefix(ln)
            if parsed:
                items.append(parsed)

        if not items:
            return {"ok": False, "error": "未识别到有效的 http/https 链接（支持抖音/快手/小红书单作品链接或达人主页链接）。"}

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
                self.log(f"📥 开始解析下载：共 {len(items)} 条链接（支持单条视频 & 达人主页前 {max_profile_videos} 条 1080P 原片）-> {target_dir}")
                for idx, (pref, u) in enumerate(items, start=1):
                    try:
                        saved_list = resolve_and_download_entry(
                            url=u,
                            prefix=pref,
                            save_root=target_dir,
                            idx=idx,
                            max_profile_videos=max(1, min(200, max_profile_videos)),
                            log_fn=self.log,
                        )
                        with self._lock:
                            self.completed += 1
                            for sp in saved_list:
                                self.downloaded_files.append(str(sp))
                        if len(saved_list) == 1:
                            self.log(f"✅ [{idx}/{len(items)}] 1080P 无水印下载成功: {saved_list[0].name}")
                        else:
                            self.log(f"✅ [{idx}/{len(items)}] 达人主页批量下载成功: 共落盘 {len(saved_list)} 条视频 -> {saved_list[0].parent.name}/")
                    except Exception as e:
                        with self._lock:
                            self.failed += 1
                        self.log(f"❌ [{idx}/{len(items)}] 下载失败 ({u[:45]}...): {str(e)[:150]}")

                self.log(f"🎉 下载队列结束：成功解析 {self.completed} 项（共落盘 {len(self.downloaded_files)} 个 MP4 文件），失败 {self.failed} 项。")
                if auto_start_remix and len(self.downloaded_files) > 0 and on_done_callback:
                    self.log("⚡ 已自动接力触发下一步：启动 AI 批量视觉看片与网红配音消重制作！")
                    on_done_callback()
            finally:
                with self._lock:
                    self.downloading = False

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "queued": len(items)}

    def sync_watcher(self, watch_dir: Path, trigger_callback: Callable[[], bool]) -> None:
        cfg = load_config()
        enabled = bool(cfg.get("watch_folder_enabled", False))
        if not enabled:
            self._watch_stop = True
            return
        if self._watch_thread and self._watch_thread.is_alive():
            return

        self._watch_stop = False

        def _watch_loop() -> None:
            from .file_workflow import SKIP_SUBFOLDERS

            def _is_valid_inbox_video(p: Path) -> bool:
                if not p.is_file() or p.suffix.lower() not in {".mp4", ".mov", ".mkv"}:
                    return False
                if p.name.startswith(".") or p.name.endswith(".part"):
                    return False
                try:
                    rel_parts = p.resolve().relative_to(watch_dir.resolve()).parts[:-1]
                except Exception:
                    return False
                if len(rel_parts) > 1:
                    return False
                if any(part.startswith(".") or part in SKIP_SUBFOLDERS for part in rel_parts):
                    return False
                return True

            self.log(f"👀 热目录自动监听已开启（2.1V 已隔离制作成功/失败目录防死循环）: {watch_dir}")
            known: Dict[str, int] = {}
            if self._history_path.exists():
                try:
                    known = json.loads(self._history_path.read_text(encoding="utf-8"))
                except Exception:
                    known = {}
            for p in watch_dir.rglob("*"):
                if _is_valid_inbox_video(p):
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
                    if not _is_valid_inbox_video(p):
                        continue
                    key = str(p.resolve())
                    sz = p.stat().st_size
                    if sz < 50_000 or key in known:
                        continue
                    if pending_sizes.get(key) == sz:
                        ready_new.append(p)
                        pending_sizes.pop(key, None)
                    else:
                        pending_sizes[key] = sz

                if ready_new:
                    self.log(f"🔔 监听到 {len(ready_new)} 条新落盘视频（如 {ready_new[0].name[:26]}），尝试启动 AI 批量重制...")
                    started = trigger_callback()
                    if started:
                        for p in ready_new:
                            try:
                                known[str(p.resolve())] = p.stat().st_size
                            except OSError:
                                pass
                        try:
                            self._history_path.write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding="utf-8")
                        except Exception:
                            pass
                    else:
                        # Batch is currently busy: keep pending so next poll picks them up without dropping!
                        for p in ready_new:
                            try:
                                pending_sizes[str(p.resolve())] = p.stat().st_size
                            except OSError:
                                pass

            self.log("⏹ 热目录自动监听已关闭。")

        self._watch_thread = threading.Thread(target=_watch_loop, daemon=True)
        self._watch_thread.start()


download_manager = DownloadAndWatchManager()
