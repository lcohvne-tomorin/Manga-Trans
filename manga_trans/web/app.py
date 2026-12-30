# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""本地 Web 服务：唯一的用户入口。

所有操作都在 127.0.0.1 上跑，不对外开端口。
"""
from __future__ import annotations

import atexit
from contextlib import asynccontextmanager
import json
import os
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import __version__ as APP_VERSION
from .. import config as cfg_mod
from .. import detect as det
from .. import ocr as ocr_mod
from .. import pipeline
from .. import render as render_mod
from .. import store
from ..models import PageDoc, SchemaVersionError, Style, TextBox

ROOT = Path(__file__).resolve().parent.parent.parent
STATIC = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    store.start_auto_flush()
    try:
        yield
    finally:
        store.stop_auto_flush()


atexit.register(store.flush_pending_outputs)
app = FastAPI(title="Manga-Trans", docs_url=None, redoc_url=None, lifespan=_lifespan)


@app.exception_handler(SchemaVersionError)
def _schema_too_new(_request, exc: SchemaVersionError):
    """数据比程序新：明确拒绝，绝不按旧格式猜着读、更不能覆盖。"""
    return JSONResponse(status_code=409, content={"detail": str(exc)})

# ---------------------------------------------------------------- 任务状态

JOB: dict[str, Any] = {
    "running": False,
    "cancelled": False,
    "stage": "",
    "done": 0,
    "total": 0,
    "message": "",
    "error": "",
    "started_at": 0.0,
    "log": [],
    "warnings": [],
    "failed": 0,
}
_JOB_LOCK = threading.Lock()
# 协作式取消：任务线程每页开头看一次，命令式 kill 在 Python 里没有安全做法
_STOP = threading.Event()


def _job_is_running() -> bool:
    with _JOB_LOCK:
        return bool(JOB["running"])


def _assert_idle(action: str) -> None:
    """批量任务在跑时拒绝写操作。

    任务线程正在逐页 store.save_page()，前端再往同一份 JSON 写就是后写覆盖先写，
    谁的成果消失全看时序。宁可报错，也不静默丢数据。
    """
    if _job_is_running():
        raise HTTPException(
            409,
            f"批量任务运行中，暂时不能{action}。等任务结束，或点进度胶囊里的「取消任务」。",
        )


def _progress(stage: str, done: int, total: int, msg: str) -> None:
    with _JOB_LOCK:
        JOB.update(stage=stage, done=done, total=total, message=msg)
        JOB["log"].append(f"[{stage}] {msg}")
        if len(JOB["log"]) > 300:
            JOB["log"] = JOB["log"][-300:]


def _detect_workers(total: int) -> int:
    """并行检测用几个线程。

    默认 3~4 个：单页检测里 findContours/膨胀这些是单线程实现，多开几个才填得满核；
    但每页要占 100MB 上下（27MP 的 RGB + 几张掩码），开太多容易把内存吃穿。
    环境变量 MT_DETECT_WORKERS 可覆盖。
    """
    env = os.environ.get("MT_DETECT_WORKERS")
    if env:
        try:
            return max(1, int(env))
        except ValueError:
            pass
    cores = os.cpu_count() or 4
    return max(1, min(4, total, max(1, cores // 3)))


def _limit_cv_threads() -> None:
    """工作线程里关掉 OpenCV 的内部并行。

    多个 Python 线程各自再开 12 个 OpenCV 线程，只会互相抢核：实测 4 线程只快 1.24x，
    把 cv2 内部线程限成 1 之后能到 1.42x。
    """
    cv2.setNumThreads(1)


def _fail_page(name: str, stage: str, err: Exception) -> None:
    """单页出事只记一笔，不拖垮整本书。

    识别和嵌字以前是裸循环：一页截断的 jpg、一份比程序新的页面 JSON，
    抛出去就被最外层 except 接住，**这一页之后的所有页直接不再处理**，
    用户拿到的是一本残缺的漫画，而任务状态只显示笼统的「失败」。
    """
    msg = f"{name}：{stage}失败，已跳过（{type(err).__name__}: {err}）"
    with _JOB_LOCK:
        JOB["warnings"].append(msg)
        JOB["failed"] += 1
    _progress(stage, JOB["done"], JOB["total"], msg)


# ---------------------------------------------------------------- 请求体

class OpenReq(BaseModel):
    dir: str


class PageReq(BaseModel):
    dir: str
    name: str


class RenderReq(PageReq):
    flush: bool = False


class FlushReq(BaseModel):
    dir: str = ""


class SaveReq(BaseModel):
    dir: str
    doc: dict


class RunReq(BaseModel):
    dir: str
    pages: list[str] | None = None
    mode: str = "full"          # full / ocr / translate / render
    force: bool = False


class OcrReq(BaseModel):
    dir: str
    name: str
    box_id: int


class TranslateReq(BaseModel):
    dir: str
    name: str
    box_id: int
    # 是否带上同页邻框当上下文（仍是 1 次请求，不额外计费）
    context: bool = True


class AddBoxReq(BaseModel):
    dir: str
    name: str
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    # 钢笔补框：任意多边形顶点。给了就用它，x/y/w/h 被忽略。
    # 用 float 收，内部统一取整——前端偶尔会传出小数，没必要为这个回 422。
    points: list[list[float]] | None = None
    # true 表示这些点是钢笔逐个点出来的顶点：原样保留，不做抽稀简化。
    # 老客户端传的手绘套索轨迹不带这个标志，仍走 approxPolyDP 简化。
    pen: bool = False


class ConfigReq(BaseModel):
    config: dict


class PickReq(BaseModel):
    title: str = "选择漫画图片目录"
    initial: str = ""


# ---------------------------------------------------------------- 目录浏览

@app.post("/api/pick-folder")
def pick_folder(req: PickReq):
    """弹出 Windows 原生文件夹选择框。会一直等到用户选完或取消。

    对话框跑在服务端进程里，所以只有本机开着界面时才有效——这正是它的用途。
    """
    from ..winpicker import pick_folder as _pick

    try:
        path = _pick(req.title, req.initial or str(Path.home()))
    except Exception as e:
        raise HTTPException(501, f"系统对话框不可用：{e}")
    return {"path": path or "", "cancelled": not path}


@app.get("/api/drives")
def drives():
    out = []
    if os.name == "nt":
        import string

        for d in string.ascii_uppercase:
            p = f"{d}:\\"
            if os.path.exists(p):
                out.append({"name": p, "path": p})
    else:
        out.append({"name": "/", "path": "/"})
    return {"drives": out, "home": str(Path.home())}


@app.get("/api/list")
def list_dir(path: str = Query("")):
    if not path:
        base = Path.home()
    else:
        base = Path(path)
    if not base.exists() or not base.is_dir():
        raise HTTPException(400, f"目录不存在：{path}")

    dirs = []
    try:
        for p in sorted(base.iterdir(), key=lambda x: x.name.lower()):
            if p.is_dir() and not p.name.startswith("."):
                try:
                    n_imgs = sum(1 for f in p.iterdir() if f.suffix.lower() in store.IMAGE_EXTS)
                except Exception:
                    n_imgs = 0
                dirs.append({"name": p.name, "path": str(p), "images": n_imgs})
    except PermissionError:
        pass

    images = []
    try:
        for p in store.list_images(base):
            images.append({"name": p.name, "size": p.stat().st_size})
    except Exception:
        pass

    parent = str(base.parent) if base.parent != base else ""
    return {"path": str(base), "parent": parent, "dirs": dirs, "images": images}


@app.post("/api/open")
def open_dir(req: OpenReq):
    src = Path(req.dir)
    if not src.is_dir():
        raise HTTPException(400, "目录不存在")
    pages = []
    errors: list[str] = []
    for img in store.list_images(src):
        try:
            doc = store.load_page(src, img.name)
        except Exception as e:
            # 单页数据异常不该让整个目录打不开，记下来交给界面提示
            errors.append(f"{img.name}：{e}")
            pages.append({"name": img.name, "has_doc": False, "rendered": False,
                          "boxes": 0, "translated": 0, "lang": "", "version": 0,
                          "error": str(e)})
            continue
        out_exists = store.output_exists(src, img.name)
        pages.append({
            "name": img.name,
            "has_doc": doc is not None,
            "rendered": out_exists and (doc.rendered if doc else False),
            "boxes": len(doc.boxes) if doc else 0,
            "translated": sum(1 for b in doc.boxes if b.tgt_text) if doc else 0,
            "lang": doc.lang if doc else "",
            "version": store.output_version(src, img.name),
        })
    return {
        "dir": str(src),
        "out_dir": str(store.project_dir(src)),
        "pages": pages,
        "warnings": errors,
    }


# ---------------------------------------------------------------- 单页

@app.get("/api/page")
def get_page(dir: str, name: str, prepare: int = 0):
    src = Path(dir)
    doc = store.load_page(src, name)
    if (doc is None or prepare) and _job_is_running():
        raise HTTPException(409, "批量任务运行中，请等待任务完成后再初始化或重新检测页面。")
    if doc is None or prepare:
        doc = pipeline.prepare_page(src, name, cfg_mod.load_config(), force_detect=bool(prepare and doc))
    if doc is None:
        raise HTTPException(404, "页面不存在")
    return _doc_payload(src, doc)


def _doc_payload(src: Path, doc: PageDoc) -> dict:
    # 顺手算一遍每个框的实际字号（只算不画，很快），
    # 这样界面在「自动」模式下也能显示真实数值，方便抄到别的框。
    cfg = cfg_mod.load_config()
    for b in doc.boxes:
        if not (b.tgt_text or "").strip():
            b.fit_size = 0
            continue
        try:
            b.fit_size = int(render_mod.layout(b.tgt_text, b.polygon, b.style, cfg)["size"])
        except Exception:
            pass
    return {
        "doc": doc.to_dict(),
        "areas": {str(b.id): list(render_mod.area_for(b.style, b.polygon, cfg)) for b in doc.boxes},
        "out_exists": store.output_exists(src, doc.page),
        "version": store.output_version(src, doc.page),
        "fonts": [f["name"] for f in cfg_mod.discover_fonts()],
    }


@app.post("/api/page/save")
def save_page(req: SaveReq):
    """保存整页。带乐观锁：磁盘上的 updated_at 比前端读到的更新就拒绝。

    desktop.py 支持「复用已有实例再开一个窗口」，两个窗口编辑同一页时，
    后点的那个会静默覆盖先写的（`_assert_idle` 只挡批量任务，挡不住这个）。
    冲突时回 409 让前端重新打开这一页，比悄悄丢一半译文好。
    """
    _assert_idle("保存页面")
    src = Path(req.dir)
    doc = PageDoc.from_dict(req.doc)
    base = float(req.doc.get("updated_at") or 0)
    old = store.load_page(src, doc.page)
    if old is not None and base and old.updated_at and abs(old.updated_at - base) > 1e-3:
        raise HTTPException(
            409,
            "这一页刚被另一个窗口改过，你的保存已取消。请重新打开这一页再编辑，"
            "否则会覆盖对方的改动。",
        )
    doc.updated_at = time.time()
    store.save_page(src, doc)
    return {"ok": True, "version": time.time(), "updated_at": doc.updated_at}


@app.post("/api/page/render")
def render_page(req: RenderReq):
    _assert_idle("渲染页面")
    src = Path(req.dir)
    doc = store.load_page(src, req.name)
    if doc is None:
        raise HTTPException(404, "还没有这一页的数据，请先识别")
    try:
        cfg = cfg_mod.load_config()
        doc.updated_at = time.time()
        path = pipeline.render_doc(src, doc, cfg, use_cache=True, defer_disk=not req.flush)
        if req.flush:
            store.flush_pending_outputs(src)
    except Exception as e:
        raise HTTPException(500, f"渲染失败：{e}")
    return {"ok": True, "out": str(path), "version": store.output_version(src, req.name),
            "updated_at": doc.updated_at,
            "rendered": bool(doc.rendered),
            "pending_flush": store.pending_output_count(),
            "sizes": {str(b.id): int(b.fit_size) for b in doc.boxes},
            "areas": {str(b.id): list(render_mod.area_for(b.style, b.polygon, cfg)) for b in doc.boxes}}


@app.post("/api/page/detect")
def redetect(req: PageReq):
    _assert_idle("重新识别")
    src = Path(req.dir)
    try:
        doc = pipeline.prepare_page(src, req.name, cfg_mod.load_config(), force_detect=True)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(500, f"识别失败：{e}")
    return _doc_payload(src, doc)


@app.post("/api/page/ocr")
def reocr(req: OcrReq):
    # 只读不写盘，但 get_engine 要拿 _LOCK 排队：批量任务正在 OCR 时，
    # 这个请求会一直卡在那儿，界面看起来像「点了没反应」。
    _assert_idle("重新识别这一框")
    src = Path(req.dir)
    doc = store.load_page(src, req.name)
    if doc is None:
        raise HTTPException(404, "页面未初始化")
    box = doc.box(req.box_id)
    if box is None:
        raise HTTPException(404, "框不存在")
    img = det.load_image(str(src / req.name))
    lang = doc.lang or "ja"
    engine = ocr_mod.get_engine(lang)
    try:
        crop = ocr_mod.crop_text_region(img, box.polygon)
        # 日文走 recognize_block 切行切块，英文保持 RapidOCR 整块阅读顺序拼接
        if lang == "ja":
            text = ocr_mod.recognize_block(engine, [crop])[0]
        else:
            text = engine.recognize(crop).strip()
    except Exception as e:
        raise HTTPException(500, str(e))
    return {"text": text}


@app.post("/api/page/ocr-all")
def reocr_page(req: PageReq):
    """只重跑本页的 OCR，**不重新检测气泡框**。

    用户手工补的框、拖过的位置、文字框的样式与已有译文全部保留，只把原文按当前
    算法重算一遍。和「重新识别」（`/api/page/detect`，会重建全部框）区分开：
    改了 OCR 逻辑或者觉得某页认错字时，用这个不会把补的框冲掉。
    """
    _assert_idle("重识别文字")
    src = Path(req.dir)
    doc = store.load_page(src, req.name)
    if doc is None or not doc.boxes:
        raise HTTPException(400, "这一页还没有文本框，请先点「重新检测」检测气泡")
    try:
        img = det.load_image(str(src / req.name))
        doc.updated_at = time.time()
        # 框是用户自己的：这次读不出字的块保留原原文，不抹掉手打的内容
        doc = pipeline.ocr_and_save(src, doc, img, cfg_mod.load_config(),
                                    keep_existing_text=True)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(500, f"识别失败：{e}")
    return _doc_payload(src, doc)


@app.post("/api/page/translate")
def translate_box(req: TranslateReq):
    """单框重翻译：只花一次请求，不重跑整页。

    先把磁盘上的页面读出来（前端在调用前会 saveDoc），翻完只改这一个框再落盘，
    同页其它框的译文一个字都不动。
    """
    _assert_idle("翻译单框")
    src = Path(req.dir)
    doc = store.load_page(src, req.name)
    if doc is None:
        raise HTTPException(404, "页面未初始化")
    box = doc.box(req.box_id)
    if box is None:
        raise HTTPException(404, "框不存在")
    if not (box.src_text or "").strip():
        raise HTTPException(400, "这个框还没有原文，先识别或手填原文")
    cfg = cfg_mod.load_config()
    if not (cfg.get("api", {}).get("api_key") or "").strip():
        raise HTTPException(400, "未配置 API key，请点右上角「设置」填写")
    try:
        # 单框也要带术语表：整本翻到第 3 页和第 40 页，「先生」得是同一个译法。
        # 整表从盘上读，按命中筛过再送（一般在 0~3 条），几乎不增加 token。
        gl = store.load_glossary(src)["terms"]
        zh, warns = pipeline.translate_box(doc, box, cfg, context=req.context, glossary=gl)
    except Exception as e:
        raise HTTPException(502, f"翻译失败：{e}")
    if not zh:
        more = f"（{warns[0]}）" if warns else ""
        raise HTTPException(502, f"模型没有返回译文{more}")
    box.tgt_text = zh
    box.status = "translated"
    doc.updated_at = time.time()
    store.save_page(src, doc)
    return {"ok": True, "zh": zh, "box": box.to_dict(), "warnings": warns, "updated_at": doc.updated_at}


# ---------------------------------------------------------------- 术语表

class GlossarySaveReq(BaseModel):
    dir: str
    terms: list[dict]


class GlossaryBuildReq(BaseModel):
    dir: str


def _load_docs_for_glossary(src: Path) -> list[PageDoc]:
    """术语表要用整书原文。坏页直接跳过——一张表不值得因为某一页读不动就整个失败，
    这与批量任务里「失败页记账后继续」是同一个原则。"""
    docs: list[PageDoc] = []
    for p in store.list_images(src):
        try:
            d = store.load_page(src, p.name)
        except Exception:
            continue
        if d is not None:
            docs.append(d)
    return docs


@app.get("/api/glossary")
def get_glossary(dir: str = Query(...)):
    """盘上的术语表 + 当前全书实际对白条数。

    current 是给界面显示「87/94」用的：两个数不一致，说明提取之后又识别了新页，
    表可能缺词。这里只统计事实，不自动重提、不阻塞翻译。
    """
    src = Path(dir)
    if not src.is_dir():
        raise HTTPException(404, "目录不存在")
    data = store.load_glossary(src)
    items = pipeline.glossary_items(_load_docs_for_glossary(src))
    cfg = cfg_mod.load_config()
    return {
        **data,
        "current": {"count": len(items)},
        "use_glossary": bool(cfg.get("api", {}).get("use_glossary", True)),
    }


@app.put("/api/glossary")
def put_glossary(req: GlossarySaveReq):
    """保存手改。改过的条目一律标 manual，重新提取时才不会被模型覆盖。"""
    _assert_idle("修改术语表")
    src = Path(req.dir)
    if not src.is_dir():
        raise HTTPException(404, "目录不存在")
    old = store.load_glossary(src)
    prev = {t["src"]: t for t in old["terms"]}
    terms: list[dict] = []
    for t in req.terms:
        if not isinstance(t, dict):
            continue
        s = str(t.get("src") or "").strip()
        z = str(t.get("zh") or "").strip()
        if not s or not z:
            continue
        before = prev.get(s)
        # 译法与盘上不同 = 用户动过。原样提交的沿用原标记，
        # 否则「打开面板点一下保存」会把整张表全变成手改，之后重新提取就再也不更新了。
        manual = bool(t.get("manual")) or (before is not None and before.get("zh") != z)
        terms.append({"src": s, "zh": z, "manual": manual})
    data = {**old, "terms": terms}
    store.save_glossary(src, data)
    return {**data, "saved": len(terms)}


@app.post("/api/glossary/build")
def build_glossary_api(req: GlossaryBuildReq):
    """提取整话术语表。单次同步调用（不进任务队列），所以必须挂忙碌守卫。"""
    _assert_idle("提取术语表")
    src = Path(req.dir)
    if not src.is_dir():
        raise HTTPException(404, "目录不存在")
    cfg = cfg_mod.load_config()
    if not (cfg.get("api", {}).get("api_key") or "").strip():
        raise HTTPException(400, "未配置 API key，请点右上角「设置」填写")
    docs = _load_docs_for_glossary(src)
    if not docs:
        raise HTTPException(400, "没有可用的页面，先把整本识别一遍")
    items = pipeline.glossary_items(docs)
    if not items:
        raise HTTPException(400, "全书还没有识别出原文，先点「全部运行」或「仅批量识别」")
    try:
        data, warns = pipeline.build_glossary_now(src, docs, cfg)
    except Exception as e:
        raise HTTPException(502, f"术语提取失败：{e}")
    return {**data, "current": {"count": len(items)}, "warnings": warns}


def _resolve_add_polygon(req: AddBoxReq, img_w: int, img_h: int) -> list[list[int]]:
    """补框请求 → 轮廓。带 points 时用钢笔点集，否则用矩形四角。"""
    raw = [p for p in (req.points or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    if len(raw) >= 3:
        if len(raw) > 2000:
            raise HTTPException(400, "轮廓点数过多，请重新描一遍")
        clean: list[list[int]] = []
        for p in raw:
            x = max(0, min(img_w - 1, int(p[0])))
            y = max(0, min(img_h - 1, int(p[1])))
            # 相邻重复点没有信息量，先压掉
            if clean and abs(x - clean[-1][0]) + abs(y - clean[-1][1]) < 2:
                continue
            clean.append([x, y])
        if (len(clean) >= 4
                and abs(clean[0][0] - clean[-1][0]) + abs(clean[0][1] - clean[-1][1]) < 3):
            clean.pop()  # 首尾重合（钢笔点回起点 / 老套索画满一圈）
        if len(clean) < 3:
            raise HTTPException(400, "轮廓至少要 3 个点，请重新描一遍")
        # 钢笔每次点击就是一个顶点，点不多、也不抖，原样保留才不辜负用户手工对的位置；
        # 老客户端的套索轨迹是手画的一长串点，仍按原来的逻辑抽稀。
        if req.pen:
            return clean
        arr = np.array(clean, dtype=np.int32).reshape(-1, 1, 2)
        peri = float(cv2.arcLength(arr, True))
        eps = max(1.5, peri * 0.004)
        approx = cv2.approxPolyDP(arr, eps, True).reshape(-1, 2).tolist()
        pts = approx if len(approx) >= 3 else clean
        return [[int(a), int(b)] for a, b in pts]

    x, y, w, h = int(req.x), int(req.y), int(req.w), int(req.h)
    if w <= 0 or h <= 0:
        raise HTTPException(400, "补框尺寸无效")
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


@app.post("/api/page/addbox")
def add_box(req: AddBoxReq):
    _assert_idle("补框")
    src = Path(req.dir)
    doc = store.load_page(src, req.name)
    if doc is None:
        raise HTTPException(404, "页面未初始化")
    cfg = cfg_mod.load_config()
    rcfg = cfg.get("render", {})
    img = det.load_image(str(src / req.name))
    img_h, img_w = img.shape[:2]
    poly = _resolve_add_polygon(req, img_w, img_h)

    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    bw, bh = max(xs) - min(xs), max(ys) - min(ys)
    if bw < 6 or bh < 6:
        raise HTTPException(400, "补框太小了，请重新描一遍")
    direction = "v" if (rcfg.get("direction") == "v" and bh > bw * 1.2) else "h"
    box = TextBox(
        id=doc.next_id(),
        polygon=poly,
        kind="bubble",
        enabled=True,
        style=Style(
            direction=direction,
            line_spacing=float(rcfg.get("line_spacing", 1.12)),
            inset=float(rcfg.get("inset", 0.10)),
        ),
    )
    try:
        crop = ocr_mod.crop_text_region(img, poly)
        lang = doc.lang or "ja"
        engine = ocr_mod.get_engine(lang)
        if lang == "ja":
            box.src_text = ocr_mod.recognize_block(engine, [crop])[0].strip()
        else:
            box.src_text = engine.recognize(crop).strip()
        if box.src_text:
            box.status = "ocr"
    except Exception:
        box.src_text = ""
    doc.boxes.append(box)
    doc.updated_at = time.time()
    store.save_page(src, doc)
    payload = _doc_payload(src, doc)
    payload["ok"] = True
    payload["box"] = box.to_dict()
    return payload


# ---------------------------------------------------------------- 批量任务

@app.post("/api/run")
def run(req: RunReq):
    with _JOB_LOCK:
        if JOB["running"]:
            raise HTTPException(409, "已有任务在跑")
        _STOP.clear()
        JOB.update(running=True, cancelled=False, stage="准备", done=0, total=0, message="", error="",
                   started_at=time.time(), log=[], warnings=[], failed=0)
    t = threading.Thread(target=_run_job, args=(req,), daemon=True)
    t.start()
    return {"ok": True}


@app.post("/api/job/cancel")
def cancel_job():
    """协作式取消：只置标志位，任务线程在页与页、批与批之间自己收手。

    已处理完的页面照常留在磁盘上，不回滚——回滚反而会丢掉已经花掉的翻译。
    """
    with _JOB_LOCK:
        if not JOB["running"]:
            return {"ok": False, "message": "当前没有任务在跑"}
        _STOP.set()
        JOB.update(stage="取消中", message="正在停止，已完成的页会保留")
    return {"ok": True}


class _Cancelled(RuntimeError):
    """任务线程自己抛，用来在安全的边界（页与页、批与批之间）退出。"""


def _check_stop() -> None:
    if _STOP.is_set():
        raise _Cancelled()


def _run_job(req: RunReq) -> None:
    src = Path(req.dir)
    cfg = cfg_mod.load_config()
    try:
        imgs = store.list_images(src)
        if req.pages:
            want = set(req.pages)
            imgs = [p for p in imgs if p.name in want]
        total = len(imgs)
        if not total:
            raise RuntimeError("目录里没有图片")

        docs: list[PageDoc] = []

        def _load_all() -> list[PageDoc]:
            """逐页读盘，读不动的跳过并记账（SchemaVersionError 也在这里挡）。"""
            out: list[PageDoc] = []
            for p in imgs:
                _check_stop()
                try:
                    d = store.load_page(src, p.name)
                except _Cancelled:
                    raise
                except Exception as e:
                    _fail_page(p.name, "读取页面数据", e)
                    continue
                if d is not None:
                    out.append(d)
            return out

        if req.mode in ("full", "ocr"):
            # 检测是纯 OpenCV 的 CPU 计算（调用期间释放 GIL），OCR 模型不是线程安全的。
            # 使用有界滑动窗口并行检测并按页序立即送去串行 OCR，处理完立刻释放原图，
            # 既保留并行加速又避免整本原图常驻内存。
            workers = _detect_workers(total)

            def _detect_one(p):
                """返回 (页名, doc, img, 错误)。错误按页带回来，并行时才说得清是哪页挂了。"""
                _check_stop()
                try:
                    doc0, img0 = pipeline.detect_only(src, p.name, cfg, force_detect=req.force)
                    return p.name, doc0, img0, None
                except _Cancelled:
                    raise
                except Exception as e:
                    return p.name, None, None, e

            def _ocr_page(i: int, p: Path, doc: PageDoc | None, img: Any) -> None:
                if doc is None:
                    _fail_page(p.name, "识别", RuntimeError("检测结果缺失"))
                    return
                if img is None:
                    if req.mode == "ocr" and doc.boxes:
                        try:
                            img = det.load_image(str(src / p.name))
                        except Exception as e:
                            _fail_page(p.name, "识别", e)
                            return
                    else:
                        docs.append(doc)
                        return
                try:
                    _progress("识别", i, total, f"{p.name} 识别文字中（{i}/{total}）")
                    docs.append(pipeline.ocr_and_save(
                        src, doc, img, cfg,
                        # force=false 的重跑：框沿用盘上已有的（可能含手工补的框）
                        keep_existing_text=req.mode == "ocr" and not req.force))
                except _Cancelled:
                    raise
                except Exception as e:
                    _fail_page(p.name, "识别", e)
                finally:
                    img = None

            if workers > 1:
                from collections import deque
                from concurrent.futures import ThreadPoolExecutor

                window = max(workers * 2, 4)
                with ThreadPoolExecutor(max_workers=workers,
                                        initializer=_limit_cv_threads) as pool:
                    pending: deque[tuple[Path, Any]] = deque()
                    it = iter(imgs)
                    for _ in range(min(window, total)):
                        p0 = next(it, None)
                        if p0 is None:
                            break
                        pending.append((p0, pool.submit(_detect_one, p0)))

                    i = 0
                    try:
                        while pending:
                            _check_stop()
                            p, fut = pending.popleft()
                            i += 1
                            name, doc, img, err = fut.result()
                            nxt = next(it, None)
                            if nxt is not None:
                                pending.append((nxt, pool.submit(_detect_one, nxt)))
                            if err is not None:
                                _fail_page(name, "识别", err)
                                continue
                            _ocr_page(i, p, doc, img)
                    except _Cancelled:
                        for _, f in pending:
                            f.cancel()
                        raise
            else:
                for i, p in enumerate(imgs, 1):
                    _check_stop()
                    _progress("识别", i, total, f"{p.name} 检测+识别中")
                    name, doc, img, err = _detect_one(p)
                    if err is not None:
                        _fail_page(name, "识别", err)
                        continue
                    _ocr_page(i, p, doc, img)

            with _JOB_LOCK:
                done = JOB["failed"]
            _progress("识别", total, total,
                      f"完成 {total - done} 页" + (f"，{done} 页失败" if done else ""))
            _check_stop()

        if req.mode in ("full", "translate"):
            docs = _load_all()
            if not docs:
                raise RuntimeError("没有可翻译的页，请先识别")
            n = sum(len(d.pending()) for d in docs)
            _progress("翻译", 0, n, f"共 {n} 条对白待翻译")
            try:
                _, warns, gl = pipeline.translate_docs(src, docs, cfg, should_stop=_STOP.is_set)
                _progress("翻译", n, n, f"完成，术语 {len(gl)} 条")
                for w in warns:
                    _progress("翻译", n, n, w)
            except Exception as e:
                # 翻译失败不影响已完成的识别，也不挡住后面的嵌字
                with _JOB_LOCK:
                    JOB["warnings"].append(f"翻译失败：{e}")
                _progress("翻译", n, n, f"失败：{e}")
            _check_stop()

        if req.mode in ("full", "render"):
            store.flush_pending_outputs(src)
            if not docs:
                docs = _load_all()
            r_workers = _detect_workers(len(docs)) if len(docs) > 1 else 1
            if r_workers > 1:
                from collections import deque
                from concurrent.futures import ThreadPoolExecutor

                def _render_one(d: PageDoc):
                    _check_stop()
                    try:
                        pipeline.render_doc(src, d, cfg, use_cache=False)
                        return d.page, None
                    except _Cancelled:
                        raise
                    except Exception as e:
                        return d.page, e

                window = max(r_workers * 2, 4)
                with ThreadPoolExecutor(max_workers=r_workers,
                                        initializer=_limit_cv_threads) as pool:
                    pending: deque[tuple[PageDoc, Any]] = deque()
                    it = iter(docs)
                    for _ in range(min(window, len(docs))):
                        d0 = next(it, None)
                        if d0 is None:
                            break
                        pending.append((d0, pool.submit(_render_one, d0)))
                    i = 0
                    try:
                        while pending:
                            _check_stop()
                            _d0, fut = pending.popleft()
                            i += 1
                            page_name, err = fut.result()
                            nxt = next(it, None)
                            if nxt is not None:
                                pending.append((nxt, pool.submit(_render_one, nxt)))
                            if err is not None:
                                _fail_page(page_name, "嵌字", err)
                            else:
                                _progress("嵌字", i, len(docs),
                                          f"{page_name} 完成（{i}/{len(docs)}，{r_workers} 线程并行）")
                    except _Cancelled:
                        for _, f in pending:
                            f.cancel()
                        raise
            else:
                for i, doc in enumerate(docs, 1):
                    _check_stop()
                    has_text = any(b.enabled and (b.tgt_text or "").strip() for b in doc.boxes)
                    _progress("嵌字", i, len(docs),
                              f"{doc.page} " + ("渲染中" if has_text else "无译文，原样输出"))
                    try:
                        pipeline.render_doc(src, doc, cfg, use_cache=False)
                    except _Cancelled:
                        raise
                    except Exception as e:
                        _fail_page(doc.page, "嵌字", e)
                        continue
            # 没有页面数据的图（没检测过）也补一份原图，保证输出目录不缺页
            filled = 0
            for p in imgs:
                _check_stop()
                if not store.output_exists(src, p.name):
                    try:
                        store.copy_original(src, p.name)
                    except Exception as e:
                        _fail_page(p.name, "补入原图", e)
                        continue
                    filled += 1
            msg = "全部完成" + (f"，另补入 {filled} 页原图" if filled else "")
            _progress("嵌字", len(docs), len(docs), msg)

        with _JOB_LOCK:
            failed = JOB["failed"]
            if failed:
                msg = f"完成，但 {failed} 页失败（明细见日志）"
            else:
                msg = "任务完成" if not JOB["warnings"] else "完成，但有问题"
            JOB.update(running=False, stage="完成", message=msg)
    except _Cancelled:
        _progress("取消", 0, 0, "任务已取消，已完成的页保留在输出目录")
        with _JOB_LOCK:
            JOB.update(running=False, cancelled=True, stage="已取消", message="任务已取消")
    except Exception as e:
        traceback.print_exc()
        with _JOB_LOCK:
            JOB.update(running=False, error=str(e), message="任务失败")


@app.get("/api/job")
def job():
    with _JOB_LOCK:
        return dict(JOB)


# ---------------------------------------------------------------- 配置 / 字体 / 图片

@app.get("/api/config")
def get_config():
    cfg = cfg_mod.load_config()
    key = cfg["api"].get("api_key", "")
    cfg["api"]["api_key_masked"] = (key[:4] + "***" + key[-4:]) if len(key) > 8 else ("***" if key else "")
    return cfg


@app.post("/api/config")
def set_config(req: ConfigReq):
    cfg = cfg_mod.save_config(req.config)
    key = cfg["api"].get("api_key", "")
    cfg["api"]["api_key_masked"] = (key[:4] + "***" + key[-4:]) if len(key) > 8 else ("***" if key else "")
    return cfg


@app.get("/api/fonts")
def fonts():
    return {"fonts": cfg_mod.discover_fonts()}


@app.post("/api/flush")
def flush_outputs(req: FlushReq | None = None):
    target = (req.dir if req else "").strip() or None
    return store.flush_pending_outputs(target)


@app.get("/api/img")
def image(dir: str, name: str, kind: str = "orig", v: int = 0):
    src = Path(dir)
    if kind == "out":
        cached = store.get_cached_output(src, name)
        if cached is not None:
            raw, loc, _ver = cached
            if raw is not None:
                return Response(content=raw, media_type=str(loc), headers={"Cache-Control": "no-cache"})
            p = Path(loc)
            if p.is_file():
                return FileResponse(str(p), headers={"Cache-Control": "no-cache"})
        p = store.output_path(src, name)
    else:
        p = src / name
    if not p.is_file():
        raise HTTPException(404, "图片不存在")
    return FileResponse(str(p), headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    cfg = cfg_mod.load_config()
    return {
        "version": APP_VERSION,
        "ocr": ocr_mod.engine_status(),
        "fonts": len(cfg_mod.discover_fonts()),
        "api_configured": bool(cfg["api"].get("api_key")),
        "model": cfg["api"].get("model"),
        "base_url": cfg["api"].get("base_url"),
        "pending_flush": store.pending_output_count(),
    }


@app.get("/")
def index():
    # 版本号只留 manga_trans.__version__ 一份真值：HTML 里写 {{VERSION}}，
    # 这里替换掉。以前 index.html 里手写 v1.5.1，首屏会闪一下三个版本前的号。
    html = (STATIC / "index.html").read_text(encoding="utf-8").replace("{{VERSION}}", APP_VERSION)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
