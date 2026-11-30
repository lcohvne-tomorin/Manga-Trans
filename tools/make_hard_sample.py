"""生成一张"密集线稿"测试页，专门用来验证误检。

线稿会把画面分割成一堆封闭白区，这正是检测器容易误判成气泡的场景。
用法：python tools/make_hard_sample.py
"""
from __future__ import annotations

import math
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 900, 1300
FONTS = ["C:/Windows/Fonts/YuGothM.ttc", "C:/Windows/Fonts/msgothic.ttc",
         "C:/Windows/Fonts/meiryo.ttc", "C:/Windows/Fonts/msyh.ttc"]


def jp_font(size: int) -> ImageFont.FreeTypeFont:
    for p in FONTS:
        if Path(p).is_file():
            return ImageFont.truetype(p, size)
    raise SystemExit("找不到日文字体")


def draw_curve(d: ImageDraw.ImageDraw, points, width=4, fill=(0, 0, 0)):
    d.line(points, fill=fill, width=width, joint="curve")


def hair_strand(d, cx, cy, r, a0, a1, wobble=0.0, rnd=None, width=3):
    rnd = rnd or random.Random(0)
    pts = []
    steps = 40
    for i in range(steps + 1):
        t = a0 + (a1 - a0) * i / steps
        rr = r + (rnd.random() - 0.5) * wobble
        pts.append((cx + rr * math.cos(t), cy + rr * math.sin(t)))
    draw_curve(d, pts, width=width)


def make_page(seed: int = 1) -> Image.Image:
    rnd = random.Random(seed)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    # ---- 上格：人物头部轮廓（大量被线稿围出来的白区）----
    d.rectangle([20, 20, W - 20, 640], outline=(0, 0, 0), width=3)

    cx, cy = 450, 330
    # 脸型：闭合曲线
    face = []
    for i in range(73):
        t = 2 * math.pi * i / 72
        face.append((cx + 190 * math.cos(t), cy + 230 * math.sin(t) * (1 + 0.12 * math.cos(2 * t))))
    draw_curve(d, face + [face[0]], width=5)

    # 头发：多条长曲线，把上方切成多块
    for k in range(14):
        a = math.pi * 1.05 + math.pi * 0.9 * k / 13
        hair_strand(d, cx, cy - 40, 250 + rnd.randint(-25, 25), a - 0.35, a + 0.15,
                    wobble=18, rnd=rnd, width=4)

    # 五官：小闭合形状
    for ex in (cx - 70, cx + 70):
        d.ellipse([ex - 34, cy - 40, ex + 34, cy + 18], outline=(0, 0, 0), width=4)
        d.ellipse([ex - 12, cy - 22, ex + 12, cy + 2], fill=(0, 0, 0))
    d.arc([cx - 55, cy + 60, cx + 55, cy + 140], 20, 160, fill=(0, 0, 0), width=4)

    # 脖子与肩膀：再切几块
    draw_curve(d, [(cx - 60, cy + 210), (cx - 70, cy + 300)])
    draw_curve(d, [(cx + 60, cy + 210), (cx + 75, cy + 300)])
    draw_curve(d, [(60, 620), (cx - 180, 430), (cx - 70, 300)])
    draw_curve(d, [(W - 60, 620), (cx + 190, 430), (cx + 75, 300)])

    # ---- 下格：衣褶（一堆交错长线）----
    d.rectangle([20, 660, W - 20, H - 20], outline=(0, 0, 0), width=3)
    for k in range(10):
        y0 = 700 + k * 55
        pts = [(40, y0)]
        for x in range(60, W - 40, 40):
            pts.append((x, y0 + 40 * math.sin((x + k * 60) / 90.0)))
        draw_curve(d, pts, width=3)
    for k in range(6):
        x0 = 120 + k * 130
        pts = [(x0, 690)]
        for y in range(700, H - 40, 40):
            pts.append((x0 + 35 * math.sin((y + k * 70) / 110.0), y))
        draw_curve(d, pts, width=3)

    # ---- 两个真气泡 ----
    d.ellipse([300, 700, 620, 940], fill="white", outline=(0, 0, 0), width=5)
    f = jp_font(38)
    for i, ch in enumerate("これは本当に大丈夫なのか"):
        col, row = divmod(i, 4)
        d.text((520 - col * 46, 740 + row * 46), ch, font=f, fill=(20, 20, 20), anchor="mm")

    d.ellipse([560, 960, 830, 1180], fill="white", outline=(0, 0, 0), width=5)
    for i, ch in enumerate("もちろんさ"):
        d.text((700, 1000 + i * 42), ch, font=f, fill=(20, 20, 20), anchor="mm")

    # 旁白框（矩形，应该被识别）
    d.rectangle([70, 1180, 470, 1250], fill="white", outline=(0, 0, 0), width=4)
    f2 = jp_font(26)
    d.text((100, 1215), "その夜のことだった", font=f2, fill=(20, 20, 20), anchor="lm")

    return img


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("samples")
    out.mkdir(parents=True, exist_ok=True)
    p = out / "hard001.jpg"
    make_page().save(p, quality=95)
    print("wrote", p)


if __name__ == "__main__":
    main()
