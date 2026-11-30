"""流水线编排：检测 → 识别 → 翻译 → 嵌字。

每一阶段都把结果落盘到页面 JSON，因此任何一步都可以单独重跑。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from . import detect as det
from . import ocr as ocr_mod
from . import render as render_mod
from . import store
from .models import PageDoc, Style, TextBox
from .translate import Translator

Progress = Callable[[str, int, int, str], None]


def _noop(stage: str, done: int, total: int, msg: str) -> None:
    return


# ---------------------------------------------------------------- 单页准备

def detect_boxes(img_rgb: np.ndarray, cfg: dict) -> list[TextBox]:
    raw = det.detect_page(img_rgb, cfg.get("detect", cfg))
    boxes: list[TextBox] = []
    for i, r in enumerate(raw, start=1):
        b = TextBox(
            id=i,
            polygon=r["polygon"],
            kind=r["kind"],
            enabled=r["kind"] != "free",   # 自由文字只作建议，默认不处理
            style=Style(
                direction="v" if r.get("vertical_hint") and cfg["render"].get("direction") == "v" else "h",
                line_spacing=float(cfg["render"].get("line_spacing", 1.12)),
                inset=float(cfg["render"].get("inset", 0.10)),
            ),
            note="" if r["kind"] != "free" else "画面上的孤立文字，建议框，默认不处理",
        )
        boxes.append(b)
    return boxes


def _page_lang(img_rgb: np.ndarray, boxes: list[TextBox], cfg: dict) -> str:
    """判定这一页是日文还是英文。只跑一两块样本，成本可忽略。"""
    forced = (cfg.get("source_lang") or "auto").lower()
    if forced in ("ja", "en"):
        return forced
    samples = sorted([b for b in boxes if b.enabled], key=lambda b: -b.area)[:2]
    if not samples:
        return "ja"
    kana_hit = 0
    ascii_hit = 0
    total = 0
    try:
        ja = ocr_mod.get_engine("ja")
        for b in samples:
            crop = ocr_mod.crop_text_region(img_rgb, b.polygon)
            t = ja.recognize(crop)
            total += 1
            if ocr_mod._KANA.search(t):
                kana_hit += 1
            ascii_hit += 1 if len(ocr_mod._ASCII_ALPHA.findall(t)) > 4 else 0
    except Exception:
        return "ja"
    if total and kana_hit == 0 and ascii_hit == total:
        return "en"
    return "ja"


def prepare_page(src_dir: str | Path, page_name: str, cfg: dict, force_detect: bool = False) -> PageDoc:
    """检测 + OCR，结果写盘。已存在且非强制时直接复用。"""
    src_dir = Path(src_dir)
    doc = None if force_detect else store.load_page(src_dir, page_name)
    img_path = src_dir / page_name

    if doc is not None and doc.boxes:
        return doc

    img = det.load_image(str(img_path))
    h, w = img.shape[:2]
    boxes = detect_boxes(img, cfg)
    doc = PageDoc(page=page_name, width=w, height=h, boxes=boxes)
    if not boxes:
        doc.warnings.append("未检测到任何文字区域")

    doc.lang = _page_lang(img, boxes, cfg)
    engine = ocr_mod.get_engine(doc.lang)

    for b in doc.boxes:
        try:
            crop = ocr_mod.crop_text_region(img, b.polygon)
            text = engine.recognize(crop).strip()
        except Exception as e:
            text = ""
            b.status = "failed"
            b.note = f"OCR 失败：{e}"
        b.src_text = text
        if text and store.is_sfx(text):
            b.kind = "sfx"
            b.enabled = False
            b.status = "skipped"
            b.note = "命中拟声词黑名单，保留原图"
        elif text:
            b.status = "ocr"
        else:
            b.status = "failed"
        if not text and b.enabled:
            b.enabled = False
            b.note = b.note or "未识别出文字"

    store.save_page(src_dir, doc)
    return doc


# ---------------------------------------------------------------- 翻译

def translate_docs(src_dir: str | Path, docs: list[PageDoc], cfg: dict,
                   glossary: list[dict] | None = None, should_stop: Callable[[], bool] | None = None):
    """跨页批量翻译。按页序编号，模型能看到前后文。

    should_stop：取消回调，命中时在批次之间收手，已翻好的部分照常落盘。
    """
    items: list[dict] = []
    idmap: dict[int, tuple[PageDoc, TextBox]] = {}
    seq = 1
    for doc in docs:
        for b in doc.pending():
            idmap[seq] = (doc, b)
            items.append({
                "id": seq,
                "text": b.src_text,
                "page": doc.page,
                "vertical": b.style.direction == "v",
            })
            seq += 1

    tr = Translator(cfg)
    if glossary is None and tr.use_glossary and len(items) >= 8 and not (should_stop and should_stop()):
        glossary = tr.build_glossary(items)

    result, warnings = tr.translate(items, glossary or [], should_stop=should_stop)

    for gid, zh in result.items():
        pair = idmap.get(gid)
        if not pair:
            continue
        doc, b = pair
        b.tgt_text = zh
        b.status = "translated"

    for doc in docs:
        doc.warnings.extend(w for w in warnings if w not in doc.warnings)
        store.save_page(src_dir, doc)
    return result, warnings, glossary or []


# ---------------------------------------------------------------- 渲染

def render_doc(src_dir: str | Path, doc: PageDoc, cfg: dict) -> Path:
    src_dir = Path(src_dir)
    # 没有需要嵌字的框（没译文 / 全被排除 / 全是拟声词）→ 原图直接复制过去。
    # 既不重新编码掉画质，也保证输出目录是完整的一整套，缺页就没法打包阅读。
    active = [b for b in doc.boxes if b.enabled and (b.tgt_text or "").strip()]
    if not active:
        path = store.copy_original(src_dir, doc.page)
        doc.rendered = False   # 只是原样输出，不算「已出图」——列表黄点仍提示这页还没翻
    else:
        img = det.load_image(str(src_dir / doc.page))
        out, infos = render_mod.render_page(img, doc.boxes, cfg)
        path = store.save_image(out, src_dir, doc.page)
        doc.rendered = True
    store.save_page(src_dir, doc)
    return path
