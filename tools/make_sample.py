"""生成合成测试页，用于验证流水线的几何正确性。

不依赖任何外部素材：画气泡、竖排日文、网点背景、画面上的拟声词。
用法：python tools/make_sample.py [输出目录]
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

W, H = 900, 1300
FONT_CANDIDATES = [
    "C:/Windows/Fonts/YuGothM.ttc",
    "C:/Windows/Fonts/msgothic.ttc",
    "C:/Windows/Fonts/meiryo.ttc",
    "C:/Windows/Fonts/msyh.ttc",
]


def jp_font(size: int) -> ImageFont.FreeTypeFont:
    for p in FONT_CANDIDATES:
        if Path(p).is_file():
            return ImageFont.truetype(p, size)
    raise SystemExit("找不到日文字体")


def screentone(size: tuple[int, int], density: int = 5) -> Image.Image:
    w, h = size
    arr = np.full((h, w, 3), 255, np.uint8)
    for y in range(0, h, density):
        for x in range(0, w, density):
            if (x + y) % (density * 2) == 0:
                arr[y:y + 2, x:x + 2] = 60
    return Image.fromarray(arr)


def draw_vertical_text(d: ImageDraw.ImageDraw, text: str, cx: int, top: int, size: int, cols: int = 1):
    font = jp_font(size)
    gap = int(size * 1.15)
    per_col = max(1, int((len(text) + cols - 1) / cols))
    for ci in range(cols):
        seg = text[ci * per_col:(ci + 1) * per_col]
        x = cx + (cols - 1) * gap / 2 - ci * gap
        for ri, ch in enumerate(seg):
            d.text((x, top + ri * gap), ch, font=font, fill=(20, 20, 20), anchor="mm")


def bubble(d, box, fill=(255, 255, 255), outline=(10, 10, 10), width=4):
    d.ellipse(box, fill=fill, outline=outline, width=width)
    # 尾巴
    x0, y0, x1, y1 = box
    cx = (x0 + x1) // 2
    d.polygon([(cx - 30, y1 - 20), (cx + 20, y1 - 10), (cx - 15, y1 + 55)], fill=fill, outline=outline)


def make_page(seed: int = 0) -> Image.Image:
    rnd = random.Random(seed)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    # 画格边框
    d.rectangle([20, 20, W - 20, 640], outline=(0, 0, 0), width=3)
    d.rectangle([20, 660, W - 20, H - 20], outline=(0, 0, 0), width=3)

    # 上半：网点背景 + 两个气泡
    tone = screentone((W - 50, 610), 5)
    img.paste(tone, (25, 25))
    d = ImageDraw.Draw(img)
    d.rectangle([20, 20, W - 20, 640], outline=(0, 0, 0), width=3)

    bubble(d, (90, 90, 430, 330))
    draw_vertical_text(d, "おまえは本当に人間なのか", 260, 130, 34, cols=2)

    bubble(d, (470, 120, 810, 320))
    draw_vertical_text(d, "ああ、そうだ", 640, 160, 36, cols=2)

    # 尾部小气泡
    bubble(d, (140, 400, 400, 560))
    draw_vertical_text(d, "信じられない", 270, 440, 32, cols=1)

    # 画面上的拟声词（不该被处理）
    f = jp_font(58)
    d.text((560, 460), "ドドド", font=f, fill=(230, 230, 230), stroke_width=3, stroke_fill=(0, 0, 0))

    # 下半：矩形旁白框
    d.rectangle([60, 720, 560, 880], fill="white", outline=(0, 0, 0), width=4)
    draw_vertical_text(d, "その夜、街は静かに眠っていた", 310, 750, 26, cols=3)

    bubble(d, (380, 950, 830, 1230))
    draw_vertical_text(d, "明日また会おうぜ", 605, 1000, 40, cols=2)

    return img


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("samples")
    out.mkdir(parents=True, exist_ok=True)
    for i in range(2):
        p = out / f"page{i + 1:03d}.jpg"
        make_page(i).save(p, quality=95)
        print("wrote", p)


if __name__ == "__main__":
    main()
