# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""流水线编排：检测 → 识别 → 翻译 → 嵌字。

每一阶段都把结果落盘到页面 JSON，因此任何一步都可以单独重跑。
"""
from __future__ import annotations

from collections import OrderedDict
import os
import threading
import time
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from . import detect as det
from . import ocr as ocr_mod
from . import render as render_mod
from . import store
from .models import PageDoc, Style, TextBox
from .translate import Translator, filter_glossary

Progress = Callable[[str, int, int, str], None]


def _noop(stage: str, done: int, total: int, msg: str) -> None:
    return


# ---------------------------------------------------------------- 单页准备

def detect_boxes(img_rgb: np.ndarray, cfg: dict) -> list[TextBox]:
    raw = det.detect_page(img_rgb, cfg.get("detect", cfg))
    boxes: list[TextBox] = []
    for i, r in enumerate(raw, start=1):
        # 画面上的白区偶尔会凑够形状判据混进来（大腿高光、衣褶缝隙）。这种空框
        # 会被 OCR 编出一句假台词，再当成译文画到画面上。检测端已经标了「稀薄墨迹」，
        # 这里保持可见但默认不处理，用户想翻可以手动启用。
        weak = bool(r.get("weak_text"))
        b = TextBox(
            id=i,
            polygon=r["polygon"],
            kind=r["kind"],
            enabled=r["kind"] != "free" and not weak,
            style=Style(
                direction="v" if r.get("vertical_hint") and cfg["render"].get("direction") == "v" else "h",
                line_spacing=float(cfg["render"].get("line_spacing", 1.12)),
                inset=float(cfg["render"].get("inset", 0.10)),
            ),
            note=("画面上的孤立文字，建议框，默认不处理" if r["kind"] == "free"
                  else "墨迹极少，疑似画面白区，默认不处理" if weak else ""),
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


def detect_only(src_dir: str | Path, page_name: str, cfg: dict,
                force_detect: bool = False) -> tuple[PageDoc | None, "np.ndarray | None"]:
    """只做检测（气泡定位 + 语种判断），不跑 OCR、不写盘。

    拆出来是为了批量任务能**并行检测**：检测是纯 CPU 的 OpenCV 计算、会释放 GIL，
    而 OCR 模型不是线程安全的。所以「多线程检测 → 单线程 OCR」既快又不用给每个
    线程复制一份模型。

    返回 (doc, img)：
      - img 非 None：刚做完检测，调用方接着调 `ocr_and_save`；
      - img 为 None：复用了盘上已有的页面数据，不需要再算。
    """
    src_dir = Path(src_dir)
    doc = None if force_detect else store.load_page(src_dir, page_name)

    if doc is not None and doc.boxes:
        return doc, None

    img = det.load_image(str(src_dir / page_name))
    h, w = img.shape[:2]
    boxes = detect_boxes(img, cfg)
    doc = PageDoc(page=page_name, width=w, height=h, boxes=boxes)
    if not boxes:
        doc.warnings.append("未检测到任何文字区域")

    forced = (cfg.get("source_lang") or "auto").lower()
    doc.lang = forced if forced in ("ja", "en") else ""
    return doc, img


def ocr_and_save(src_dir: str | Path, doc: PageDoc, img, cfg: dict,
                 keep_existing_text: bool = False) -> PageDoc:
    """逐框 OCR 并把页面数据落盘（检测之后的第二步）。

    裁剪逐框做（会失败），识别**整页一次批量送进模型**：自回归解码在 batch 维上是
    并行的，实测 8 框一批比逐框快 4 倍左右，输出完全一致。

    日文走 `recognize_block`：一块文字先按书写方向切成行、长行再切成小块。
    manga-ocr 的预处理会把输入硬压成 224×224，整段文字直接送进去必糊
    （详见 ocr.split_text_block 的注释）。

    keep_existing_text：给「只重跑 OCR」用。框是用户自己的（可能手工补的、原文可能
    手打过），重跑时如果这一块读不出字，就保留原来的原文，不把手上已有的东西抹掉。
    """
    src_dir = Path(src_dir)
    if not doc.lang:
        doc.lang = _page_lang(img, doc.boxes, cfg)
    engine = ocr_mod.get_engine(doc.lang)

    crops: list = []
    crop_errors: dict[int, str] = {}
    for i, b in enumerate(doc.boxes):
        try:
            crops.append(ocr_mod.crop_text_region(img, b.polygon))
        except Exception as e:
            crops.append(None)
            crop_errors[i] = str(e)
    if doc.lang == "ja":
        texts = ocr_mod.recognize_block(engine, crops)
    else:
        texts = ocr_mod.recognize_many(engine, crops, batch=8)

    for i, b in enumerate(doc.boxes):
        if i in crop_errors:
            b.src_text = ""
            b.status = "failed"
            b.note = f"OCR 失败：{crop_errors[i]}"
            if b.enabled:
                b.enabled = False
            continue
        text = texts[i]
        if not text and keep_existing_text and (b.src_text or "").strip():
            # 同一块以前认得出、这次认不出（多半是空白或线稿），别把旧原文清掉
            b.note = "重跑 OCR 没读出文字，保留了原来的原文"
            continue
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


def prepare_page(src_dir: str | Path, page_name: str, cfg: dict, force_detect: bool = False) -> PageDoc:
    """检测 + OCR，结果写盘。已存在且非强制时直接复用。"""
    doc, img = detect_only(src_dir, page_name, cfg, force_detect)
    if doc is None or img is None:
        return doc
    return ocr_and_save(src_dir, doc, img, cfg)


# ---------------------------------------------------------------- 术语表

GLOSSARY_MIN_ITEMS = 8


def glossary_items(docs: list[PageDoc]) -> list[dict]:
    """整书全部待翻原文，按页序。

    用 pending() 而不是「还没翻过的框」：部分页已经翻过时，若只拿剩下的当样本，
    正好缺掉已翻那几页——而人名、称谓往往最先出现在开头几页，缺了它们，
    提出来的表就是残的。
    """
    out: list[dict] = []
    for doc in docs:
        for b in doc.pending():
            out.append({"text": b.src_text.strip(), "page": doc.page})
    return out


def merge_glossary(old_terms: list[dict], new_terms: list[dict]) -> tuple[list[dict], int, list[str]]:
    """把新提取的结果并进旧表，手改过的条目优先保留。

    重新提取只是「再问一次模型」，它不知道你改过什么；直接替换会把校对成果抹掉。
    所以 manual 条目一律保留——包括模型这次压根没提到的那些。
    返回 (合并后的表, 保留的手改条数, 与提取结果冲突的 src 列表)。
    """
    prev = {t["src"]: t for t in old_terms}
    out: list[dict] = []
    kept = 0
    conflicts: list[str] = []
    for t in new_terms:
        old = prev.pop(t["src"], None)
        if old and old.get("manual"):
            out.append(old)
            kept += 1
            if old.get("zh") != t.get("zh"):
                conflicts.append(old["src"])
        else:
            out.append({"src": t["src"], "zh": t["zh"], "manual": False})
    for old in prev.values():
        if old.get("manual"):
            out.append(old)
            kept += 1
    return out, kept, conflicts


def build_glossary_now(src_dir: str | Path, docs: list[PageDoc], cfg: dict) -> tuple[dict, list[str]]:
    """显式提取：扫全书原文 → 问模型 → 与盘上旧表合并 → 落盘。"""
    items = glossary_items(docs)
    tr = Translator(cfg)
    terms, warns = tr.build_glossary(items)
    old = store.load_glossary(src_dir)
    if not terms:
        # 提取失败或为空时，绝不用空表覆盖手工做好的那张
        if old["terms"]:
            warns.append("本次提取没有结果，盘上原有术语表保持不变")
        return old, warns
    merged, kept, conflicts = merge_glossary(old["terms"], terms)
    if kept:
        warns.append(f"保留 {kept} 条手改过的译法")
    if conflicts:
        warns.append("与提取结果不同、已按手改保留：" + "、".join(conflicts[:5]))
    data = {
        "terms": merged,
        "based_on": {"count": len(items), "pages": len(docs)},
        "extracted_at": time.time(),
        "model": tr.model,
    }
    store.save_glossary(src_dir, data)
    return data, warns


def prepare_glossary(src_dir: str | Path, docs: list[PageDoc], cfg: dict,
                     explicit: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    """决定这一轮翻译用哪张术语表。

    优先级：调用方显式传入 > 盘上已有的 > 自动提取（开关开、样本够）。
    「盘上有就不再自动提」是关键——否则每次点翻译都多一次 API 调用，
    而且会把用户手改过的译法冲掉。
    """
    if explicit is not None:
        return explicit, []
    saved = store.load_glossary(src_dir)
    if saved["terms"]:
        return saved["terms"], []
    tr = Translator(cfg)
    if not tr.use_glossary:
        return [], ["未启用术语表"]
    items = glossary_items(docs)
    if len(items) < GLOSSARY_MIN_ITEMS:
        return [], [f"对白只有 {len(items)} 条（不足 {GLOSSARY_MIN_ITEMS} 条），跳过术语提取"]
    data, warns = build_glossary_now(src_dir, docs, cfg)
    return data["terms"], warns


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
    terms, gl_warns = prepare_glossary(src_dir, docs, cfg, explicit=glossary)

    result, warnings = tr.translate(items, terms, should_stop=should_stop)
    warnings = gl_warns + warnings

    for gid, zh in result.items():
        pair = idmap.get(gid)
        if not pair:
            continue
        doc, b = pair
        b.tgt_text = zh
        b.status = "translated"

    for doc in docs:
        store.save_page(src_dir, doc)
    # 翻译失败是「批次级」的（第 N 批 120 条全挂），跟具体哪一页没关系。
    # 以前把它 extend 进每一页的 warnings，50 页的书翻 3 批失败就在 50 份 JSON 里
    # 各塞 3 条一模一样的话，而界面从来不读 doc.warnings——纯粹是往下沉垃圾，
    # 而且重跑一次只增不减。这些消息走 translate_docs 的返回值，由调用方
    # 记进任务日志（/api/job 的 warnings + log）。
    return result, warnings, terms


# ---------------------------------------------------------------- 单框重翻译

def _center(b: TextBox) -> tuple[float, float]:
    xs = [p[0] for p in b.polygon] or [0]
    ys = [p[1] for p in b.polygon] or [0]
    return sum(xs) / len(xs), sum(ys) / len(ys)


def box_context(doc: PageDoc, box: TextBox, limit: int = 8) -> str:
    """同页离得最近的几个框，作为单框重翻译的上下文。

    挨得近的多半在同一个画面、同一段对话里；已翻好的条目带上译文，
    能把这一页的人名和称谓钉住。只读，不改任何数据。
    """
    cx, cy = _center(box)
    near: list[tuple[float, TextBox]] = []
    for b in doc.boxes:
        if b is box or not (b.src_text or "").strip():
            continue
        bx, by = _center(b)
        near.append((((bx - cx) ** 2 + (by - cy) ** 2) ** 0.5, b))
    near.sort(key=lambda t: t[0])
    lines = []
    for _, b in near[:max(0, limit)]:
        zh = (b.tgt_text or "").strip()
        lines.append(f"- {b.src_text.strip()}" + (f" → {zh}" if zh else ""))
    return "\n".join(lines)


def translate_box(doc: PageDoc, box: TextBox, cfg: dict,
                  context: bool = True, glossary: list[dict] | None = None) -> tuple[str, list[str]]:
    """只翻一个框，一次请求。返回 (译文, warnings)。

    和整页翻译的区别：不建术语表（那要额外一次请求），但「不建」不等于「不用」——
    调用方从盘上读好整表传进来，这里按命中筛过再送，人名才不会跨页各翻各的。
    同页邻框仍作为上下文一起送。
    """
    text = (box.src_text or "").strip()
    if not text:
        raise ValueError("这个框还没有原文，先识别或手填原文")
    tr = Translator(cfg)
    items = [{"id": 1, "text": text, "page": doc.page,
              "vertical": box.style.direction == "v"}]
    ctx = box_context(doc, box) if context else ""
    hits = filter_glossary(glossary or [], text)
    result, warnings = tr.translate(items, hits, context=ctx)
    return (result.get(1) or "").strip(), warnings


# ---------------------------------------------------------------- 渲染

_RENDER_CACHE_LOCK = threading.Lock()
_SRC_IMG_CACHE: OrderedDict[tuple[str, int, int], np.ndarray] = OrderedDict()
_ERASED_CACHE: dict[str, object] = {"key": None, "img": None}


def _src_cache_key(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return (os.path.normcase(os.path.abspath(str(path))), int(st.st_size), int(st.st_mtime_ns))


def _load_source_cached(path: Path) -> tuple[tuple[str, int, int], np.ndarray]:
    key = _src_cache_key(path)
    with _RENDER_CACHE_LOCK:
        hit = _SRC_IMG_CACHE.get(key)
        if hit is not None:
            _SRC_IMG_CACHE.move_to_end(key)
            return key, hit
    arr = det.load_image(str(path))
    with _RENDER_CACHE_LOCK:
        _SRC_IMG_CACHE[key] = arr
        _SRC_IMG_CACHE.move_to_end(key)
        while len(_SRC_IMG_CACHE) > 2:
            _SRC_IMG_CACHE.popitem(last=False)
    return key, arr


def _erased_cache_key(src_key: tuple[str, int, int], active: list[TextBox], bg_mode: str) -> tuple:
    box_sig = tuple(
        (
            int(b.id),
            tuple((int(p[0]), int(p[1])) for p in b.polygon),
            tuple(int(c) for c in b.bg) if b.bg else None,
        )
        for b in active
    )
    return (src_key, bg_mode, box_sig)


def render_doc(src_dir: str | Path, doc: PageDoc, cfg: dict, use_cache: bool = True,
               defer_disk: bool = False) -> Path:
    src_dir = Path(src_dir)
    # 没有需要嵌字的框（没译文 / 全被排除 / 全是拟声词）→ 原图直接复制过去。
    # 既不重新编码掉画质，也保证输出目录是完整的一整套，缺页就没法打包阅读。
    active = [b for b in doc.boxes if b.enabled and (b.tgt_text or "").strip()]
    if not active:
        path = store.copy_original(src_dir, doc.page, defer_disk=defer_disk)
        doc.rendered = False   # 只是原样输出，不算「已出图」——列表黄点仍提示这页还没翻
    else:
        src_path = src_dir / doc.page
        if use_cache:
            from PIL import Image

            src_key = _src_cache_key(src_path)
            bg_mode = str(cfg.get("render", {}).get("bg_mode", "auto"))
            e_key = _erased_cache_key(src_key, active, bg_mode)
            with _RENDER_CACHE_LOCK:
                base_pil = _ERASED_CACHE["img"] if _ERASED_CACHE["key"] == e_key else None
            if base_pil is None:
                _, img = _load_source_cached(src_path)
                canvas = img.copy()
                for b in active:
                    render_mod.erase(canvas, b, cfg)
                base_pil = Image.fromarray(canvas)
                with _RENDER_CACHE_LOCK:
                    _ERASED_CACHE["key"] = e_key
                    _ERASED_CACHE["img"] = base_pil
            work_pil = base_pil.copy()
            render_mod.draw_boxes_on_image(work_pil, doc.boxes, cfg)
            path = store.save_image(work_pil, src_dir, doc.page, defer_disk=defer_disk)
        else:
            img = det.load_image(str(src_path))
            out_pil, _infos = render_mod.render_page_image(img, doc.boxes, cfg)
            path = store.save_image(out_pil, src_dir, doc.page, defer_disk=defer_disk)
        doc.rendered = True
    store.save_page(src_dir, doc)
    return path
