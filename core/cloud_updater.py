"""3.2V 云端检查更新、一键热升级、自动备份回退与诊断日志一键回传 GitHub 模块。

安全铁律：
- 仅通过白名单热更新代码与界面文件（app.py / build_info.py / core/ / static/ / prompts/ 等）；
- 绝不触碰本地 config.json、workspace/（所有账号 Cookie/数据库/素材/成片/音色/BGM）、logs/、bin/、.git/；
- 每次升级前自动备份旧代码到 update_backups/（保留最近 5 份），支持随时一键回退；
- 日志上传 GitHub Issues 前强制脱敏（正则 + config.json 中所有已存密钥值精准替换），绝不泄漏任何 API Key / Token / 密码 / Cookie。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

import build_info
from core.config import BASE_DIR, SECRET_CONFIG_KEYS, load_config
from core.runtime_log import append_runtime_log, tail_backend_log, tail_daily_log

REPO = getattr(build_info, "GITHUB_REPO", "c670752068-cell/ks-douyin-ai-video-factory")
BRANCH = getattr(build_info, "GITHUB_BRANCH", "main")
MAX_BACKUPS = 5

# 严格白名单：只允许热更新代码、提示词、界面与文档文件，绝不包含用户配置与数据
_ALLOWED_DIRS = ("core", "static", "prompts")
_ALLOWED_TOP_FILES = (
    "app.py",
    "build_info.py",
    "config.example.json",
    "requirements.txt",
    "README.md",
    "DESIGN.md",
    "AGENTS.md",
)
_IGNORED_NAMES = {"__pycache__", ".DS_Store", "Thumbs.db"}
_IGNORED_SUFFIXES = (".pyc", ".pyo", ".exe", ".dll", ".log")

_SECRET_REDACT_PATTERNS = (
    (re.compile(r"sk-sp-[A-Za-z0-9._-]{8,}"), "[REDACTED_KEY]"),
    (re.compile(r"sk-ws-[A-Za-z0-9._-]{8,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{16,}", re.I), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(
            r'("(?:api_key|dashscope_api_key|deepseek_api_key|siliconflow_api_key|bailian_tts_api_key|doubao_access_token|qwen_api_key|password|token|secret|cookie)"\s*:\s*")([^"]+)(")',
            re.I,
        ),
        r"\1[REDACTED]\3",
    ),
)


def _sp_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def find_gh_cli() -> Optional[str]:
    found = shutil.which("gh")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA") or ""
    candidates = [
        r"C:\Program Files\GitHub CLI\gh.exe",
        os.path.join(local_app, "Programs", "GitHub CLI", "gh.exe") if local_app else "",
        str(Path.home() / "scoop" / "shims" / "gh.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def backup_root_dir() -> Path:
    return BASE_DIR / "update_backups"


def _applied_state_file() -> Path:
    return backup_root_dir() / ".applied_state.json"


def _parse_version_from_text(text: str) -> str:
    m = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', str(text or ""))
    return m.group(1).strip() if m else ""


def _version_tuple(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(x) for x in nums) if nums else (0,)


def current_version() -> str:
    bi = BASE_DIR / "build_info.py"
    if bi.is_file():
        try:
            v = _parse_version_from_text(bi.read_text(encoding="utf-8", errors="ignore"))
            if v:
                return v
        except Exception:
            pass
    return str(getattr(build_info, "APP_VERSION", "") or "").strip() or "3.0"


def local_commit_sha() -> str:
    """优先读取本地最近一次热更新记录或 git HEAD 短提交号。"""
    st_file = _applied_state_file()
    if st_file.is_file():
        try:
            data = json.loads(st_file.read_text(encoding="utf-8"))
            if data.get("version") == current_version() and data.get("sha"):
                return str(data["sha"])[:7]
        except Exception:
            pass
    git_exe = shutil.which("git")
    if git_exe and (BASE_DIR / ".git").exists():
        try:
            proc = subprocess.run(
                [git_exe, "-C", str(BASE_DIR), "rev-parse", "--short=7", "HEAD"],
                capture_output=True,
                timeout=8,
                **_sp_kwargs(),
            )
            if proc.returncode == 0:
                return (proc.stdout or b"").decode("utf-8", "replace").strip()[:7]
        except Exception:
            pass
    return ""


def _run_gh(args: List[str], *, timeout: int = 30, binary: bool = False):
    gh = find_gh_cli()
    if not gh:
        raise RuntimeError("本机未检测到 GitHub CLI (gh.exe)，无法连接 GitHub 仓库。")
    proc = subprocess.run(
        [gh, *args],
        capture_output=True,
        timeout=timeout,
        **_sp_kwargs(),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
        low = err.lower()
        if "not logged" in low or "401" in err or "auth login" in low:
            raise RuntimeError("GitHub 登录已过期，请先在终端运行 `gh auth login --web` 登录后再试。")
        raise RuntimeError(f"连接 GitHub 失败：{err[:220]}")
    if binary:
        return proc.stdout or b""
    return (proc.stdout or b"").decode("utf-8", "replace")


def _get_repo_meta() -> Dict[str, Any]:
    try:
        raw = json.loads(_run_gh(["api", f"repos/{REPO}"], timeout=20))
        return {
            "is_private": bool(raw.get("private", False)),
            "html_url": str(raw.get("html_url") or f"https://github.com/{REPO}"),
            "default_branch": str(raw.get("default_branch") or BRANCH),
        }
    except Exception:
        return {
            "is_private": False,
            "html_url": f"https://github.com/{REPO}",
            "default_branch": BRANCH,
        }


def list_backups() -> List[Path]:
    broot = backup_root_dir()
    if not broot.is_dir():
        return []
    dirs = [p for p in broot.iterdir() if p.is_dir() and p.name.startswith("backup_")]
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return dirs


def list_backups_info() -> List[Dict[str, Any]]:
    res: List[Dict[str, Any]] = []
    for p in list_backups():
        ver = ""
        bi = p / "build_info.py"
        if bi.is_file():
            ver = _parse_version_from_text(bi.read_text(encoding="utf-8", errors="ignore"))
        res.append({
            "name": p.name,
            "version": ver,
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.stat().st_mtime)),
        })
    return res


def _prune_old_backups() -> None:
    for old in list_backups()[MAX_BACKUPS:]:
        try:
            shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass


def _copy_whitelisted_tree(src_root: Path, dst_root: Path) -> int:
    """仅复制白名单代码、界面与提示词文件，绝不覆盖任何本地配置、账号、日志或素材。"""
    dst_root.mkdir(parents=True, exist_ok=True)
    count = 0
    for fn in _ALLOWED_TOP_FILES:
        src_f = src_root / fn
        if src_f.is_file():
            shutil.copy2(src_f, dst_root / fn)
            count += 1
    for sub in _ALLOWED_DIRS:
        sub_dir = src_root / sub
        if not sub_dir.is_dir():
            continue
        for p in sub_dir.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(src_root)
            if any(part in _IGNORED_NAMES for part in rel.parts):
                continue
            if p.suffix.lower() in _IGNORED_SUFFIXES:
                continue
            out = dst_root / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)
            count += 1
    return count


def check_update() -> Dict[str, Any]:
    """检查 GitHub main 分支是否有新版本或新提交。"""
    cur = current_version()
    cur_sha = local_commit_sha()
    backups = list_backups_info()
    try:
        # 1) 拉取最近 5 条提交记录
        commits = json.loads(_run_gh(["api", f"repos/{REPO}/commits?sha={BRANCH}&per_page=5"], timeout=25))
        notes: List[str] = []
        remote_sha = ""
        for idx, c in enumerate(commits or []):
            sha = str(c.get("sha") or "")[:7]
            if idx == 0:
                remote_sha = sha
            msg = str(((c.get("commit") or {}).get("message")) or "").splitlines()[0].strip()
            dt = str((((c.get("commit") or {}).get("committer") or {}).get("date")) or "")[:10]
            if msg:
                notes.append(f"[{dt} {sha}] {msg}")

        # 2) 拉取远端 build_info.py（兼容尚未首次推送 build_info.py 的情况）
        remote_ver = ""
        try:
            raw_meta = json.loads(_run_gh(["api", f"repos/{REPO}/contents/build_info.py?ref={BRANCH}"], timeout=20))
            b64_content = str(raw_meta.get("content") or "")
            bi_text = base64.b64decode(b64_content).decode("utf-8", "replace")
            remote_ver = _parse_version_from_text(bi_text)
        except Exception:
            remote_ver = ""

        has_new_ver = bool(remote_ver) and (_version_tuple(remote_ver) > _version_tuple(cur))
        has_new_sha = bool(remote_sha and cur_sha and remote_sha != cur_sha and not (remote_ver and _version_tuple(remote_ver) < _version_tuple(cur)))
        has_update = has_new_ver or (has_new_sha and (not remote_ver or _version_tuple(remote_ver) >= _version_tuple(cur)))

        meta = _get_repo_meta()
        return {
            "ok": True,
            "has_update": has_update,
            "current_version": cur,
            "current_sha": cur_sha,
            "remote_version": remote_ver or cur,
            "remote_sha": remote_sha,
            "repo": REPO,
            "repo_url": meta["html_url"],
            "is_private": meta["is_private"],
            "notes": notes,
            "backups": backups,
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "has_update": False,
            "current_version": cur,
            "current_sha": cur_sha,
            "remote_version": "",
            "remote_sha": "",
            "repo": REPO,
            "repo_url": f"https://github.com/{REPO}",
            "is_private": False,
            "notes": [],
            "backups": backups,
            "error": str(exc),
        }


def apply_update(on_progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """下载 GitHub main 最新源码，自动备份当前代码后白名单热升级（绝不动本地账号/密钥/配置/素材）。"""
    notify = on_progress if callable(on_progress) else (lambda _msg: None)
    cur = current_version()
    try:
        notify("1/4 正在从 GitHub 下载最新版源码…")
        tar_bytes = _run_gh(["api", f"repos/{REPO}/tarball/{BRANCH}"], timeout=120, binary=True)
        if not tar_bytes or len(tar_bytes) < 1024:
            raise RuntimeError("下载到的更新包为空或损坏。")

        with tempfile.TemporaryDirectory(prefix="dh_fcs_update_") as td:
            td_path = Path(td)
            tgz = td_path / "repo.tar.gz"
            tgz.write_bytes(tar_bytes)

            notify("2/4 正在解压并校验代码完整性…")
            extract_dir = td_path / "extracted"
            with tarfile.open(tgz, "r:gz") as tf:
                try:
                    tf.extractall(extract_dir, filter="data")
                except TypeError:
                    tf.extractall(extract_dir)

            src_root: Optional[Path] = None
            remote_sha = ""
            for top in extract_dir.iterdir():
                if top.is_dir() and (top / "app.py").is_file():
                    src_root = top
                    m_sha = re.search(r"-([0-9a-f]{7,40})$", top.name)
                    if m_sha:
                        remote_sha = m_sha.group(1)[:7]
                    break
            if src_root is None or not (src_root / "static" / "index.html").is_file():
                raise RuntimeError("更新包结构异常：未找到 app.py 或 static/index.html。")

            bi_file = src_root / "build_info.py"
            new_ver = (
                _parse_version_from_text(bi_file.read_text(encoding="utf-8", errors="ignore"))
                if bi_file.is_file()
                else cur
            ) or cur

            stage_dir = td_path / "staged"
            updated_count = _copy_whitelisted_tree(src_root, stage_dir)
            if updated_count < 5 or not (stage_dir / "app.py").is_file() or not (stage_dir / "core" / "config.py").is_file():
                raise RuntimeError("更新包缺少核心程序文件，已中止覆盖以保护本地软件。")

            notify("3/4 正在备份当前版本代码（保留最近 5 份，支持随时一键回退）…")
            broot = backup_root_dir()
            broot.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            backup_dir = broot / f"backup_v{cur}_{stamp}"
            _copy_whitelisted_tree(BASE_DIR, backup_dir)
            _prune_old_backups()

            notify("4/4 正在写入新版代码与界面（绝不碰本地账号、设置、账本与素材）…")
            _copy_whitelisted_tree(stage_dir, BASE_DIR)

            try:
                _applied_state_file().write_text(
                    json.dumps(
                        {
                            "version": new_ver,
                            "sha": remote_sha,
                            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass

            msg = f"已成功升级：{cur}V → {new_ver}V（更新 {updated_count} 个代码文件，本地账号与数据完好无损）"
            append_runtime_log("系统", f"⚡ 云端热升级完成：{msg}")
            return {
                "ok": True,
                "old_version": cur,
                "new_version": new_ver,
                "remote_sha": remote_sha,
                "updated_count": updated_count,
                "backup_dir": str(backup_dir),
                "backups": list_backups_info(),
                "message": msg,
            }
    except Exception as exc:
        err = f"升级失败：{exc}"
        append_runtime_log("系统", f"❌ 云端热升级失败：{err}")
        return {
            "ok": False,
            "old_version": cur,
            "new_version": "",
            "remote_sha": "",
            "updated_count": 0,
            "backup_dir": "",
            "backups": list_backups_info(),
            "message": err,
        }


def rollback_last_backup() -> Dict[str, Any]:
    """回退到最近一次升级前自动备份的代码版本（不碰用户数据）。"""
    backups = list_backups()
    if not backups:
        return {"ok": False, "message": "暂无可回退的备份版本。"}
    latest = backups[0]
    try:
        count = _copy_whitelisted_tree(latest, BASE_DIR)
        bi = latest / "build_info.py"
        ver = _parse_version_from_text(bi.read_text(encoding="utf-8", errors="ignore")) if bi.is_file() else current_version()
        try:
            if _applied_state_file().is_file():
                _applied_state_file().unlink()
        except Exception:
            pass
        msg = f"已回退到备份 {latest.name}（恢复 {count} 个代码文件，版本 {ver}V），重启服务后生效。"
        append_runtime_log("系统", f"↩ {msg}")
        return {
            "ok": True,
            "version": ver,
            "backup_name": latest.name,
            "backups": list_backups_info(),
            "message": msg,
        }
    except Exception as exc:
        return {"ok": False, "message": f"回退失败：{exc}"}


# --- 桌面程序（exe）更换：代码热升级不碰 exe，这里单独比对指纹、校验后替换 ---
def _launcher_info() -> tuple[str, str]:
    text = (BASE_DIR / "build_info.py").read_text(encoding="utf-8", errors="ignore")
    exe = re.search(r'LAUNCHER_EXE\s*=\s*"([^"/\\\\]+\.exe)"', text)
    sha = re.search(r'LAUNCHER_SHA256\s*=\s*"([0-9a-f]{64})"', text)
    return (exe.group(1) if exe else ""), (sha.group(1) if sha else "")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def launcher_outdated() -> bool:
    """当前代码需要的桌面程序，和文件夹里的 exe 不一致时返回 True（仅 Windows）。"""
    if os.name != "nt":
        return False
    try:
        name, sha = _launcher_info()
        exe = BASE_DIR / name
        return bool(name and sha) and (not exe.is_file() or _file_sha256(exe) != sha)
    except OSError:
        return False


def replace_launcher(data: bytes) -> Path:
    """校验指纹后替换 exe。正在运行的 exe 不能覆盖但可以改名，所以先改名再放新的。"""
    name, sha = _launcher_info()
    if not name or not sha:
        raise RuntimeError("版本信息里没有桌面程序的指纹。")
    if hashlib.sha256(data).hexdigest() != sha:
        raise RuntimeError("下载的桌面程序和当前版本对不上，请先点「检查更新」升级到最新版再试。")
    exe = BASE_DIR / name
    old, new = exe.with_suffix(".old.exe"), exe.with_suffix(".new.exe")
    new.write_bytes(data)
    if old.exists():
        old.unlink()
    if exe.exists():
        exe.rename(old)
    try:
        new.rename(exe)
    except OSError:
        if old.exists():
            old.rename(exe)
        raise
    return exe


def update_launcher() -> Dict[str, Any]:
    try:
        name, _ = _launcher_info()
        data = _run_gh(
            ["api", f"repos/{REPO}/contents/{quote(name)}?ref={BRANCH}", "-H", "Accept: application/vnd.github.raw"],
            timeout=120,
            binary=True,
        )
        exe = replace_launcher(data)
        subprocess.Popen([str(exe)], cwd=str(BASE_DIR), close_fds=True)
        append_runtime_log("系统", "✅ 桌面程序已更换为新版")
        return {"ok": True, "message": "新窗口正在打开，这个旧窗口可以关掉了。"}
    except PermissionError:
        return {"ok": False, "message": "旧的桌面程序正被占用。请右键右下角图标退出软件，重新打开后再点一次。"}
    except Exception as exc:
        return {"ok": False, "message": f"更换桌面程序失败：{exc}"}


def schedule_backend_restart() -> None:
    """平滑重启后台 FastAPI 服务，让当前桌面窗口自动无缝加载新版代码。"""
    app_py = str((BASE_DIR / "app.py").resolve())
    py_exe = sys.executable
    old_pid = os.getpid()
    helper = (
        "import os, subprocess, sys, time\n"
        "old_pid = int(sys.argv[1])\n"
        "py_exe = sys.argv[2]\n"
        "app_py = sys.argv[3]\n"
        "cwd = sys.argv[4]\n"
        "for _ in range(30):\n"
        "    try:\n"
        "        os.kill(old_pid, 0)\n"
        "    except OSError:\n"
        "        break\n"
        "    time.sleep(0.2)\n"
        "time.sleep(0.4)\n"
        "env = os.environ.copy()\n"
        "env['NO_BROWSER'] = '1'\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0\n"
        "subprocess.Popen([py_exe, app_py], cwd=cwd, env=env, creationflags=flags)\n"
    )
    env = os.environ.copy()
    env["NO_BROWSER"] = "1"
    kwargs: Dict[str, Any] = {"cwd": str(BASE_DIR), "env": env}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([py_exe, "-c", helper, str(old_pid), py_exe, app_py, str(BASE_DIR)], **kwargs)


def redact_secrets(text: str, extra_secrets: Optional[List[str]] = None) -> str:
    """上传日志前强制脱敏：正则 + config.json 中所有已存密钥值精准替换。"""
    out = str(text or "")
    # 1) 精准替换 config.json 中保存的实际密钥值（避免任何非常规格式泄漏）
    secret_vals: List[str] = list(extra_secrets or [])
    try:
        cfg = load_config()
        for k in SECRET_CONFIG_KEYS:
            val = str(cfg.get(k) or "").strip()
            if len(val) >= 6:
                secret_vals.append(val)
    except Exception:
        pass
    for sv in sorted(set(secret_vals), key=len, reverse=True):
        if sv and len(sv) >= 6:
            out = out.replace(sv, "[REDACTED_SECRET]")

    # 2) 通用密钥/Token 正则脱敏
    for pat, repl in _SECRET_REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def list_recent_log_issues(limit: int = 8) -> Dict[str, Any]:
    """拉取最近回传到 GitHub Issues 的日志列表，方便快速查看或复制链接。"""
    try:
        raw = json.loads(
            _run_gh(
                [
                    "issue",
                    "list",
                    "--repo",
                    REPO,
                    "--state",
                    "all",
                    "--limit",
                    str(max(1, min(20, limit))),
                    "--json",
                    "number,title,url,state,createdAt",
                ],
                timeout=20,
            )
        )
        items = []
        for it in raw or []:
            items.append({
                "number": it.get("number"),
                "title": str(it.get("title") or ""),
                "url": str(it.get("url") or ""),
                "state": str(it.get("state") or ""),
                "created_at": str(it.get("createdAt") or "")[:19].replace("T", " "),
            })
        return {"ok": True, "repo": REPO, "items": items}
    except Exception as exc:
        return {"ok": False, "repo": REPO, "items": [], "error": str(exc)}


def upload_diagnostic_log(
    note: str = "",
    *,
    memory_log: str = "",
    tab_label: str = "",
    runtime_summary: str = "",
    max_lines: int = 260,
) -> Dict[str, Any]:
    """把脱敏后的运行状态 + 每日落盘日志 + 当前内存日志 + backend.log 上传到 GitHub Issues。"""
    cur = current_version()
    cur_sha = local_commit_sha()
    day_str = time.strftime("%Y-%m-%d")
    hm_str = time.strftime("%H:%M")

    file_log = tail_daily_log(max_lines)
    mem_tail = "\n".join(str(memory_log or "").splitlines()[-max_lines:]).strip()
    backend_tail = tail_backend_log(60)

    header_lines = [
        f"- 软件：`{getattr(build_info, 'APP_NAME', '带货发财树 AI')} {cur}V`" + (f" (`{cur_sha}`)" if cur_sha else ""),
        f"- 时间：`{time.strftime('%Y-%m-%d %H:%M:%S')}`",
    ]
    if runtime_summary.strip():
        header_lines.append(runtime_summary.strip())

    sections: List[str] = [
        "### 运行状态摘要",
        "\n".join(header_lines),
    ]
    if str(note or "").strip():
        sections.extend(["", "### 用户说明", str(note).strip()])

    if mem_tail:
        tab_title = f"（当前页签：{tab_label}）" if tab_label else ""
        sections.extend([
            "",
            f"### 实时界面日志{tab_title}（最多 {max_lines} 行，已自动脱敏）",
            "```text",
            mem_tail,
            "```",
        ])

    if file_log:
        sections.extend([
            "",
            f"### 今日落盘日志（最多 {max_lines} 行，已自动脱敏）",
            "```text",
            file_log,
            "```",
        ])
    elif not mem_tail:
        sections.extend([
            "",
            "### 最近运行日志",
            "```text",
            "（暂无运行日志）",
            "```",
        ])

    if backend_tail:
        sections.extend([
            "",
            "### 后台引擎 backend.log（末尾 60 行）",
            "```text",
            backend_tail,
            "```",
        ])

    body = redact_secrets("\n".join(sections))
    if len(body) > 55000:
        body = body[:54800] + "\n...（日志过长已截断）\n```"

    short_note = re.sub(r"\s+", " ", str(note or "").strip())[:32]
    title = f"[日志回传 {cur}V] {day_str} {hm_str}" + (f" - {short_note}" if short_note else "")

    try:
        meta = _get_repo_meta()
        with tempfile.TemporaryDirectory(prefix="dh_fcs_log_up_") as td:
            body_file = Path(td) / "issue_body.md"
            body_file.write_text(body, encoding="utf-8")
            url = _run_gh(
                ["issue", "create", "--repo", REPO, "--title", title, "--body-file", str(body_file)],
                timeout=35,
            ).strip()
        m = re.search(r"/issues/(\d+)", url)
        issue_no = f"#{m.group(1)}" if m else ""
        copy_text = f"请查看带货发财树回传日志 {issue_no}：{url}".strip()
        append_runtime_log("系统", f"☁ 诊断日志已回传 GitHub：{issue_no} {url}")
        return {
            "ok": True,
            "url": url,
            "issue_no": issue_no,
            "title": title,
            "repo": REPO,
            "is_private": meta["is_private"],
            "copy_text": copy_text,
            "message": f"日志已回传到 GitHub {issue_no}（已自动脱敏，不含任何密钥）",
        }
    except Exception as exc:
        err = f"日志回传失败：{exc}"
        append_runtime_log("系统", f"❌ {err}")
        return {
            "ok": False,
            "url": "",
            "issue_no": "",
            "title": title,
            "repo": REPO,
            "is_private": False,
            "copy_text": "",
            "message": err,
        }


class UpdateManager:
    """管理后台热升级异步状态，避免前端阻塞。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.updating = False
        self.progress = ""
        self.last_result: Optional[Dict[str, Any]] = None

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "updating": self.updating,
                "progress": self.progress,
                "last_result": self.last_result,
                "current_version": current_version(),
                "current_sha": local_commit_sha(),
                "backups": list_backups_info(),
            }

    def start_upgrade(self) -> Dict[str, Any]:
        with self._lock:
            if self.updating:
                return {"ok": False, "error": "正在升级中，请稍候…"}
            self.updating = True
            self.progress = "正在准备从 GitHub 下载最新版…"
            self.last_result = None

        def _worker() -> None:
            def _on_prog(msg: str) -> None:
                with self._lock:
                    self.progress = msg

            res = apply_update(on_progress=_on_prog)
            with self._lock:
                self.last_result = res
                self.progress = res.get("message") or ""
                self.updating = False

        threading.Thread(target=_worker, daemon=True, name="dh-fcs-upgrade").start()
        return {"ok": True}


update_manager = UpdateManager()
