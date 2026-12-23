"""调用官方「反重力」命令行 agy（Google Antigravity CLI）。

只用官方支持的用法：原版 agy + 无界面模式（agy -p）。登录由 agy 自己完成并保存，
本软件不读取、不保存、不转发任何 Google 登录凭证，也不会自动切换账号。
"""
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

INSTALL_HINT = "irm https://antigravity.google/cli/install.ps1 | iex"
DEFAULT_MODEL = "gemini-helium-medium"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


class AntigravityError(RuntimeError):
    """反重力不可用（未安装、未登录、额度用完、超时等），kind 供界面区分。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def find_agy() -> str:
    hit = shutil.which("agy")
    if hit:
        return hit
    names = []
    if os.environ.get("LOCALAPPDATA"):
        names.append(Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe")
    names.append(Path.home() / ".local" / "bin" / "agy")
    for p in names:
        if p.is_file():
            return str(p)
    return ""


def _run(args: List[str], timeout: float, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    exe = find_agy()
    if not exe:
        raise AntigravityError("not_installed", "这台电脑还没安装反重力命令行（agy）")
    try:
        return subprocess.run(
            [exe, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as e:
        raise AntigravityError("timeout", f"反重力 {int(timeout)} 秒内没有返回结果") from e
    except OSError as e:
        raise AntigravityError("failed", f"反重力启动失败：{e}") from e


def is_signed_in() -> bool:
    return _run(["login", "--status"], timeout=30).returncode == 0


def get_status() -> Dict[str, Any]:
    """安装、登录、额度和可选模型，给设置页显示。"""
    out: Dict[str, Any] = {"installed": bool(find_agy()), "signed_in": False, "account": "", "quota": [], "models": [], "install_cmd": INSTALL_HINT}
    if not out["installed"]:
        return out
    try:
        # 查模型列表要好几秒，三个查询同时跑
        with ThreadPoolExecutor(max_workers=3) as ex:
            f_login = ex.submit(_run, ["login", "--status"], 30)
            f_usage = ex.submit(_run, ["usage", "--json"], 40)
            f_models = ex.submit(_run, ["models"], 40)
        st = f_login.result()
        out["signed_in"] = st.returncode == 0
        if not out["signed_in"]:
            return out
        for word in (st.stdout + " " + st.stderr).split():
            if "@" in word:
                out["account"] = word.strip("().,")
                break
        usage = json.loads(f_usage.result().stdout or "{}")
        for g in (((usage.get("command") or {}).get("data") or {}).get("groups") or []):
            if "gemini" not in str(g.get("name", "")).lower():
                continue
            for b in g.get("buckets") or []:
                frac = b.get("remaining_fraction")
                if frac is not None:
                    out["quota"].append({
                        "window": str(b.get("window") or ""),
                        "remaining_pct": int(round(float(frac) * 100)),
                        "reset_time": str(b.get("reset_time") or ""),
                    })
        for line in f_models.result().stdout.splitlines():
            parts = line.strip().split(None, 1)
            if parts and parts[0].startswith("gemini-") and "orchestrator" not in parts[0]:
                out["models"].append({"id": parts[0], "name": parts[1].strip() if len(parts) > 1 else parts[0]})
    except (AntigravityError, ValueError) as e:
        out["error"] = str(e)[:200]
    return out


def open_login(switch_account: bool = False) -> Dict[str, Any]:
    """打开官方登录流程（浏览器里登录 Google 账号）。switch_account=True 时先退出当前账号。"""
    exe = find_agy()
    if not exe:
        return {"ok": False, "error": "这台电脑还没安装反重力命令行（agy）"}
    if switch_account:
        _run(["logout"], timeout=30)
    kwargs: Dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = _NEW_CONSOLE
    else:
        kwargs.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen([exe, "login"], **kwargs)
    return {"ok": True}


def _classify(text: str) -> str:
    low = text.lower()
    if "authentication required" in low or "not signed in" in low or "please sign in" in low:
        return "not_signed_in"
    if "terms of service" in low or "disabled in this account" in low:
        return "account_disabled"
    if "quota" in low or "resource_exhausted" in low or "rate limit" in low or "limit reached" in low or "429" in low:
        return "quota"
    if "location is not supported" in low or "not available in your" in low:
        return "region"
    return "failed"


_KIND_TEXT = {
    "not_signed_in": "反重力还没登录，请在设置里点「登录反重力」",
    "account_disabled": "这个 Google 账号的反重力被停用了，请到反重力里申诉或换一个账号登录",
    "quota": "反重力的 Gemini 额度用完了，等额度恢复后再用",
    "region": "当前网络所在地区用不了反重力",
}


def run_json_task(prompt: str, schema: Dict[str, Any], work_dir: Path, model: str = "", timeout: float = 420.0) -> Dict[str, Any]:
    """在 work_dir 里跑一次任务，让 agy 看目录里的文件并按 schema 返回 JSON。"""
    schema_path = work_dir / "schema.json"
    schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
    res = _run(
        [
            "-p", prompt,
            "--output-format", "json",
            "--json-schema", str(schema_path),
            "--model", model or DEFAULT_MODEL,
            "--print-timeout", f"{int(timeout)}s",
            "--disable-slash-commands",
        ],
        timeout=timeout + 30,
        cwd=work_dir,
    )
    env: Dict[str, Any] = {}
    try:
        env = json.loads(res.stdout or "{}")
    except ValueError:
        pass
    data = env.get("structured_output")
    if res.returncode == 0 and env.get("status") == "SUCCESS" and isinstance(data, dict):
        return data
    raw = f"{env.get('error') or ''} {res.stderr or ''}".strip()
    kind = _classify(raw)
    if kind == "failed" and "auto-denied" in raw:
        raise AntigravityError(kind, "反重力想用没授权的工具，被它自己的安全限制拦下了，请重试")
    raise AntigravityError(kind, _KIND_TEXT.get(kind) or f"反重力没有返回可用结果：{raw[-200:] or '空输出'}")
