"""Single-folder video + matching cover image workflow (modeled on 发财树 AI 4.6V).

Rules:
1. Scans direct videos in `work_folder`, plus 1st-level subfolders when `include_subfolders=True`
   (never deeper than 1 level; automatically skips hidden `.xxx` folders and app-created output folders).
2. Originals are NEVER modified while rendering. Rendering writes to an isolated temporary staging file first.
3. Default (`create_success_folder=False`):
   - Atomically overwrites/replaces original video in its own directory (`video.parent`) with `<唯一新标题>.mp4`
     without keeping duplicate backup copies (`keep_backup=False`).
   - Simultaneously renames any matching cover images (`.jpg/.jpeg/.png/.webp/.bmp` with same stem) to `<唯一新标题>.<ext>`.
4. When `create_success_folder=True`:
   - Writes `<唯一新标题>.mp4` and copied+renamed cover image(s) into `<video.parent>/制作成功/`,
     leaving original video and original cover 100% untouched.
5. On failure:
   - Default (`move_failed_to_subfolder=False`): Original video and matching cover stay untouched in place.
   - Optional (`move_failed_to_subfolder=True`): Moves original video + matching cover into `<root>/制作失败/`.
"""
import errno
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

FAILED_DIR_NAME = "制作失败"
SUCCESS_DIR_NAME = "制作成功"
WORK_META_DIR = ".ai_workbench"

SKIP_SUBFOLDERS: Set[str] = {
    WORK_META_DIR,
    ".history",
    ".发财树AI回退",
    SUCCESS_DIR_NAME,
    FAILED_DIR_NAME,
    "异常视频",
    "疑似AI视频",
    "疑似广告",
    "疑似不符合",
    "违禁内容",
    "降低标准版本",
}

VIDEO_EXTS: Set[str] = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}
IMAGE_EXTS: Set[str] = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

_EN_COMMA = re.compile(r"\s*(?:(?<!\d),|,(?!\d))\s*")
_SHOW_FOLDER = re.compile(r"《[^《》\\/:*?\"<>|]+》")


def chinese_commas(text: str) -> str:
    return _EN_COMMA.sub("，", text)


def safe_title(value: str, max_len: int = 76) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\r\n\t]+', "", value or "")
    cleaned = chinese_commas(cleaned).strip().rstrip(". ")
    cleaned = cleaned[:max_len].rstrip(". ")
    if not cleaned:
        cleaned = "精选好物分享"
    if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", cleaned):
        cleaned = "_" + cleaned
    return cleaned


def split_name(path_or_name: Path | str) -> Tuple[str, str]:
    """Handles normal files AND stem-less files like `.mp4` / `.jpg` cleanly."""
    p = Path(path_or_name)
    if not p.suffix and p.name.lower() in (VIDEO_EXTS | IMAGE_EXTS):
        return "", p.name
    return p.stem, p.suffix


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _atomic_move(src: Path, dst: Path) -> None:
    """Atomically moves `src` to `dst`, seamlessly supporting cross-drive moves (e.g. C:\\ -> B:\\)."""
    src = Path(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        # WinError 17 (ERROR_NOT_SAME_DEVICE) or POSIX EXDEV when staging on C:\ and outputting to B:\ / D:\ / H:\
        if getattr(exc, "winerror", None) != 17 and exc.errno != errno.EXDEV:
            raise

    # Cross-drive safe atomic commit: copy onto target drive temp file first, verify, then os.replace on target drive!
    tmp_on_dst = dst.parent / f".tmp_{uuid.uuid4().hex[:8]}_{dst.name}"
    try:
        shutil.copy2(src, tmp_on_dst)
        if not tmp_on_dst.is_file() or tmp_on_dst.stat().st_size == 0:
            raise RuntimeError(f"跨磁盘写入校验失败: {dst.name}")
        os.replace(tmp_on_dst, dst)
    except BaseException:
        if tmp_on_dst.exists():
            try:
                tmp_on_dst.unlink()
            except OSError:
                pass
        raise
    else:
        try:
            src.unlink()
        except OSError:
            pass


def list_videos(folder: Path | str, include_subfolders: bool = False) -> List[Path]:
    """Lists videos in `folder` and (if `include_subfolders=True`) 1st-level subfolders only."""
    root = Path(folder).expanduser()
    if not root.is_dir():
        return []

    scan_dirs: List[Path] = [root]
    if include_subfolders:
        try:
            child_names = sorted(os.listdir(root))
        except OSError:
            child_names = []
        for name in child_names:
            sub = root / name
            if (
                name.startswith(".")
                or name in SKIP_SUBFOLDERS
                or _SHOW_FOLDER.fullmatch(name)
                or not sub.is_dir()
                or _is_link_or_junction(sub)
            ):
                continue
            scan_dirs.append(sub)

    videos: List[Path] = []
    for d in scan_dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            ext = split_name(n)[1].lower()
            fp = d / n
            if ext in VIDEO_EXTS and fp.is_file() and not _is_link_or_junction(fp):
                videos.append(fp)
    return videos


def list_images(folder: Path | str, include_subfolders: bool = False, exclude_video_covers: bool = True) -> List[Path]:
    """Lists standalone product images in `folder` (and 1st-level subfolders when `include_subfolders=True`)."""
    root = Path(folder).expanduser()
    if not root.is_dir():
        return []

    scan_dirs: List[Path] = [root]
    if include_subfolders:
        try:
            child_names = sorted(os.listdir(root))
        except OSError:
            child_names = []
        for name in child_names:
            sub = root / name
            if (
                name.startswith(".")
                or name in SKIP_SUBFOLDERS
                or _SHOW_FOLDER.fullmatch(name)
                or not sub.is_dir()
                or _is_link_or_junction(sub)
            ):
                continue
            scan_dirs.append(sub)

    images: List[Path] = []
    for d in scan_dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        vid_stems: Set[str] = set()
        if exclude_video_covers:
            for n in names:
                st, ext = split_name(n)
                if ext.lower() in VIDEO_EXTS and (d / n).is_file():
                    vid_stems.add(st.casefold())
        for n in names:
            st, ext = split_name(n)
            fp = d / n
            if ext.lower() in IMAGE_EXTS and fp.is_file() and not _is_link_or_junction(fp):
                if exclude_video_covers and st.casefold() in vid_stems:
                    continue
                images.append(fp)
    return images


def matching_images(video: Path | str) -> List[Path]:
    """Returns cover image files in the same folder sharing the exact stem (case-insensitive)."""
    vp = Path(video)
    stem = split_name(vp)[0].casefold()
    if not vp.parent.is_dir():
        return []
    matches: List[Path] = []
    try:
        for p in vp.parent.iterdir():
            if not p.is_file() or _is_link_or_junction(p):
                continue
            p_stem, p_ext = split_name(p)
            if p_ext.lower() in IMAGE_EXTS and p_stem.casefold() == stem:
                matches.append(p)
    except OSError:
        return []
    return sorted(matches, key=lambda x: x.name.casefold())


class SingleFolderCommitter:
    """Thread-safe file committer across `root` and its 1st-level subfolders."""

    def __init__(self, root: Path, files: List[Path], create_success_folder: bool = False) -> None:
        self.root = Path(root).resolve()
        self.create_success_folder = bool(create_success_folder)
        self._lock = threading.RLock()
        self._reserved_stems: Dict[Path, Set[str]] = {}

        folders = {self.root} | {Path(f).resolve().parent for f in files}
        for folder in folders:
            if folder.is_dir():
                stems = {split_name(p)[0].casefold() for p in folder.iterdir() if p.is_file()}
                self._reserved_stems[folder] = stems

    @property
    def primary_output_dir(self) -> Path:
        if self.create_success_folder:
            succ = self.root / SUCCESS_DIR_NAME
            return succ if succ.is_dir() else self.root
        return self.root

    def _allocate_unique_stem(
        self,
        dest_dir: Path,
        desired_title: str,
        allowed_own_stems: Set[str],
    ) -> str:
        base = safe_title(desired_title)
        occupied: Set[str] = set()
        if dest_dir.is_dir():
            for p in dest_dir.iterdir():
                if p.is_file():
                    st = split_name(p)[0].casefold()
                    if st not in allowed_own_stems:
                        occupied.add(st)

        if not self.create_success_folder:
            reserved = self._reserved_stems.get(dest_dir.resolve(), set())
            occupied.update(s for s in reserved if s not in allowed_own_stems)

        candidate = base
        idx = 1
        while candidate.casefold() in occupied:
            candidate = f"{base}({idx})"
            idx += 1

        # Reserve immediately so parallel worker threads cannot pick the same stem
        self._reserved_stems.setdefault(dest_dir.resolve(), set()).add(candidate.casefold())
        return candidate

    def commit_rendered_video(
        self,
        source_video: Path,
        staged_mp4: Path,
        desired_title: str,
        sidecar_caption: str = "",
        export_txt: bool = False,
        enable_smart_cover: bool = True,
        rebuild_cover_from_video: bool = False,
        cover_add_title_banner: bool = False,
    ) -> Dict[str, str]:
        src = Path(source_video).resolve()
        staged = Path(staged_mp4).resolve()
        if not staged.is_file() or staged.stat().st_size == 0:
            raise RuntimeError("未生成有效的成品视频文件，原文件保持不变")
        if not src.is_file():
            raise RuntimeError(f"原视频不存在或已被移动: {src.name}")

        with self._lock:
            parent_dir = src.parent
            dest_dir = (parent_dir / SUCCESS_DIR_NAME) if self.create_success_folder else parent_dir
            dest_dir.mkdir(parents=True, exist_ok=True)

            covers = matching_images(src) if split_name(src)[1].lower() in VIDEO_EXTS else []
            src_stem = split_name(src)[0].casefold()
            allowed = {src_stem} if not self.create_success_folder else set()
            final_stem = self._allocate_unique_stem(dest_dir, desired_title, allowed)

            target_mp4 = dest_dir / f"{final_stem}.mp4"

            # Stage cover copies (2.2V P1-01: smart high-CTR frame extraction or clean sRGB re-encoding!)
            staged_covers: List[Tuple[Path, Path, Optional[Path]]] = []
            if rebuild_cover_from_video or (enable_smart_cover and not covers):
                tmp_smart_cov = staged.parent / "_smart_cover.jpg"
                try:
                    from .cover_builder import build_smart_cover
                    build_smart_cover(
                        video_path=staged,
                        out_cover_path=tmp_smart_cov,
                        title_text=desired_title,
                        add_title_banner=cover_add_title_banner,
                    )
                    orig_ref = covers[0].resolve() if covers else None
                    staged_covers.append((tmp_smart_cov, dest_dir / f"{final_stem}.jpg", orig_ref))
                except Exception:
                    pass

            if not staged_covers:
                for idx, cov in enumerate(covers):
                    cov_ext = split_name(cov)[1]
                    tmp_cov = staged.parent / f"_cover_stage_{idx}{cov_ext}"
                    try:
                        from PIL import Image
                        with Image.open(cov) as im:
                            rgb = im.convert("RGB")
                            w, h = rgb.size
                            if w >= 200 and h >= 200:
                                dx, dy = max(2, int(w * 0.01)), max(2, int(h * 0.01))
                                rgb = rgb.crop((dx, dy, w - dx, h - dy)).resize((w, h), Image.Resampling.LANCZOS)
                            fmt = "PNG" if cov_ext.lower() == ".png" else "JPEG"
                            if fmt == "JPEG":
                                rgb.save(str(tmp_cov), format="JPEG", quality=92, optimize=True)
                            else:
                                rgb.save(str(tmp_cov), format="PNG", optimize=True)
                    except Exception:
                        shutil.copy2(cov, tmp_cov)
                    target_cov = dest_dir / f"{final_stem}{cov_ext}"
                    staged_covers.append((tmp_cov, target_cov, cov.resolve()))

            # Replace/write MP4 and covers atomically (works across C:\ -> B:\ / D:\ / H:\ drives!)
            _atomic_move(staged, target_mp4)
            saved_covers: List[str] = []
            for tmp_cov, target_cov, _ in staged_covers:
                _atomic_move(tmp_cov, target_cov)
                saved_covers.append(str(target_cov))

            # In overwrite mode, clean up old source video & old cover if filename changed
            # 2.1V Fix F09: Never delete unrelated existing `.txt` unless `export_txt=True`!
            if not self.create_success_folder:
                if src != target_mp4.resolve() and src.exists():
                    src.unlink()
                for _, target_cov, orig_cov in staged_covers:
                    if orig_cov is not None and orig_cov != target_cov.resolve() and orig_cov.exists():
                        orig_cov.unlink()
                if export_txt:
                    protected_txts = {"项目要点.txt", "项目要点.md", "卖点要点.txt", "商品要点.txt", "提示词.txt", "抖音链接.txt", "京东链接.txt"}
                    old_txt = parent_dir / f"{split_name(src)[0]}.txt"
                    if (
                        split_name(src)[0]
                        and old_txt.name.casefold() not in {x.casefold() for x in protected_txts}
                        and old_txt.exists()
                        and old_txt.resolve() != (dest_dir / f"{final_stem}.txt").resolve()
                    ):
                        try:
                            old_txt.unlink()
                        except OSError:
                            pass

            if export_txt and sidecar_caption:
                (dest_dir / f"{final_stem}.txt").write_text(sidecar_caption, encoding="utf-8")

            return {
                "output_path": str(target_mp4),
                "filename": target_mp4.name,
                "final_stem": final_stem,
                "dest_dir": str(dest_dir),
                "cover_count": str(len(saved_covers)),
            }

    def commit_rename_only(
        self,
        source_video: Path,
        desired_title: str,
        sidecar_caption: str = "",
        export_txt: bool = False,
    ) -> Dict[str, str]:
        """Renames (or copies into 制作成功/) source video + matching cover without re-encoding video."""
        src = Path(source_video).resolve()
        if not src.is_file():
            raise RuntimeError(f"原视频不存在: {src.name}")

        with self._lock:
            parent_dir = src.parent
            dest_dir = (parent_dir / SUCCESS_DIR_NAME) if self.create_success_folder else parent_dir
            dest_dir.mkdir(parents=True, exist_ok=True)

            covers = matching_images(src)
            src_stem, src_ext = split_name(src)
            allowed = {src_stem.casefold()} if not self.create_success_folder else set()
            final_stem = self._allocate_unique_stem(dest_dir, desired_title, allowed)
            target_vid = dest_dir / f"{final_stem}{src_ext}"

            if self.create_success_folder:
                if src != target_vid.resolve():
                    shutil.copy2(src, target_vid)
                for cov in covers:
                    cov_ext = split_name(cov)[1]
                    shutil.copy2(cov, dest_dir / f"{final_stem}{cov_ext}")
            else:
                if src != target_vid.resolve():
                    os.replace(src, target_vid)
                for cov in covers:
                    cov_ext = split_name(cov)[1]
                    target_cov = dest_dir / f"{final_stem}{cov_ext}"
                    if cov.resolve() != target_cov.resolve():
                        os.replace(cov, target_cov)

            if export_txt and sidecar_caption:
                (dest_dir / f"{final_stem}.txt").write_text(sidecar_caption, encoding="utf-8")

            return {
                "output_path": str(target_vid),
                "filename": target_vid.name,
                "final_stem": final_stem,
                "dest_dir": str(dest_dir),
                "cover_count": str(len(covers)),
            }

    def handle_failed(self, source_video: Path, move_to_failed_dir: bool = False) -> Optional[Path]:
        if not move_to_failed_dir:
            return None
        src = Path(source_video).resolve()
        if not src.is_file():
            return None
        with self._lock:
            failed_dir = self.root / FAILED_DIR_NAME
            failed_dir.mkdir(parents=True, exist_ok=True)
            covers = matching_images(src)
            stem, ext = split_name(src)
            base = stem or "未命名视频"
            occupied = {split_name(p)[0].casefold() for p in failed_dir.iterdir() if p.is_file()}
            cand = base
            idx = 1
            while cand.casefold() in occupied:
                cand = f"{base}({idx})"
                idx += 1

            dest_vid = failed_dir / f"{cand}{ext}"
            os.replace(src, dest_vid)
            for cov in covers:
                cov_ext = split_name(cov)[1]
                os.replace(cov, failed_dir / f"{cand}{cov_ext}")
            return dest_vid
