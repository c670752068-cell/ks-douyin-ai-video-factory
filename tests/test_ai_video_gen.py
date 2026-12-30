import subprocess
import sys
from pathlib import Path

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi.testclient import TestClient

import app as app_mod
from core import ai_video_gen
from core.ffmpeg_utils import get_ffmpeg_path
from core.file_workflow import list_images
from core.pipeline import job_manager


def _make_img(path: Path, color=(200, 140, 100)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), color).save(path, format="JPEG", quality=85)
    return path


def _make_vid(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            get_ffmpeg_path(),
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=360x640:d=2:r=24",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        capture_output=True,
        check=True,
    )
    return path


def test_resolve_api_root_and_param_clamping():
    assert ai_video_gen.resolve_video_synth_api_root("sk-sp-abc") == "https://token-plan.maas.qianwenaiapi.com/api/v1"
    assert ai_video_gen.resolve_video_synth_api_root("sk-ws-abc") == "https://maas.qianwenaiapi.com/api/v1"
    assert ai_video_gen.resolve_video_synth_api_root("sk-abc") == "https://dashscope.aliyuncs.com/api/v1"

    p_wan = ai_video_gen.normalize_video_gen_params({"ai_video_model": "wan3.0-video", "ai_video_duration": 45, "ai_video_resolution": "1080p"})
    assert p_wan["model"] == "wan3.0-video"
    assert p_wan["duration"] == 30
    assert p_wan["resolution"] == "1080P"

    p_hw = ai_video_gen.normalize_video_gen_params({"ai_video_model": "happywan", "ai_video_duration": 45, "ai_video_ratio": "9:16"})
    assert p_hw["model"] == "happywan"
    assert p_hw["duration"] == 45

    p_auto = ai_video_gen.normalize_video_gen_params({"ai_video_model": "happywan", "ai_video_duration": -1})
    assert p_auto["duration"] == -1


def test_auto_detect_images_and_videos_in_folder(tmp_path: Path):
    # Video + same-stem cover + 2 standalone product images
    _make_vid(tmp_path / "10088_蓝牙键盘.mp4")
    _make_img(tmp_path / "10088_蓝牙键盘.jpg")  # cover for video -> excluded from standalone images
    _make_img(tmp_path / "紫薯芋圆_正面.jpg")
    _make_img(tmp_path / "紫薯芋圆_特写.png")

    standalone = list_images(tmp_path, include_subfolders=False, exclude_video_covers=True)
    assert [p.name for p in standalone] == ["紫薯芋圆_正面.jpg", "紫薯芋圆_特写.png"]

    # Grouped images: 1 video unit + 1 grouped image unit = 2 units
    units_grouped, raw_vids = job_manager.scan_work_folder(
        work_folder=tmp_path,
        include_subfolders=False,
        batch_mode="ai_video_gen",
        variants_per_item=1,
        group_images=True,
    )
    assert len(raw_vids) == 1
    assert len(units_grouped) == 2
    vid_u = [u for u in units_grouped if u["media_kind"] == "video"][0]
    img_u = [u for u in units_grouped if u["media_kind"] == "image"][0]
    assert len(vid_u["images"]) == 1  # cover attached!
    assert len(img_u["images"]) == 2

    # Per-image mode: 1 video unit + 2 image units = 3 units
    units_each, _ = job_manager.scan_work_folder(
        work_folder=tmp_path,
        include_subfolders=False,
        batch_mode="ai_video_gen",
        variants_per_item=1,
        group_images=False,
    )
    assert len(units_each) == 3

    # /api/scan reports both video & standalone image counts
    client = TestClient(app_mod.app)
    r = client.post("/api/scan", json={"work_folder": str(tmp_path), "batch_mode": "ai_video_gen", "include_subfolders": False})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True
    assert j["videos"] == 1
    assert j["images"] == 2
    assert j["tasks"] == 2


def test_media_encoders_and_url_extractor(tmp_path: Path):
    img_p = _make_img(tmp_path / "item.jpg")
    vid_p = _make_vid(tmp_path / "clip.mp4")

    img_uri = ai_video_gen.encode_image_data_uri(img_p)
    assert img_uri.startswith("data:image/jpeg;base64,")

    vid_uri = ai_video_gen.encode_video_ref_data_uri(vid_p, tmp_path / "ref_work")
    assert vid_uri is not None and vid_uri.startswith("data:video/mp4;base64,")

    kfs = ai_video_gen.extract_video_keyframe_data_uris(vid_p, tmp_path / "kf_work", count=2)
    assert len(kfs) == 2 and all(u.startswith("data:image/jpeg;base64,") for u in kfs)

    assert ai_video_gen._extract_video_url_from_task({"output": {"video_url": "https://example.com/a.mp4"}}) == "https://example.com/a.mp4"
    assert ai_video_gen._extract_video_url_from_task({"output": {"results": [{"url": "https://example.com/b.mp4"}]}}) == "https://example.com/b.mp4"
