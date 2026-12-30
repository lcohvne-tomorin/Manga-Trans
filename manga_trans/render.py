# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""擦除与嵌字。

擦除策略（bg_mode=auto）分两路：
  · 气泡内侧是均匀白底 → 直接平涂采样到的背景色，边缘羽化；
  · 有网点/渐变/底纹 → 只把文字笔画区域做 inpaint，让周围纹理自己长进来。
这样白气泡不会出现"糊成一团"的补丁，网点气泡也不会被涂成一块死白。

排版：中文断行 + 标点禁则 + 字号二分适配 + 横排/竖排。
"""
from __future__ import annotations

import functools
import re
import threading
import unicodedata

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .config import fallback_font_paths, resolve_font
from .models import Style, TextBox

# 不能出现在行首的标点
NO_LINE_START = set("、。，．,.!?！？：；:;）)］]｝}〕〗〙〛＞>」』】〉》”’ー～…‥・")
# 不能出现在行尾的标点
NO_LINE_END = set("（(［[｛{〔〖〘〚＜<「『【〈《“‘")

# ---------------------------------------------------------------- 竖排字形
#
# 依据 GB/T 15834—2011《标点符号用法》5.2「竖排文稿标点符号的位置和书写形式」
# 与日文竖排惯例，符号分三类：
#
#   旋转 90°  破折号、省略号、连接号、括号、引号、书名号——形式跟着文字方向走
#   右上角    句读类（句号、逗号、顿号、分号、冒号）——不旋转
#   居中      叹号、问号、间隔号等——不旋转
#
# 早先只转了「…—～」，括号、引号、书名号全按横排朝向摆着，竖排里一眼假。

# 竖排时顺时针旋转 90° 的符号
VERT_ROTATE = set(
    # 破折号 / 连接号 / 各类短横线
    "—―–‒−‐‑⁃﹣－-⸺⸻"
    # 日文长音符：竖排里是一条竖线，不转就是一根横杠（漫画里极常见）
    "ーｰ"
    # 省略号：不转就是横着三个点，看着像横排
    "…‥⋯"
    # 波浪线 / 浪纹线 / 连接号
    "〜～~∼⁓〰"
    # 圆括号 / 方括号 / 花括号（全角与半角）
    "（）()［］[]｛｝{}"
    # 书名号 / 尖括号 / 六角括号 / 白括号
    "〈〉<>《》【】〔〕〖〗〘〙〚〛＜＞"
    # 引号（﹁﹂﹃﹄是竖排专用字形，不在此列，见下）
    "“”‘’＂\"＇'«»‹›"
    # 斜线分隔号
    "／/＼\\"
    # 关系符：竖排里等号是两条竖线
    "＝=≠≒≡≤≥"
)

# 竖排专用字形：字体里有就优先用，比「横排字形转 90°」更像正规竖排标点。
# ︵︶ 自带竖排里的上下位置，﹃﹄ 是带钩的竖引号；横排引号转出来只剩两个小短横，
# 远看像等号。字体没有这些码位时自动退回旋转。
VERT_FORM = {
    "（": "︵", "(": "︵", "）": "︶", ")": "︶",
    "《": "︽", "》": "︾",
    "“": "﹃", "”": "﹄", "‘": "﹁", "’": "﹂",
    "【": "︗", "】": "︘",
    "〈": "︿", "〉": "﹀",
    "［": "﹇", "］": "﹈",
}

# 竖排时压在格子右上角、不旋转的点类标点（日文竖排惯例）
VERT_CORNER = set("、。，．,.:;：；")

# 不旋转、但按墨迹居中（这类符号在字面框里偏左，用 mm 锚点会歪）
VERT_INK_CENTER = set("！？!?")

# 连写时应该接成一条线的符号（——、ーー 这类）
VERT_DASH = set("—―‒–−‐‑⁃﹣－-⸺⸻ーｰ")

# 旋转后还要沿文字方向拉满整格的符号。
# 字体里「ー」「～」的墨迹只有半个字宽，竖排时会缩成一小截、字与字之间断开；
# 拉伸只作用于文字方向，笔画粗细不变，所以看起来仍是一根连续的线/波纹。
VERT_FULL_SPAN = set("—―﹣－⸺⸻ーｰ〜～~∼〰")


def _is_symbol(ch: str) -> bool:
    """是不是「符号」而不是文字：♪ ♡ ✓ ★ ☀ ♠ ☎ ①、各种 emoji 都算。

    这类字形没有竖排形态，转了只会变成横躺的音符/黑桃，所以竖排里一律正立。
    Unicode 的 So/Sm/Sk/Sc/No 五类正好覆盖它们；汉字、假名、标点都不在其中。
    """
    return unicodedata.category(ch) in ("So", "Sm", "Sk", "Sc", "No")

_TLS = threading.local()


def _tls_dict(name: str) -> dict:
    """线程本地字典缓存：FreeTypeFont 实例不可跨线程共享，按线程隔离即可安全并行渲染。"""
    d = getattr(_TLS, name, None)
    if d is None:
        d = {}
        setattr(_TLS, name, d)
    return d


def get_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    cache = _tls_dict("font_cache")
    key = (path, size)
    f = cache.get(key)
    if f is None:
        try:
            f = ImageFont.truetype(path, size)
        except Exception:
            f = ImageFont.truetype(path, size, index=0)
        cache[key] = f
    return f


# ---------------------------------------------------------------- 字体回退
#
# 中文主字体（微软雅黑、思源黑体…）普遍没有 ♪ ♡ ✓ ☀ ♠ 这类符号和 emoji，
# PIL 找不到字形时画的是 .notdef——一个空心方块，也就是「豆腐块」。
# 这里按字符查覆盖情况：主字体没有就沿回退链找第一个有该字形的字体。
#
# 探测固定用 48px 的一份字体实例：小字号下两个不同字形可能栅格化成同样的像素，
# 拿 10px 的结果判断「有没有这个字」会误判。

# 第 16 平面私用区，正常字体都不会给它字形，拿来当 .notdef 的参照
_NOTDEF_CHAR = "\U0010FFFD"
_PROBE_SIZE = 48
_MISSING_CACHE: dict[tuple[str, str], bool] = {}
_NOTDEF_CACHE: dict[str, bytes] = {}


def _ink_bytes(font: ImageFont.FreeTypeFont, ch: str) -> bytes:
    n = int(font.size * 1.6) + 8
    im = Image.new("L", (n, n), 0)
    ImageDraw.Draw(im).text((n / 2, n / 2), ch, font=font, fill=255, anchor="mm")
    return im.tobytes()


def _probe_font(path: str) -> ImageFont.FreeTypeFont | None:
    probes = _tls_dict("probe_fonts")
    if path not in probes:
        try:
            probes[path] = ImageFont.truetype(path, _PROBE_SIZE)
        except Exception:
            probes[path] = None   # 例如只带位图字号的彩色 emoji 字体
    return probes[path]


def _has_glyph(font: ImageFont.FreeTypeFont, ch: str) -> bool:
    """字体里到底有没有这个字（PIL 不暴露 cmap，只能和 .notdef 比像素）。"""
    path = getattr(font, "path", "")
    key = (path, ch)
    got = _MISSING_CACHE.get(key)
    if got is None:
        probe = _probe_font(path) or font
        nd_key = f"{path}:{probe.size}"
        notdef = _NOTDEF_CACHE.get(nd_key)
        if notdef is None:
            notdef = _ink_bytes(probe, _NOTDEF_CHAR)
            _NOTDEF_CACHE[nd_key] = notdef
        got = _ink_bytes(probe, ch) != notdef
        _MISSING_CACHE[key] = got
    return got


def _fallback_fonts(size: int) -> list[ImageFont.FreeTypeFont]:
    fb_map = _tls_dict("fallback_fonts")
    got = fb_map.get(size)
    if got is None:
        got = []
        for path in fallback_font_paths():
            try:
                got.append(ImageFont.truetype(path, size))
            except Exception:
                continue    # 这个字号加载不了就跳过，别为它拖垮整页
        fb_map[size] = got
    return got


def _font_for(font: ImageFont.FreeTypeFont, ch: str) -> ImageFont.FreeTypeFont:
    """这个字该用哪份字体画：主字体有字形就用它，否则沿回退链找。"""
    if _has_glyph(font, ch):
        return font
    char_cache = _tls_dict("char_font_cache")
    key = (getattr(font, "path", ""), font.size, ch)
    got = char_cache.get(key)
    if got is not None:
        return got
    for fb in _fallback_fonts(font.size):
        if getattr(fb, "path", "") == getattr(font, "path", ""):
            continue
        if _has_glyph(fb, ch):
            char_cache[key] = fb
            return fb
    char_cache[key] = font   # 谁都没有，仍用主字体（豆腐块至少能看出漏了字）
    return font


def _char_w(font: ImageFont.FreeTypeFont, ch: str) -> float:
    f = _font_for(font, ch)
    try:
        return f.getlength(ch)
    except Exception:
        return f.size


def _runs(font: ImageFont.FreeTypeFont, text: str) -> list[tuple[str, ImageFont.FreeTypeFont]]:
    """把一行拆成「同字体的连续片段」，回退字体只影响缺字那几个。

    整行一次性 draw.text 是做不到回退的——一个字体对象画到底，缺字就是豆腐块。
    """
    out: list[list] = []
    for ch in text:
        f = _font_for(font, ch)
        if out and out[-1][1] is f:
            out[-1][0].append(ch)
        else:
            out.append([[ch], f])
    return [("".join(chars), f) for chars, f in out]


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


@functools.lru_cache(maxsize=2048)
def _text_area_cached(poly_key: tuple[tuple[int, int], ...], inset_q: float) -> tuple[int, int, int, int]:
    pts = np.array(poly_key, dtype=np.int32)
    x, y, w, h = cv2.boundingRect(pts)
    if w < 4 or h < 4:
        return x, y, max(8, w), max(8, h)

    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [pts - np.array([x, y], np.int32)], 255)

    rx, ry, rw, rh = _largest_rect_in_mask(mask)
    if rw < 8 or rh < 8:  # 兜底：形状太碎就退回外接框
        rx, ry, rw, rh = 0, 0, w, h

    # 再按 inset 收一圈留白，但至少保留可读的尺寸
    ix, iy = int(rw * inset_q), int(rh * inset_q)
    nx, ny = x + rx + ix, y + ry + iy
    nw, nh = rw - ix * 2, rh - iy * 2
    return int(nx), int(ny), max(8, int(nw)), max(8, int(nh))


def text_area(polygon: list[list[int]], inset: float) -> tuple[int, int, int, int]:
    """在轮廓内取一块用于排版的矩形（相对原图坐标）。

    取「内接最大矩形」而不是内接正方形：又高又窄的气泡如果套正方形，
    只剩几十像素见方，中文会被硬拆成 2×2 两列。
    """
    if not polygon:
        return 0, 0, 8, 8
    poly_key = tuple((int(p[0]), int(p[1])) for p in polygon)
    return _text_area_cached(poly_key, round(float(inset), 4))


def area_for(style: Style, polygon: list[list[int]], cfg: dict) -> tuple[int, int, int, int]:
    """这个框实际用来排字的矩形：手拖过就用手的，否则按轮廓算。"""
    a = getattr(style, "area", None)
    if a and len(a) == 4:
        x, y, w, h = (int(v) for v in a)
        return x, y, max(8, w), max(8, h)
    # 注意用 is None 判断：inset=0 是合法输入（用户拉满边距），
    # 写成 `if style.inset` 会把 0 当成"没填"，悄悄退回全局 0.10。
    inset = style.inset if style.inset is not None else float(cfg["render"].get("inset", 0.10))
    return text_area(polygon, inset)


# ---------------------------------------------------------------- 排版计算

# 变体选择符（❤️ 里的 U+FE0F）、零宽连接符、零宽空格……本身不可见，
# 但按字符排版时它们各占一格，于是「❤️」变成「心 + 一个空格子」。
# 挑掉它们不改语义，只是别让隐形字符占位。
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff"
    "\ufe00-\ufe0f\U000e0100-\U000e01ef]"
)


def layout(text: str, polygon: list[list[int]], style: Style, cfg: dict) -> dict:
    """算出最终字号与行切分。"""
    text = _INVISIBLE_RE.sub("", text)
    if style.direction == "v":
        # 半角句点串在竖排里散成一堆歪点，统一成「…」（随后整体旋转 90°）
        text = re.sub(r"\.{2,}", "…", text)
    font_path = resolve_font(style.font or cfg["render"].get("font", ""))
    if not font_path:
        raise RuntimeError("找不到可用的中文字体，请把字体文件放进 data/fonts/")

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
        # 竖排每列至少两个字，否则视觉上会读成横排。
        # 这里曾经要求 4 个字，结果在宽扁框里把字号压到 11px（400×60 的框、6 字译文，
        # 横排能到 44，差 4 倍）。而对正常竖长的气泡，卡住字号的是 max_size，
        # 「每列 4 字」根本不起作用——它只在扁框里生效，而且只帮倒忙。
        min_col_chars = min(2, len(text.replace("\n", "")) or 1)

        def _try_v(sz: int) -> dict | None:
            font = get_font(font_path, sz)
            gap = sz * ls
            if int(ah // gap) < min_col_chars:
                return None
            cols = wrap_vertical(text, font, ah, gap)
            total_w = len(cols) * gap
            if total_w <= aw and all(len(c) * gap <= ah * 1.02 for c in cols):
                return {"font": font, "size": sz, "cols": cols, "area": (ax, ay, aw, ah), "gap": gap}
            return None

        hit = _try_v(max_size)
        if hit is not None:
            return hit
        best_v: dict | None = None
        lo, hi = min_size, max_size - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            res = _try_v(mid)
            if res is not None:
                best_v = res
                lo = mid + 1
            else:
                hi = mid - 1
        if best_v is not None:
            return best_v
        font = get_font(font_path, min_size)
        gap = min_size * ls
        return {"font": font, "size": min_size, "cols": wrap_vertical(text, font, ah, gap),
                "area": (ax, ay, aw, ah), "gap": gap}

    def _try_h(sz: int) -> dict | None:
        font = get_font(font_path, sz)
        lines = wrap_horizontal(text, font, aw)
        total_h = len(lines) * sz * ls
        widest = max((_char_len(font, ln) for ln in lines), default=0)
        if total_h <= ah and widest <= aw * 1.02:
            return {"font": font, "size": sz, "lines": lines, "area": (ax, ay, aw, ah), "gap": sz * ls}
        return None

    hit = _try_h(max_size)
    if hit is not None:
        return hit
    best_h: dict | None = None
    lo, hi = min_size, max_size - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        res = _try_h(mid)
        if res is not None:
            best_h = res
            lo = mid + 1
        else:
            hi = mid - 1
    if best_h is not None:
        return best_h
    font = get_font(font_path, min_size)
    lines = wrap_horizontal(text, font, aw)
    return {"font": font, "size": min_size, "lines": lines, "area": (ax, ay, aw, ah), "gap": min_size * ls}


def _char_len(font: ImageFont.FreeTypeFont, s: str) -> float:
    """整行宽度：按字体分段量，回退字体那几段用它们自己的字宽。"""
    try:
        return sum(f.getlength(part) for part, f in _runs(font, s))
    except Exception:
        return len(s) * font.size


# ---------------------------------------------------------------- 绘制

def _glyph_tile(font: ImageFont.FreeTypeFont, ch: str) -> Image.Image | None:
    """单字按**真实墨迹**裁成小图（L 模式，带缓存）。

    注意：PIL 的 font.getbbox() 返回的是「字面框」——括号、引号、句读这些字形
    在框里偏在一边（「（」墨迹只有 10px 宽，框却报 40px），拿它算居中会把墨迹
    甩出半格。所以这里先真画一次，再按像素裁。
    """
    tile_cache = _tls_dict("tile_cache")
    key = (getattr(font, "path", ""), font.size, ch)
    if key in tile_cache:
        return tile_cache[key]
    n = int(font.size * 1.6) + 8
    canvas = Image.new("L", (n, n), 0)
    ImageDraw.Draw(canvas).text((n / 2, n / 2), ch, font=font, fill=255, anchor="mm")
    box = canvas.getbbox()
    tile = canvas.crop(box) if box else None
    # 超大字号下不缓存，免得一张整页图把几百张巨图留在内存里
    if tile is None or tile.width * tile.height <= 65536:
        tile_cache[key] = tile
    return tile


def _paste_tile(img: Image.Image, tile: Image.Image, cx: float, cy: float, color) -> None:
    rgba = Image.new("RGBA", tile.size, (int(color[0]), int(color[1]), int(color[2]), 0))
    rgba.putalpha(tile)
    img.paste(rgba, (int(round(cx - tile.width / 2.0)), int(round(cy - tile.height / 2.0))), rgba)


def _paste_ink(img: Image.Image, ch: str, cx: float, cy: float,
               font: ImageFont.FreeTypeFont, color) -> None:
    """按墨迹中心摆放（不旋转）。"""
    tile = _glyph_tile(font, ch)
    if tile is None:
        return
    _paste_tile(img, tile, cx, cy, color)


def _paste_rotated(img: Image.Image, ch: str, cx: float, cy: float,
                   font: ImageFont.FreeTypeFont, color, span: float = 0.0) -> None:
    """把字形顺时针旋转 90° 后贴到画布中心（竖排破折号/括号/引号等）。

    span > 0 时把旋转后的长度拉到 span（只拉文字方向，不拉笔画粗细）。
    """
    tile = _glyph_tile(font, ch)
    if tile is None:
        return
    tile = tile.rotate(-90, expand=True)
    if span and tile.height > 1:
        tile = tile.resize((tile.width, max(1, int(round(span)))), Image.LANCZOS)
    _paste_tile(img, tile, cx, cy, color)


def _draw_vertical_form(img: Image.Image, ch: str, cx: float, cy: float,
                        font: ImageFont.FreeTypeFont, color) -> bool:
    """能直接画竖排专用字形就画，返回是否成功。

    这些字形自带竖排下的位置（︵ 贴着下一字、︶ 贴着上一字），所以按字面框
    居中画就行，不能再用墨迹居中去挪它。
    """
    form = VERT_FORM.get(ch)
    if not form or not _has_glyph(font, form):
        return False
    ImageDraw.Draw(img).text((cx, cy), form, font=font, fill=color, anchor="mm")
    return True


def _dash_thickness(font: ImageFont.FreeTypeFont, ch: str, size: int) -> float:
    tile = _glyph_tile(font, ch)
    if tile is None:
        return max(1.0, size * 0.055)
    return float(max(1, tile.height))


def _paste_bar(img: Image.Image, cx: float, y0: float, y1: float,
               thickness: float, color) -> None:
    """画一根竖直实线（连写的破折号用）。4 倍超采样，边缘和字形一样柔。"""
    h = max(1.0, y1 - y0)
    t = max(1.0, thickness)
    ss = 4
    w4, h4 = max(2, int(round(t * ss))), max(2, int(round(h * ss)))
    tile = Image.new("L", (w4 + 2 * ss, h4 + 2 * ss), 0)
    ImageDraw.Draw(tile).rounded_rectangle([ss, ss, ss + w4, ss + h4], radius=w4 / 2.0, fill=255)
    tile = tile.resize((tile.width // ss, tile.height // ss), Image.LANCZOS)
    _paste_tile(img, tile, cx, (y0 + y1) / 2.0, color)


def _draw_line(draw: ImageDraw.ImageDraw, x0: float, width: float | None, cy: float,
               text: str, font: ImageFont.FreeTypeFont, color, align: str) -> None:
    """画一整行：按字体分段，缺字的那几个字换成回退字体。

    基线对齐：PIL 的 'm' 锚点在「上下缘正中」，也就是 (ascent-descent)/2 处，
    这里换算成基线统一画，一行里混了不同字体也不会上下跳。
    整行同字体时位置与旧的 anchor="mm"/"lm"/"rm" 逐像素一致。
    """
    runs = _runs(font, text)
    total = sum(f.getlength(part) for part, f in runs)
    if align == "left":
        x = x0
    elif align == "right":
        x = x0 + (width or 0) - total
    else:
        x = x0 + ((width or 0) - total) / 2.0
    ascent, descent = font.getmetrics()
    base_y = cy + (ascent - descent) / 2.0
    for part, f in runs:
        draw.text((x, base_y), part, font=f, fill=color, anchor="ls")
        x += f.getlength(part)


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
            i = 0
            while i < len(col):
                ch = col[i]
                cy = top + (i + 0.5) * gap
                # 这个字主字体没有时，换成真正带它的字体（♪ ♡ ✓ ☀ 😀…）
                f = _font_for(font, ch)
                if ch in VERT_DASH:
                    j = i
                    while j + 1 < len(col) and col[j + 1] in VERT_DASH:
                        j += 1
                    if j > i:
                        # 「——」「ーー」连写：画一根连续的竖线，别在字缝里断开
                        _paste_bar(img, cx, top + i * gap, top + (j + 1) * gap,
                                   _dash_thickness(f, ch, size), color)
                    else:
                        _paste_rotated(img, ch, cx, cy, f, color,
                                       gap if ch in VERT_FULL_SPAN else 0.0)
                    i = j + 1
                    continue
                if ch in VERT_ROTATE:
                    if not _draw_vertical_form(img, ch, cx, cy, font, color):
                        _paste_rotated(img, ch, cx, cy, f, color,
                                       gap if ch in VERT_FULL_SPAN else 0.0)
                elif ch in VERT_CORNER:
                    _paste_ink(img, ch, cx + size * 0.22, cy - size * 0.22, f, color)
                elif ch in VERT_INK_CENTER:
                    _paste_ink(img, ch, cx, cy, f, color)
                elif _is_symbol(ch):
                    # 音符、星号、勾叉、emoji：没有竖排形态，保持正立，
                    # 按墨迹居中才不会被字面框的留白带偏
                    _paste_ink(img, ch, cx, cy, f, color)
                else:
                    draw.text((cx, cy), ch, font=f, fill=color, anchor="mm")
                i += 1
        return {"direction": "v", "size": info["size"], "cols": len(cols),
                "area": [ax, ay, aw, ah], "lines": len(cols)}

    lines, gap, font = info["lines"], info["gap"], info["font"]
    block_h = len(lines) * gap
    y0 = oy + (ah - block_h) / 2.0
    align = style.align or "center"
    for i, ln in enumerate(lines):
        cy = y0 + (i + 0.5) * gap
        if align == "left":
            _draw_line(draw, ox, aw, cy, ln, font, color, "left")
        elif align == "right":
            _draw_line(draw, ox, aw, cy, ln, font, color, "right")
        else:
            _draw_line(draw, ox, aw, cy, ln, font, color, "center")
    return {"direction": "h", "size": info["size"], "lines": len(lines),
            "area": [ax, ay, aw, ah], "text_lines": lines}


# ---------------------------------------------------------------- 擦除

def erase(img_rgb: np.ndarray, box: TextBox, cfg: dict) -> None:
    """就地抹掉框内的原文（只在轮廓外接矩形加少量边距的局部区域上操作）。"""
    if not box.polygon:
        return
    h, w = img_rgb.shape[:2]
    pts = np.array(box.polygon, dtype=np.int32)
    bx, by, bw, bh = cv2.boundingRect(pts)
    if bw <= 0 or bh <= 0:
        return
    pad = 12
    x0 = max(0, bx - pad)
    y0 = max(0, by - pad)
    x1 = min(w, bx + bw + pad)
    y1 = min(h, by + bh + pad)
    if x1 <= x0 or y1 <= y0:
        return

    roi = img_rgb[y0:y1, x0:x1]
    rh, rw = roi.shape[:2]
    mask = np.zeros((rh, rw), np.uint8)
    cv2.fillPoly(mask, [pts - np.array([x0, y0], dtype=np.int32)], 255)
    # 收一点边，别蹭坏气泡轮廓
    mask = cv2.erode(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    if not mask.any():
        return

    mode = cfg["render"].get("bg_mode", "auto")
    need_inpaint = mode == "inpaint"
    gray = None
    hist = None

    if mode == "auto" and not box.bg:
        gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
        _, std = cv2.meanStdDev(gray, mask=mask)
        if float(std[0, 0]) < 12.0:
            hist = cv2.calcHist([gray], [0], mask, [256], [0, 256]).ravel()
            p65 = int(np.searchsorted(np.cumsum(hist), hist.sum() * 0.65))
            uniform = p65 > 210
        else:
            uniform = False
        need_inpaint = not uniform

    if need_inpaint:
        # 有纹理 → 只对包含笔画的紧致子区域做 inpaint
        if gray is None:
            gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
        stroke = ((gray < 150) & (mask > 0)).astype(np.uint8) * 255
        stroke = cv2.dilate(stroke, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
        stroke = cv2.bitwise_and(stroke, mask)
        sx, sy, sw, sh = cv2.boundingRect(stroke)
        if sw == 0 or sh == 0:
            return
        sp = 8
        ix0, iy0 = max(0, sx - sp), max(0, sy - sp)
        ix1, iy1 = min(rw, sx + sw + sp), min(rh, sy + sh + sp)
        sub_roi = roi[iy0:iy1, ix0:ix1]
        sub_stroke = stroke[iy0:iy1, ix0:ix1]
        sub_roi[:, :] = cv2.inpaint(sub_roi, sub_stroke, 4, cv2.INPAINT_TELEA)
        return

    if mode == "white":
        bg = np.array([255, 255, 255], np.uint8)
    elif box.bg:
        bg = np.array([int(c) for c in box.bg[:3]], np.uint8)
    else:
        # 取偏亮的那些像素的中位数当底色（排除文字笔画），用直方图求分位数避免整块排序
        if gray is None:
            gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
        if hist is None:
            hist = cv2.calcHist([gray], [0], mask, [256], [0, 256]).ravel()
        thr = int(np.searchsorted(np.cumsum(hist), hist.sum() * 0.65))
        bmask = ((gray >= thr) & (mask > 0)).astype(np.uint8) * 255
        cnt = int(np.count_nonzero(bmask))
        if cnt:
            bg = np.array([
                int(np.searchsorted(
                    np.cumsum(cv2.calcHist([roi], [c], bmask, [256], [0, 256]).ravel()),
                    cnt * 0.5,
                ))
                for c in range(3)
            ], np.uint8)
        else:
            bg = np.array([255, 255, 255], np.uint8)

    # 平涂 + 羽化：纯内部像素直接整块赋值，仅对极窄边缘像素做浮点混合
    alpha_u8 = cv2.GaussianBlur(mask, (0, 0), 1.2)
    roi[alpha_u8 == 255] = bg
    edge = (alpha_u8 > 0) & (alpha_u8 < 255)
    if edge.any():
        a = (alpha_u8[edge].astype(np.float32) / 255.0)[:, None]
        roi[edge] = (roi[edge].astype(np.float32) * (1.0 - a) + bg.astype(np.float32) * a).astype(np.uint8)


def draw_boxes_on_image(img: Image.Image, boxes: list[TextBox], cfg: dict) -> dict[int, dict]:
    """在已完成擦除的 PIL 图上统一嵌字并更新 fit_size。"""
    active = [b for b in boxes if b.enabled and (b.tgt_text or "").strip()]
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
    return infos


def render_page_image(img_rgb: np.ndarray, boxes: list[TextBox], cfg: dict) -> tuple[Image.Image, dict[int, dict]]:
    """擦除所有启用的框，再统一嵌字，直接返回 PIL.Image 避免多余拷贝。"""
    canvas = img_rgb.copy()
    active = [b for b in boxes if b.enabled and (b.tgt_text or "").strip()]
    for b in active:
        erase(canvas, b, cfg)
    img = Image.fromarray(canvas)
    infos = draw_boxes_on_image(img, boxes, cfg)
    return img, infos


def render_page(img_rgb: np.ndarray, boxes: list[TextBox], cfg: dict) -> tuple[np.ndarray, dict[int, dict]]:
    """擦除所有启用的框，再统一嵌字（先擦后写，避免相互覆盖）。"""
    img, infos = render_page_image(img_rgb, boxes, cfg)
    return np.array(img), infos
