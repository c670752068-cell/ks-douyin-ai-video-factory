"""生成一组简单的示意素材（画出来的白色陶瓷杯），测试用，不含任何真实视频。"""
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 540, 960


def _cup(d, x, y, k, color="#f5f5f0"):
    d.ellipse([x + 150 * k, y + 50 * k, x + 260 * k, y + 190 * k], outline=color, width=int(24 * k))
    d.rounded_rectangle([x, y, x + 200 * k, y + 240 * k], radius=int(30 * k), fill=color)
    d.ellipse([x, y - 25 * k, x + 200 * k, y + 25 * k], fill="#d8d4c8")


def _frame(kind):
    im = Image.new("RGB", (W, H), "#8a6f56")
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, 520], fill="#d9e4ea")
    font = ImageFont.load_default(size=44)
    if kind == "desk":
        d.rectangle([40, 380, 300, 560], fill="#30343a")
        _cup(d, 310, 520, 0.8)
    elif kind == "pour":
        d.rectangle([240, 60, 275, 470], fill="#6b3f1d")
        _cup(d, 150, 470, 1.1)
        d.ellipse([158, 450, 362, 490], fill="#6b3f1d")
    elif kind == "handle":
        _cup(d, -60, 220, 2.0)
    elif kind == "steam":
        _cup(d, 150, 520, 1.1)
        for i in range(3):
            d.arc([190 + i * 50, 330, 240 + i * 50, 480], 90, 270, fill="white", width=8)
    elif kind == "box":
        d.rectangle([90, 380, 450, 760], fill="#c79a63", outline="#7a5a33", width=8)
        _cup(d, 180, 470, 0.8)
    elif kind == "row":
        for i, c in enumerate(["#f5f5f0", "#a9c7b0", "#e7b7a4"]):
            _cup(d, 20 + i * 170, 520, 0.6, c)
    elif kind == "watermark":
        _cup(d, 150, 480, 1.1)
        d.text((20, 40), "TikTok  @someone_shop", font=font, fill="white", stroke_width=3, stroke_fill="black")
    return im


def make(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    for name, kinds in {"01": ["desk", "pour", "handle"], "02": ["steam", "box"], "03": ["row", "watermark"]}.items():
        args, labels = [], ""
        for i, k in enumerate(kinds):
            p = folder / f"_{k}.png"
            _frame(k).save(p)
            args += ["-loop", "1", "-t", "4", "-i", str(p)]
            labels += f"[{i}:v]"
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", *args, "-f", "lavfi", "-t", str(4 * len(kinds)), "-i", "anullsrc=r=44100:cl=stereo",
             "-filter_complex", f"{labels}concat=n={len(kinds)}:v=1:a=0,fps=30,format=yuv420p[v]", "-map", "[v]", "-map", f"{len(kinds)}:a",
             "-shortest", "-c:v", "libx264", "-preset", "veryfast", str(folder / f"{name}.mp4")],
            check=True,
        )
        for k in kinds:
            (folder / f"_{k}.png").unlink()
