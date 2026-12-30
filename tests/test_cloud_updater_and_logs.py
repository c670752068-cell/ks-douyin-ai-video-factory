import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi.testclient import TestClient

import app as app_mod
from core import cloud_updater, runtime_log


def test_redact_secrets_masks_patterns_and_extra_values():
    raw = (
        "dashscope=sk-sp-abc1234567890xyz "
        "dotted=sk-sp-H.IMXXPD.aMiF.FakeTokenValue1234567890 "
        "openai=sk-1234567890abcdef1234 "
        "gemini=AIzaSyDummyKeyValue1234567890abcd "
        "gh=ghp_1234567890abcdefghij "
        "auth=Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 "
        '{"doubao_access_token": "my_secret_doubao_token_999"} '
        "custom=SUPER_CUSTOM_TOKEN_XYZ"
    )
    redacted = cloud_updater.redact_secrets(raw, extra_secrets=["SUPER_CUSTOM_TOKEN_XYZ"])
    assert "sk-sp-abc1234567890xyz" not in redacted
    assert "sk-sp-H.IMXXPD.aMiF.FakeTokenValue1234567890" not in redacted
    assert "FakeTokenValue1234567890" not in redacted
    assert "sk-1234567890abcdef1234" not in redacted
    assert "AIzaSyDummyKeyValue1234567890abcd" not in redacted
    assert "ghp_1234567890abcdefghij" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
    assert "my_secret_doubao_token_999" not in redacted
    assert "SUPER_CUSTOM_TOKEN_XYZ" not in redacted
    assert "[REDACTED" in redacted


def test_whitelisted_copy_never_touches_user_data(tmp_path: Path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "core").mkdir(parents=True)
    (src / "static").mkdir(parents=True)
    (src / "workspace").mkdir(parents=True)
    (src / "app.py").write_text("# new app\n", encoding="utf-8")
    (src / "build_info.py").write_text('APP_VERSION = "9.9"\n', encoding="utf-8")
    (src / "core" / "hello.py").write_text("x = 1\n", encoding="utf-8")
    (src / "static" / "index.html").write_text("<html></html>", encoding="utf-8")
    # Forbidden files in src must never be copied
    (src / "config.json").write_text('{"dashscope_api_key": "BAD"}', encoding="utf-8")
    (src / "workspace" / "secret.db").write_text("BAD", encoding="utf-8")

    # Existing user data in dst must survive untouched
    (dst / "workspace").mkdir(parents=True)
    (dst / "config.json").write_text('{"dashscope_api_key": "USER_KEEP"}', encoding="utf-8")
    (dst / "workspace" / "user_cookie.txt").write_text("KEEP_COOKIE", encoding="utf-8")

    count = cloud_updater._copy_whitelisted_tree(src, dst)
    assert count == 4
    assert (dst / "app.py").read_text(encoding="utf-8") == "# new app\n"
    assert (dst / "core" / "hello.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (dst / "config.json").read_text(encoding="utf-8") == '{"dashscope_api_key": "USER_KEEP"}'
    assert (dst / "workspace" / "user_cookie.txt").read_text(encoding="utf-8") == "KEEP_COOKIE"
    assert not (dst / "workspace" / "secret.db").exists()


def test_version_parsing_and_comparison():
    assert cloud_updater._parse_version_from_text('APP_VERSION = "3.2"') == "3.2"
    assert cloud_updater._version_tuple("3.10") > cloud_updater._version_tuple("3.2")
    assert cloud_updater._version_tuple("3.2.1") > cloud_updater._version_tuple("3.2")


def test_daily_log_append_and_api_routes():
    runtime_log.append_runtime_log("测试", "单元测试落盘日志检查")
    tail = runtime_log.tail_daily_log(50)
    assert "单元测试落盘日志检查" in tail

    client = TestClient(app_mod.app)
    env_r = client.get("/api/env")
    assert env_r.status_code == 200
    env_j = env_r.json()
    assert env_j["app_version"] == cloud_updater.current_version()
    assert env_j["github_repo"] == cloud_updater.REPO

    logs_r = client.get("/api/logs/recent")
    assert logs_r.status_code == 200
    assert logs_r.json()["ok"] is True
    assert "单元测试落盘日志检查" in logs_r.json()["daily_log"]

    exp_r = client.get("/api/logs/export?tab=daily")
    assert exp_r.status_code == 200
    assert "带货发财树 AI" in exp_r.text

    upd_st = client.get("/api/update/status")
    assert upd_st.status_code == 200
    assert upd_st.json()["ok"] is True
