"""按天落盘运行日志模块（logs/带货发财树运行日志_YYYY-MM-DD.log，自动保留 14 天）。"""
from __future__ import annotations

import datetime
import os
import threading
from pathlib import Path

from core.config import BASE_DIR

_LOG_LOCK = threading.Lock()
_CLEANED_DAY = ""
_RETENTION_DAYS = 14
_LOG_PREFIX = "带货发财树运行日志_"


def get_log_dir() -> Path:
    d = BASE_DIR / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def today_log_path() -> Path:
    day_str = datetime.datetime.now().strftime("%Y-%m-%d")
    return get_log_dir() / f"{_LOG_PREFIX}{day_str}.log"


def append_runtime_log(category: str, msg: str) -> None:
    """线程安全地按天追加运行日志，并每日自动清理超过 14 天的历史日志文件。"""
    global _CLEANED_DAY
    try:
        text = str(msg or "").rstrip("\r\n")
        if not text:
            return
        now = datetime.datetime.now()
        day_str = now.strftime("%Y-%m-%d")
        ts = now.strftime("%H:%M:%S")
        cat = str(category or "系统").strip() or "系统"
        log_dir = get_log_dir()
        fp = log_dir / f"{_LOG_PREFIX}{day_str}.log"
        with _LOG_LOCK:
            with open(fp, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] [{cat}] {text}\n")
            if _CLEANED_DAY != day_str:
                _CLEANED_DAY = day_str
                cutoff = now.timestamp() - _RETENTION_DAYS * 86400
                for p in log_dir.glob(f"{_LOG_PREFIX}*.log"):
                    try:
                        if p.is_file() and p.stat().st_mtime < cutoff:
                            p.unlink()
                    except OSError:
                        pass
    except Exception:
        pass


def _tail_file(path: Path, max_lines: int) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if max_lines > 0:
            lines = lines[-max_lines:]
        return "\n".join(lines)
    except Exception:
        return ""


def get_latest_daily_log_path() -> Path | None:
    today = today_log_path()
    if today.is_file():
        return today
    log_dir = get_log_dir()
    cands = sorted(log_dir.glob(f"{_LOG_PREFIX}*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0] if cands else None


def tail_daily_log(max_lines: int = 300) -> str:
    fp = get_latest_daily_log_path()
    return _tail_file(fp, max_lines) if fp else ""


def tail_backend_log(max_lines: int = 60) -> str:
    return _tail_file(get_log_dir() / "backend.log", max_lines)


def list_daily_logs() -> list[dict]:
    log_dir = get_log_dir()
    out: list[dict] = []
    for p in sorted(log_dir.glob(f"{_LOG_PREFIX}*.log"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            st = p.stat()
            out.append({
                "name": p.name,
                "path": str(p.resolve()),
                "size_kb": round(st.st_size / 1024.0, 1),
            })
        except OSError:
            pass
    return out
