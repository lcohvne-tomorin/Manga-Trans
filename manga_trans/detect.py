# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""文字区域检测：纯 OpenCV，无模型、离线可用。

思路是「封闭白区」：
  1. 把深色笔画二值化（描边、文字、线条）。
  2. 轻微膨胀，闭合气泡描边的细小缺口。
  3. 从页面四边泛洪，标出「外部白」（页面背景、画格之间的留白）。
  4. 剩下的白区就是被线条围起来的气泡内部 / 旁白框。
  5. 再用「区域内暗像素占比」确认里面确实有字，排除纯装饰白块。

这套方法对标准对话气泡和矩形旁白框非常稳，对压在画面上、没有封闭轮廓的
手写拟声词无能为力——那部分交给自由文字扫描（只作建议框，默认不处理）。
"""
from __future__ import annotations

import math

import cv2
import numpy as np

STROKE_DARK = 128

# 「笔画块 / 长线条」的分界是按 900×1300 的样例页调的。扫描版和数字版的分辨率
# 差别很大（4441×6213 那类页面面积是这个的 23 倍），同一个字在高分辨率页上
# 墨迹能到 1300~1900 像素——硬编码 900 会把**每个汉字都判成长线条**，
# 于是 line_ink 爆表、整块气泡被拒，最后只剩自由文字扫出来的碎片（又碎又漏）。
# 所以按页面面积缩放这个阈值，基准就是上面那套参考尺寸。
REF_PAGE_AREA = 900.0 * 1300.0

# 「一个字符的墨迹」在参考页上约 15 像素起步；这个下限同样要按面积缩放，
# 否则高分页上 15~40 像素的**网点小点**会被当成字符块（见 charlike 处的注释）。
CHAR_MIN_PX = 15.0


def stroke_area_scale(h: int, w: int) -> float:
    """页面相对参考尺寸的「面积」倍数（阈值是面积单位，所以直接按面积比缩放）。"""
    return max(1.0, (float(h) * float(w)) / REF_PAGE_AREA)


def _region_polygon(mask: np.ndarray) -> tuple[list[list[int]], np.ndarray | None]:
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return [], None
    c = max(cnts, key=cv2.contourArea)
    peri = cv2.arcLength(c, True)
    approx = cv2.approxPolyDP(c, max(1.5, 0.012 * peri), True)
    pts = [[int(p[0][0]), int(p[0][1])] for p in approx]
    if len(pts) < 3:
        x, y, w, h = cv2.boundingRect(c)
        pts = [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]
    return pts, c


def _poly_bbox(pts: list[list[int]]) -> tuple[int, int, int, int]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return int(min(xs)), int(min(ys)), int(max(xs) - min(xs)), int(max(ys) - min(ys))


def _iou(a: list[list[int]], b: list[list[int]]) -> float:
    ax, ay, aw, ah = _poly_bbox(a)
    bx, by, bw, bh = _poly_bbox(b)
    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _covered(poly: list[list[int]], existing: list[dict]) -> bool:
    """自由文字块是否已经落在某个气泡框里（是的话就不该重复提）。"""
    x, y, w, h = _poly_bbox(poly)
    cx, cy = x + w // 2, y + h // 2
    for e in existing:
        if _iou(poly, e["polygon"]) > 0.25:
            return True
        pts = np.array(e["polygon"], dtype=np.int32)
        if cv2.pointPolygonTest(pts, (float(cx), float(cy)), False) >= 0:
            return True
    return False


def _enclosed_by_main_network(sel: np.ndarray, x0: int, y0: int, dark: np.ndarray,
                              lab_dark: np.ndarray, st_dark: np.ndarray,
                              w: int, h: int, cfg: dict) -> bool:
    """判断包住该区域的线是否属于「横跨大半页的主线网」。

    气泡的描边是独立的一圈；人物轮廓/衣褶的线则连成一整张网。
    只在这张网的长宽都接近整页时才判为画面（阈值放得很宽，避免误伤真气泡）。
    """
    span = float(cfg.get("max_network_span", 0.70))
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    m = sel.astype(np.uint8)
    ring = cv2.dilate(m, k) - m
    bh, bw = m.shape[:2]
    sub_dark = dark[y0:y0 + bh, x0:x0 + bw]
    sub_lab = lab_dark[y0:y0 + bh, x0:x0 + bw]
    ys, xs = np.where((ring > 0) & (sub_dark > 0))
    if len(xs) < 20:
        return False
    ids = sub_lab[ys, xs]
    ids = ids[ids > 0]
    if len(ids) == 0:
        return False
    dom = int(np.bincount(ids).argmax())
    if dom >= len(st_dark):
        return False
    _, _, bw2, bh2 = (int(v) for v in st_dark[dom][:4])
    return bw2 > w * span and bh2 > h * span


def detect_page(img_rgb: np.ndarray, cfg: dict, trace: list | None = None) -> list[dict]:
    """返回候选文字区域列表（未翻译的原始框）。

    trace：可选列表。传入时，每个被丢弃的候选区域都会追加一条
    `{rect, reject, ...数值}`，用来看「这块为什么没被识别」。正常调用传 None。
    """
    h, w = img_rgb.shape[:2]
    page_area = float(h * w)
    gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)

    # 1) 深色笔画
    _, dark = cv2.threshold(gray, STROKE_DARK, 255, cv2.THRESH_BINARY_INV)
    # 2) 闭缺口
    gap = max(0, int(cfg.get("close_gap", 2)))
    if gap:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (gap * 2 + 1, gap * 2 + 1))
        dark_closed = cv2.dilate(dark, k, iterations=1)
    else:
        dark_closed = dark

    # 3) 泛洪找出外部白
    free = cv2.bitwise_not(dark_closed)
    flood = free.copy()
    mask = np.zeros((h + 2, w + 2), np.uint8)
    for seed in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]:
        if flood[seed[1], seed[0]] == 255:
            cv2.floodFill(flood, mask, seed, 128)
    outside = (flood == 128) | (flood == 0)
    enclosed = np.where(free == 255, np.where(outside, 0, 255), 0).astype(np.uint8)

    # 4) 连通域筛选
    n, labels, stats, _ = cv2.connectedComponentsWithStats((enclosed > 0).astype(np.uint8), 8)
    # 全页深色笔画的连通域：用来判断「包住这块白区的线」是不是主线网
    n_dark, lab_dark, st_dark, _ = cv2.connectedComponentsWithStats((dark > 0).astype(np.uint8), 8)
    cands: list[dict] = []
    min_r = float(cfg.get("min_area_ratio", 0.0006))
    max_r = float(cfg.get("max_area_ratio", 0.25))
    min_luma = float(cfg.get("min_luma", 165))
    min_tr = float(cfg.get("min_text_ratio", 0.004))
    max_tr = float(cfg.get("max_text_ratio", 0.55))
    min_fill = float(cfg.get("min_fill", 0.50))
    min_circ = float(cfg.get("min_circularity", 0.60))
    min_charlike = int(cfg.get("min_charlike", 2))
    max_line_ink = float(cfg.get("max_line_ink", 0.35))

    def _drop(x: int, y: int, bw: int, bh: int, why: str, **kv) -> None:
        """记录一次拒绝（只在 trace 打开时生效）。"""
        if trace is not None:
            trace.append({"rect": [x, y, bw, bh], "reject": why, **kv})

    for i in range(1, n):
        x, y, bw, bh, area = (int(v) for v in stats[i])
        if bw < 28 or bh < 24:
            _drop(x, y, bw, bh, "too_small", got=f"{bw}x{bh}", limit="28x24")
            continue
        ratio = area / page_area
        if ratio < min_r or ratio > max_r:
            _drop(x, y, bw, bh, "area_ratio", got=round(ratio, 5),
                  limit=[min_r, max_r])
            continue
        fill_ratio = area / float(bw * bh)
        if fill_ratio < min_fill:      # 网点铺满的画格会碎成 fill≈0.3 的碎块
            _drop(x, y, bw, bh, "fill", got=round(fill_ratio, 3), limit=min_fill)
            continue

        sub = gray[y:y + bh, x:x + bw]
        lab = labels[y:y + bh, x:x + bw] == i
        if lab.sum() < 50:
            _drop(x, y, bw, bh, "region_px", got=int(lab.sum()), limit=50)
            continue

        # 文字外接框（暗像素）—— 注意：白域本身不含文字笔画，
        # 所以必须用「填实后的多边形」当选区，不能拿白域标签当选区。
        #
        # 这里只在区域自己的 bbox 里建掩码，不再每次都造一张全页（4441×6213 时
        # 是 27 MB）再 findContours：84 个候选 × 全页扫描是检测里最贵的一笔，
        # 裁剪后等价（只是平移了原点），结果一模一样。
        local = lab.astype(np.uint8)
        poly_local, contour = _region_polygon(local)
        if len(poly_local) < 3 or contour is None:
            _drop(x, y, bw, bh, "no_contour")
            continue
        poly = [[px + x, py + y] for px, py in poly_local]

        # 圆度 4πA/P²：气泡是闭合的圆润曲线（≈0.8），人物轮廓围出来的白区
        # 边界又长又绕（≈0.3）。这一项是区分「气泡」和「线稿缝隙」的关键。
        c_area = float(cv2.contourArea(contour))
        c_peri = float(cv2.arcLength(contour, True))
        circ = (4.0 * math.pi * c_area / (c_peri * c_peri)) if c_peri > 1 else 0.0

        region = np.zeros((bh, bw), np.uint8)
        cv2.fillPoly(region, [np.array(poly_local, dtype=np.int32)], 1)
        sel = region > 0
        if sel.sum() < 50:
            _drop(x, y, bw, bh, "sel_px", got=int(sel.sum()), limit=50)
            continue

        luma = float(sub[sel].mean())
        if luma < min_luma:
            _drop(x, y, bw, bh, "luma", got=round(luma, 1), limit=min_luma)
            continue

        dark_in = (sub < STROKE_DARK) & sel
        text_ratio = float(dark_in.sum()) / float(sel.sum())
        if text_ratio < min_tr or text_ratio > max_tr:
            _drop(x, y, bw, bh, "text_ratio", got=round(text_ratio, 4),
                  limit=[min_tr, max_tr])
            continue

        ys_, xs_ = np.where(dark_in)
        if len(xs_) < 8:
            _drop(x, y, bw, bh, "ink_px", got=len(xs_), limit=8)
            continue
        tx0, tx1 = int(xs_.min()) + x, int(xs_.max()) + x
        ty0, ty1 = int(ys_.min()) + y, int(ys_.max()) + y
        tw, th = tx1 - tx0, ty1 - ty0
        if tw < 10 or th < 10:
            _drop(x, y, bw, bh, "text_box", got=f"{tw}x{th}", limit="10x10")
            continue

        # 笔画 vs 网点：文字笔画的连通块明显更大，网点则是成千上万个 2~4 像素小点。
        nn, _, ss, _ = cv2.connectedComponentsWithStats(dark_in.astype(np.uint8), 8)
        sizes_all = [int(ss[k][4]) for k in range(1, nn) if ss[k][4] >= 3]
        if not sizes_all:
            _drop(x, y, bw, bh, "no_stroke")
            continue
        mean_stroke = float(np.mean(sizes_all))
        if mean_stroke < float(cfg.get("min_stroke_area", 15)) or len(sizes_all) > int(cfg.get("max_strokes", 400)):
            _drop(x, y, bw, bh, "stroke", got=round(mean_stroke, 1),
                  strokes=len(sizes_all),
                  limit=[float(cfg.get("min_stroke_area", 15)),
                         int(cfg.get("max_strokes", 400))])
            continue

        # 字块 vs 长线条：真文字是一堆大小相近的小连通块；线稿是被切开的长曲线。
        # 上限随页面分辨率缩放（见 stroke_area_scale）：高分页上单个字就有上千像素，
        # 而线稿连通块通常还要大一个量级。
        scale = stroke_area_scale(h, w)
        line_thr = 900.0 * scale
        sizes = [int(ss[k][4]) for k in range(1, nn) if ss[k][4] >= 8]
        charlike = sum(1 for s in sizes if 15 <= s <= line_thr)
        # 另一份「真的像字符」的计数：下限也按面积缩放。高分页上 15~40 像素的网点小点
        # 会被上面那行算成字符块，白区靠一堆小点就能凑够数；这份计数只给
        # 「线网豁免」用（见下面的 main_network），不动保守的 charlike 判据。
        char_big = sum(1 for s in sizes if max(15.0, CHAR_MIN_PX * scale) <= s <= line_thr)
        total_ink = sum(sizes) or 1
        line_ink = sum(s for s in sizes if s > line_thr) / total_ink
        if line_ink > max_line_ink:
            _drop(x, y, bw, bh, "line_ink", got=round(line_ink, 3), limit=max_line_ink)
            continue
        if charlike < min_charlike:
            _drop(x, y, bw, bh, "charlike", got=charlike, limit=min_charlike)
            continue

        # 形状：圆润的闭合气泡，或填得很满的矩形旁白框；其余算画面缝隙
        # 注意这里用轮廓面积算填充率——标签面积不含边界像素，会把矩形算成 0.93
        fill_c = c_area / float(bw * bh) if bw * bh else 0.0
        rect_like = fill_c >= 0.93 and ratio <= 0.12
        if not rect_like and circ < min_circ:
            _drop(x, y, bw, bh, "circularity", got=round(circ, 3), limit=min_circ)
            continue

        # 包住这块白区的线，如果属于横跨大半页的主线网，那就是画的一部分。
        # 但气泡贴到画格边框时，它的描边会和主线网连成同一个连通块（实测主导组件
        # bbox 跨 90% 页面宽），真气泡会被误杀。两条豁免：
        #   1) 圆度够高 → 独立闭合的圆润区域；
        #   2) **区域内有一堆字符级笔画（charlike 多）** → 它是装文字的容器。
        #      竖向长条气泡圆度只有 0.67~0.71，单靠圆度救不回来（实测这类页面上
        #      4 个真气泡全被这条误杀，用户看到「有的能识别有的不能」）。
        #      画面上的白区（大腿高光、衣褶缝隙）虽然形状也像，但里面不会有 6 个以上的字符块。
        if char_big < 6 and circ < 0.72 and _enclosed_by_main_network(
                sel, x, y, dark, lab_dark, st_dark, w, h, cfg):
            _drop(x, y, bw, bh, "main_network", char_big=char_big)
            continue

        kind = _classify(area, bw, bh, tw, th)
        cands.append({
            "polygon": poly,
            "rect": [int(x), int(y), int(bw), int(bh)],
            "text_rect": [tx0, ty0, tw, th],
            "kind": kind,
            "vertical_hint": th > tw * 1.5,
            # 墨迹稀薄、又没有字符大小的笔画块：形状像气泡，但里面几乎没有字。
            # 调用方据此默认不处理（空框喂给 OCR 会编出一句假台词）。
            "weak_text": text_ratio < 0.012 and char_big < 2,
        })

    # 5) 去重（小框被大框包含的情况）
    cands.sort(key=lambda c: c["rect"][2] * c["rect"][3], reverse=True)
    kept: list[dict] = []
    for c in cands:
        if all(_iou(c["polygon"], k["polygon"]) < 0.55 for k in kept):
            kept.append(c)

    if cfg.get("free_text", True):
        # 注意：这一步没做降采样。试过缩到长边 1600/2200 再放大，能省 0.6 s/页，
        # 但会把画在画面上的手写拟声词（白描底、笔画细）整块漏掉——建议框本来就是给
        # 用户捡漏用的，漏掉真内容得不偿失。提速改由「按区域裁剪建掩码」和
        # 批量任务的多线程检测来承担。
        kept.extend(_detect_free_text(img_rgb, dark, kept, cfg))

    kept.sort(key=lambda c: (c["rect"][1] // 40, c["rect"][0]))
    return kept


def _classify(area: int, bw: int, bh: int, tw: int, th: int) -> str:
    fill = area / float(bw * bh)
    # 近乎实心矩形 → 旁白框
    if fill > 0.82 and 0.35 < bw / float(bh) < 6.0:
        return "narration"
    return "bubble"


def _bands_count(mask: np.ndarray) -> tuple[int, int]:
    """数「有墨」的连续带：返回 (列带数, 行带数)。

    竖排台词在水平方向上是好几条分开的列；横排是好几行。
    单个拟声词往往只有 1 列 1 行——这是把对白文字跟拟声词分开的关键。
    """
    if mask.size == 0:
        return 0, 0

    def count(on: np.ndarray) -> int:
        edges = np.diff(np.concatenate(([0], on.astype(np.uint8), [0])))
        return int(np.count_nonzero(edges == 1))

    return count(mask.sum(axis=0) > 0), count(mask.sum(axis=1) > 0)


def _expand_to_outline(gray: np.ndarray, x: int, y: int, bw: int, bh: int,
                       h: int, w: int) -> tuple[int, int, int, int]:
    """把紧贴文字的框向四周扩到最近的深色描边（气泡内壁）。

    气泡被画破（尾巴开口）时，封闭白区法找不到它，只能靠文字团反推。
    每条边扫 7 条射线取**中位距离**，避免某一条射线正好撞上文字笔画/衣褶而跑偏；
    四个方向里少于 3 个有结果就保持原框（说明文字直接画在画面上，没有气泡轮廓）。
    """
    samples = 7
    dark_thr = STROKE_DARK

    def scan(side: str, cap: int) -> int | None:
        dists: list[int] = []
        for i in range(samples):
            if side in ("left", "right"):
                yy = min(h - 1, max(0, y + int((i + 0.5) * bh / samples)))
            else:
                xx = min(w - 1, max(0, x + int((i + 0.5) * bw / samples)))
            for k in range(1, cap + 1):
                if side == "left":
                    if x - k < 0:
                        break
                    px = gray[yy, x - k]
                elif side == "right":
                    if x + bw + k >= w:
                        break
                    px = gray[yy, x + bw + k]
                elif side == "top":
                    if y - k < 0:
                        break
                    px = gray[y - k, xx]
                else:
                    if y + bh + k >= h:
                        break
                    px = gray[y + bh + k, xx]
                if px < dark_thr:
                    dists.append(k)
                    break
        if len(dists) < samples // 2 + 1:
            return None
        return int(np.median(dists))

    caps = {
        "left": max(24, int(bw * 0.9)),
        "right": max(24, int(bw * 0.9)),
        "top": max(24, int(bh * 0.9)),
        "bottom": max(24, int(bh * 0.9)),
    }
    d = {side: scan(side, caps[side]) for side in caps}
    if sum(v is not None for v in d.values()) < 3:
        return x, y, bw, bh

    pad = 6   # 留一点间隙，别把描边本身包进框里
    left = max(0, x - (d["left"] or 0) + pad)
    right = min(w, x + bw + (d["right"] or 0) - pad)
    top = max(0, y - (d["top"] or 0) + pad)
    bottom = min(h, y + bh + (d["bottom"] or 0) - pad)
    if right - left < bw or bottom - top < bh:
        return x, y, bw, bh
    return left, top, right - left, bottom - top


def _detect_free_text(img_rgb: np.ndarray, dark: np.ndarray, existing: list[dict], cfg: dict) -> list[dict]:
    """找没有封闭气泡的孤立文字团（拟声词、框外旁白）。

    只作为「建议框」返回，调用方应把它们标记为 enabled=False。
    """
    h, w = img_rgb.shape[:2]
    page_area = float(h * w)
    gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)
    # 与主检测同样的分辨率问题：字块面积上限、字块外接框、黏字核都得跟着缩放，
    # 否则高分页上一个字就被当成「过大」丢掉，或者黏字核太小、把一列字粘不成团。
    area_scale = stroke_area_scale(h, w)
    len_scale = math.sqrt(area_scale)
    max_stroke_area = int(2500 * area_scale)
    max_stroke_side = int(90 * len_scale)

    n, labels, stats, _ = cv2.connectedComponentsWithStats((dark > 0).astype(np.uint8), 8)
    strokes = np.zeros((h, w), np.uint8)
    for i in range(1, n):
        x, y, bw, bh, area = (int(v) for v in stats[i])
        if area < 6 or area > max_stroke_area:
            continue
        if bw > max_stroke_side or bh > max_stroke_side:
            continue
        strokes[y:y + bh, x:x + bw] |= (labels[y:y + bh, x:x + bw] == i).astype(np.uint8)

    # 把字块黏成团
    kk = max(15, int(15 * len_scale))
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kk, kk))
    joined = cv2.dilate(strokes, k, iterations=2)
    n2, lab2, st2, _ = cv2.connectedComponentsWithStats(joined, 8)

    out: list[dict] = []
    max_n = int(cfg.get("free_text_max", 10))
    for i in range(1, n2):
        x, y, bw, bh, area = (int(v) for v in st2[i])
        if bw < 26 or bh < 26:
            continue
        ratio = (bw * bh) / page_area
        if ratio < 0.0008 or ratio > 0.05:
            continue
        if bw > w * 0.75 or bh > h * 0.55:
            continue

        block = strokes[y:y + bh, x:x + bw]
        ink = float(block.sum()) / float(bw * bh)
        if ink < 0.06 or ink > 0.45:
            continue

        # 周围要够亮，否则是在画面上
        ring = 8
        x0, y0 = max(0, x - ring), max(0, y - ring)
        x1, y1 = min(w, x + bw + ring), min(h, y + bh + ring)
        patch = gray[y0:y1, x0:x1]
        border = np.concatenate([patch[0, :], patch[-1, :], patch[:, 0], patch[:, -1]])
        if float(border.mean()) < 150:
            continue

        poly = [[x, y], [x + bw, y], [x + bw, y + bh], [x, y + bh]]
        if _covered(poly, existing):
            continue

        # 对白文字团 → 当成真文本框（而不是「建议框」）。
        #
        # 为什么需要这一步：气泡的尾巴常常是**开口**的（画到人物脸上就收笔），
        # 白色内部于是和页面背景连通 → 泛洪会把它判成「外部白」，整块气泡消失，
        # 只剩这团文字。用户在界面上看到的就是「有的气泡能识别、有的不能」。
        # 这类文字有很明显的特征：多列/多行、一堆大小相近的字符块，跟拟声词
        # （一两笔、巨大、往往是单行）区别很大。
        blk = strokes[y:y + bh, x:x + bw]
        char_lo = max(15.0, CHAR_MIN_PX * area_scale)
        char_hi = 900.0 * area_scale
        n3, _, ss3, _ = cv2.connectedComponentsWithStats(blk, 8)
        chars = [int(ss3[k2][4]) for k2 in range(1, n3)
                 if char_lo <= ss3[k2][4] <= char_hi]
        med = float(np.median(chars)) if chars else 0.0
        big = max(chars) if chars else 0
        cols, rows = _bands_count(blk)
        dialogue = (
            len(chars) >= 12
            and med > 0
            and big / med <= 6.0          # 拟声词是一两笔特别大的字，比值会爆
            and (cols >= 2 or rows >= 2)  # 多列/多行才是成段的台词
        )

        if dialogue:
            ex, ey, ew, eh = _expand_to_outline(gray, x, y, bw, bh, h, w)
            poly = [[ex, ey], [ex + ew, ey], [ex + ew, ey + eh], [ex, ey + eh]]
            if _covered(poly, existing):
                continue
            out.append({
                "polygon": poly,
                "rect": [int(ex), int(ey), int(ew), int(eh)],
                "text_rect": [int(x), int(y), int(bw), int(bh)],
                "kind": "bubble",
                "vertical_hint": eh > ew * 1.3,
            })
            continue

        out.append({
            "polygon": poly,
            "rect": [int(x), int(y), int(bw), int(bh)],
            "text_rect": [int(x), int(y), int(bw), int(bh)],
            "kind": "free",
            "vertical_hint": bh > bw * 1.3,
        })
        if len(out) >= max_n:
            break
    return out


def load_image(path: str) -> np.ndarray:
    """读图并统一成 RGB。支持中文路径、带透明通道的 PNG。"""
    import io

    from PIL import Image

    with open(path, "rb") as f:
        raw = f.read()
    img = Image.open(io.BytesIO(raw))
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img)
    return np.array(img.convert("RGB"))
