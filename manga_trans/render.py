"""擦除与嵌字。

擦除策略（bg_mode=auto）分两路：
  · 气泡内侧是均匀白底 → 直接平涂采样到的背景色，边缘羽化；
  · 有网点/渐变/底纹 → 只把文字笔画区域做 inpaint，让周围纹理自己长进来。
这样白气泡不会出现"糊成一团"的补丁，网点气泡也不会被涂成一块死白。

排版：中文断行 + 标点禁则 + 字号二分适配 + 横排/竖排。
"""
from __future__ import annotations

import re
import unicodedata

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .config import resolve_font
from .models import Style, TextBox

# 不能出现在行首的标点
NO_LINE_START = set("、。，．,.!?！？：；:;）)］]｝}」』】〉》”’ー～…‥・")
# 不能出现在行尾的标点
NO_LINE_END = set("（(［[｛{「『【〈《“‘")

# 竖排时需要顺时针旋转 90° 的字形：省略号/破折号/波浪线，
# 不转的话「…」就是三个点横着排，看着像横排
VERT_ROTATE = set("…‥—―〜～⋯")
# 竖排时摆在格子右上角的标点（日文竖排惯例）
VERT_CORNER = set("、。，．,.")

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def get_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    f = _FONT_CACHE.get(key)
    if f is None:
        try:
            f = ImageFont.truetype(path, size)
        except Exception:
            f = ImageFont.truetype(path, size, index=0)
        _FONT_CACHE[key] = f
    return f


def _char_w(font: ImageFont.FreeTypeFont, ch: str) -> float:
    try:
        return font.getlength(ch)
    except Exception:
        return font.size


def is_wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("W", "F", "A")


# ---------------------------------------------------------------- 断行

def wrap_horizontal(text: str, font: ImageFont.FreeTypeFont, max_w: float) -> list[str]:
    """按像素宽度断行，带中文标点禁则。"""
    lines: list[str] = []
    for para in text.split("\n"):
        if not para:
            lines.append("")
            continue
        cur: list[str] = []
        width = 0.0
        for ch in para:
            w = _char_w(font, ch)
            if cur and width + w > max_w:
                # 禁则：下一行不能以这些标点开头 → 硬塞进本行
                if ch in NO_LINE_START:
                    cur.append(ch)
                    lines.append("".join(cur))
                    cur, width = [], 0.0
                    continue
                # 禁则：本行不能以开引号结尾 → 把它挪到下一行
                if cur and cur[-1] in NO_LINE_END:
                    moved = cur.pop()
                    lines.append("".join(cur))
                    cur, width = [moved, ch], _char_w(font, moved) + w
                    continue
                lines.append("".join(cur))
                cur, width = [ch], w
            else:
                cur.append(ch)
                width += w
        if cur:
            lines.append("".join(cur))
    return lines or [""]


def wrap_vertical(text: str, font: ImageFont.FreeTypeFont, max_h: float, gap: float) -> list[list[str]]:
    """竖排：按列切分，返回从右往左排列的列（字符列表）。

    手打的换行 `\\n` 等于「强制起新列」——之前这里把换行直接删掉了，
    所以竖排下按回车没有任何效果。
    列首禁则用「追い出し」：段内自动折行时，如果下一列会以标点开头，
    就把本列最后一个字挤下去；但用户手动换的地方不插手。
    """
    per_col = max(1, int(max_h // gap))
    cols: list[list[str]] = []
    for seg in text.split("\n"):
        seg = seg.strip()
        if not seg:
            continue
        chars = list(seg)
        i = 0
        while i < len(chars):
            col = chars[i:i + per_col]
            i += per_col
            if i < len(chars) and chars[i] in NO_LINE_START and len(col) > 1:
                i -= 1              # 退一格，让本列末字成为下一列的列首
                col = col[:-1]
            if col:
                cols.append(col)
    return cols


# ---------------------------------------------------------------- 可用区域

def _largest_rect_in_mask(mask: np.ndarray) -> tuple[int, int, int, int]:
    """在二值掩码里找面积最大的轴对齐内接矩形（直方图法，先降采样加速）。"""
    h, w = mask.shape
    step = max(1, int(max(h, w) // 160))
    small = mask[::step, ::step] > 0
    sh_, sw_ = small.shape
    heights = np.zeros(sw_, np.int32)
    best_area, bx, by, bw, bh = 0, 0, 0, 0, 0
    for y in range(sh_):
        heights = np.where(small[y], heights + 1, 0)
        stack: list[tuple[int, int]] = []
        for x in range(sw_ + 1):
            cur = int(heights[x]) if x < sw_ else 0
            start = x
            while stack and stack[-1][1] > cur:
                sx, sh = stack.pop()
                area = sh * (x - sx)
                if area > best_area:
                    best_area, bx, by, bw, bh = area, sx, y - sh + 1, x - sx, sh
                start = sx
            if not stack or stack[-1][1] < cur:
                stack.append((start, cur))
    return bx * step, by * step, bw * step, bh * step


def text_area(polygon: list[list[int]], inset: float) -> tuple[int, int, int, int]:
    """在轮廓内取一块用于排版的矩形（相对原图坐标）。

    取「内接最大矩形」而不是内接正方形：又高又窄的气泡如果套正方形，
    只剩几十像素见方，中文会被硬拆成 2×2 两列。
    """
    pts = np.array(polygon, dtype=np.int32)
    x, y, w, h = cv2.boundingRect(pts)
    if w < 4 or h < 4:
        return x, y, max(8, w), max(8, h)

    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [pts - np.array([x, y], np.int32)], 255)

    rx, ry, rw, rh = _largest_rect_in_mask(mask)
    if rw < 8 or rh < 8:  # 兜底：形状太碎就退回外接框
        rx, ry, rw, rh = 0, 0, w, h

    # 再按 inset 收一圈留白，但至少保留可读的尺寸
    ix, iy = int(rw * inset), int(rh * inset)
    nx, ny = x + rx + ix, y + ry + iy
    nw, nh = rw - ix * 2, rh - iy * 2
    return int(nx), int(ny), max(8, int(nw)), max(8, int(nh))


def area_for(style: Style, polygon: list[list[int]], cfg: dict) -> tuple[int, int, int, int]:
    """这个框实际用来排字的矩形：手拖过就用手的，否则按轮廓算。"""
    a = getattr(style, "area", None)
    if a and len(a) == 4:
        x, y, w, h = (int(v) for v in a)
        return x, y, max(8, w), max(8, h)
    inset = style.inset if style.inset else float(cfg["render"].get("inset", 0.10))
    return text_area(polygon, inset)


# ---------------------------------------------------------------- 排版计算

def layout(text: str, polygon: list[list[int]], style: Style, cfg: dict) -> dict:
    """算出最终字号与行切分。"""
    if style.direction == "v":
        # 半角句点串在竖排里散成一堆歪点，统一成「…」（随后整体旋转 90°）
        text = re.sub(r"\.{2,}", "…", text)
    font_path = resolve_font(style.font or cfg["render"].get("font", ""))
    if not font_path:
        raise RuntimeError("找不到可用的中文字体，请把字体文件放进 data/fonts/")

    inset = style.inset if style.inset else float(cfg["render"].get("inset", 0.10))
    ax, ay, aw, ah = area_for(style, polygon, cfg)
    ls = style.line_spacing or float(cfg["render"].get("line_spacing", 1.12))
    min_size = int(cfg["render"].get("min_font_size", 10))
    max_size = int(cfg["render"].get("max_font_size", 46))
    max_size = max(min_size, min(max_size, ah if ah > min_size else min_size))

    # 手填了字号就照办，不再自动缩放——这样多个框能用同一个字号对齐观感
    explicit = int(style.size or 0)
    if explicit > 0:
        size = max(4, min(explicit, 400))
        font = get_font(font_path, size)
        gap = size * ls
        if style.direction == "v":
            return {"font": font, "size": size, "cols": wrap_vertical(text, font, ah, gap),
                    "area": (ax, ay, aw, ah), "gap": gap, "fixed": True}
        return {"font": font, "size": size, "lines": wrap_horizontal(text, font, aw),
                "area": (ax, ay, aw, ah), "gap": gap, "fixed": True}

    if style.direction == "v":
        # 竖排每列至少要有几个字，否则视觉上会读成横排——这是我踩过的坑
        min_col_chars = min(4, len(text.replace("\n", "")) or 1)
        for size in range(max_size, min_size - 1, -1):
            font = get_font(font_path, size)
            gap = size * ls
            if int(ah // gap) < min_col_chars:
                continue
            cols = wrap_vertical(text, font, ah, gap)
            total_w = len(cols) * gap
            if total_w <= aw and all(len(c) * gap <= ah * 1.02 for c in cols):
                return {"font": font, "size": size, "cols": cols, "area": (ax, ay, aw, ah), "gap": gap}
        font = get_font(font_path, min_size)
        gap = min_size * ls
        return {"font": font, "size": min_size, "cols": wrap_vertical(text, font, ah, gap),
                "area": (ax, ay, aw, ah), "gap": gap}

    for size in range(max_size, min_size - 1, -1):
        font = get_font(font_path, size)
        lines = wrap_horizontal(text, font, aw)
        total_h = len(lines) * size * ls
        widest = max((_char_len(font, ln) for ln in lines), default=0)
        if total_h <= ah and widest <= aw * 1.02:
            return {"font": font, "size": size, "lines": lines, "area": (ax, ay, aw, ah), "gap": size * ls}
    font = get_font(font_path, min_size)
    lines = wrap_horizontal(text, font, aw)
    return {"font": font, "size": min_size, "lines": lines, "area": (ax, ay, aw, ah), "gap": min_size * ls}


def _char_len(font: ImageFont.FreeTypeFont, s: str) -> float:
    try:
        return font.getlength(s)
    except Exception:
        return len(s) * font.size


# ---------------------------------------------------------------- 绘制

def _ink_center(draw: ImageDraw.ImageDraw, ch: str, cx: float, cy: float,
                font: ImageFont.FreeTypeFont, color) -> None:
    """按字形的实际墨迹把字符居中（anchor="mm" 是按字体度量算的，标点会跑偏）。"""
    try:
        x0, y0, x1, y1 = font.getbbox(ch)
    except Exception:
        draw.text((cx, cy), ch, font=font, fill=color, anchor="mm")
        return
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        draw.text((cx, cy), ch, font=font, fill=color, anchor="mm")
        return
    draw.text((cx - w / 2.0 - x0, cy - h / 2.0 - y0), ch, font=font, fill=color, anchor="la")


def _draw_rotated(img: Image.Image, ch: str, cx: float, cy: float,
                  font: ImageFont.FreeTypeFont, color) -> None:
    """把字形顺时针旋转 90° 后贴到画布中心（竖排省略号/破折号用）。"""
    try:
        x0, y0, x1, y1 = font.getbbox(ch)
    except Exception:
        return
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    tile = Image.new("RGBA", (w + 4, h + 4), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((2 - x0, 2 - y0), ch, font=font, fill=color, anchor="la")
    tile = tile.rotate(-90, expand=True)
    img.paste(tile, (int(cx - tile.width / 2), int(cy - tile.height / 2)), tile)


def draw_text(img: Image.Image, box: TextBox, style: Style, cfg: dict) -> dict:
    """把译文画到图上，返回排版信息（供 UI 展示）。"""
    text = (box.tgt_text or "").strip()
    if not text:
        return {}
    info = layout(text, box.polygon, style, cfg)
    ax, ay, aw, ah = info["area"]
    draw = ImageDraw.Draw(img)
    color = tuple(int(c) for c in (style.color or [0, 0, 0]))
    ox, oy = ax + style.dx, ay + style.dy

    if style.direction == "v":
        cols, gap, font = info["cols"], info["gap"], info["font"]
        size = info["size"]
        block_w = len(cols) * gap
        block_h = max((len(c) for c in cols), default=1) * gap
        left = ox + (aw - block_w) / 2.0
        top = oy + (ah - block_h) / 2.0
        # 从右往左
        for ci, col in enumerate(cols):
            cx = left + block_w - (ci + 0.5) * gap
            for ri, ch in enumerate(col):
                cy = top + (ri + 0.5) * gap
                if ch in VERT_ROTATE:
                    _draw_rotated(img, ch, cx, cy, font, color)
                elif ch in VERT_CORNER:
                    _ink_center(draw, ch, cx + size * 0.24, cy - size * 0.24, font, color)
                else:
                    draw.text((cx, cy), ch, font=font, fill=color, anchor="mm")
        return {"direction": "v", "size": info["size"], "cols": len(cols),
                "area": [ax, ay, aw, ah], "lines": len(cols)}

    lines, gap, font = info["lines"], info["gap"], info["font"]
    block_h = len(lines) * gap
    y0 = oy + (ah - block_h) / 2.0
    align = style.align or "center"
    for i, ln in enumerate(lines):
        cy = y0 + (i + 0.5) * gap
        if align == "left":
            draw.text((ox, cy), ln, font=font, fill=color, anchor="lm")
        elif align == "right":
            draw.text((ox + aw, cy), ln, font=font, fill=color, anchor="rm")
        else:
            draw.text((ox + aw / 2.0, cy), ln, font=font, fill=color, anchor="mm")
    return {"direction": "h", "size": info["size"], "lines": len(lines),
            "area": [ax, ay, aw, ah], "text_lines": lines}


# ---------------------------------------------------------------- 擦除

def erase(img_rgb: np.ndarray, box: TextBox, cfg: dict) -> None:
    """就地抹掉框内的原文。"""
    h, w = img_rgb.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [np.array(box.polygon, dtype=np.int32)], 255)
    # 收一点边，别蹭坏气泡轮廓
    mask = cv2.erode(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    if mask.sum() == 0:
        return

    mode = cfg["render"].get("bg_mode", "auto")
    sel = mask > 0
    pix = img_rgb[sel].astype(np.float32)
    luma = (pix @ np.array([0.299, 0.587, 0.114])).astype(np.float32)

    if mode == "white":
        bg = np.array([255, 255, 255], np.float32)
    elif box.bg:
        bg = np.array(box.bg, np.float32)
    else:
        # 取偏亮的那些像素的中位数当底色（排除文字笔画）
        thr = np.percentile(luma, 65)
        bright = pix[luma >= thr]
        bg = np.median(bright, axis=0) if len(bright) else np.array([255, 255, 255], np.float32)

    uniform = float(luma.std()) < 12.0 and float(np.percentile(luma, 65)) > 210

    if mode == "inpaint" or (mode == "auto" and not uniform and not box.bg):
        # 有纹理 → 只补笔画
        gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)
        stroke = ((gray < 150) & sel).astype(np.uint8) * 255
        stroke = cv2.dilate(stroke, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
        stroke = cv2.bitwise_and(stroke, mask)
        if stroke.sum() == 0:
            return
        out = cv2.inpaint(img_rgb, stroke, 4, cv2.INPAINT_TELEA)
        img_rgb[:, :] = out
        return

    # 平涂 + 羽化
    alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (0, 0), 1.2)
    a = alpha[..., None]
    img_rgb[:, :] = (img_rgb.astype(np.float32) * (1 - a) + bg[None, None, :] * a).astype(np.uint8)


def render_page(img_rgb: np.ndarray, boxes: list[TextBox], cfg: dict) -> tuple[np.ndarray, dict[int, dict]]:
    """擦除所有启用的框，再统一嵌字（先擦后写，避免相互覆盖）。"""
    canvas = img_rgb.copy()
    active = [b for b in boxes if b.enabled and (b.tgt_text or "").strip()]

    for b in active:
        erase(canvas, b, cfg)

    img = Image.fromarray(canvas)
    infos: dict[int, dict] = {}
    for b in active:
        try:
            info = draw_text(img, b, b.style, cfg)
            if info:
                infos[b.id] = info
                # 记下这次实际用的字号，界面上就能显示「自动 28」并抄给别的框
                if info.get("size"):
                    b.fit_size = int(info["size"])
        except Exception as e:  # 字体缺失等，别让整页崩掉
            infos[b.id] = {"error": str(e)}
    return np.array(img), infos
