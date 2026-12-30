# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""OCR：日文走 manga-ocr，英文走 RapidOCR，全部本地推理。

manga-ocr 的两个坑，这里都做了兜底：
1. transformers>=5 把 ViT 的参数名从 `encoder.encoder.layer.N.*` 改成了
   `encoder.layers.N.*`，直接 from_pretrained 会有 192 个编码器权重静默丢失
   （随机初始化 → 输出一串乱码汉字）。这里在加载后手工重映射键名并校验。
2. 官方 MangaOcr 构造时会额外跑一次示例图，浪费几秒；这里自己去掉了。
"""
from __future__ import annotations

import re
import os
import threading
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

_JP_REPO = "kha-white/manga-ocr-base"

# ViT 旧键名 -> transformers>=5 新键名（仅在模型确实用新命名时才套用，见 _wants_split_encoder）
_ENCODER_REMAP: list[tuple[str, str]] = [
    (r"encoder\.encoder\.layer\.(\d+)\.attention\.attention\.query\.", r"encoder.layers.\1.attention.q_proj."),
    (r"encoder\.encoder\.layer\.(\d+)\.attention\.attention\.key\.", r"encoder.layers.\1.attention.k_proj."),
    (r"encoder\.encoder\.layer\.(\d+)\.attention\.attention\.value\.", r"encoder.layers.\1.attention.v_proj."),
    (r"encoder\.encoder\.layer\.(\d+)\.attention\.output\.dense\.", r"encoder.layers.\1.attention.o_proj."),
    (r"encoder\.encoder\.layer\.(\d+)\.intermediate\.dense\.", r"encoder.layers.\1.mlp.fc1."),
    (r"encoder\.encoder\.layer\.(\d+)\.output\.dense\.", r"encoder.layers.\1.mlp.fc2."),
    (r"encoder\.encoder\.layer\.(\d+)\.", r"encoder.layers.\1."),
]

_KANA = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_ASCII_ALPHA = re.compile(r"[A-Za-z]")


class OcrError(RuntimeError):
    pass


# ---------------------------------------------------------------- 文本归一化

def post_process_ja(text: str) -> str:
    text = "".join(text.split())
    text = text.replace("…", "...")
    text = re.sub(r"[・.]{2,}", lambda m: "." * (m.end() - m.start()), text)
    return text


def guess_lang(text: str) -> str:
    """从识别结果判断源语言。"""
    if not text:
        return ""
    kana = len(_KANA.findall(text))
    cjk = len(_CJK.findall(text))
    alpha = len(_ASCII_ALPHA.findall(text))
    if kana >= 1:
        return "ja"
    if alpha >= 4 and alpha > cjk:
        return "en"
    if cjk >= 2:
        return "ja"
    return ""


# ---------------------------------------------------------------- 日文

def _wants_split_encoder(model: Any) -> bool:
    """模型期望的 ViT 键名是不是 transformers>=5 的 `encoder.layers.N.*`。

    4.x 用 `encoder.encoder.layer.N.*`。两边布局不同，重映射只能单向做一次。
    """
    try:
        for k in model.state_dict().keys():
            if k.startswith("encoder.layers."):
                return True
            if k.startswith("encoder.encoder.layer."):
                return False
    except Exception:
        pass
    return True   # 取不到结构时按新命名处理，与历史行为一致


def _uses_legacy_encoder_keys(sd: dict[str, Any]) -> bool:
    return any(k.startswith("encoder.encoder.layer.") for k in sd)


def _remap_state_dict(sd: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in sd.items():
        if k.endswith("position_ids"):
            continue  # 缓冲区，跟权重无关
        nk = k
        for pattern, repl in _ENCODER_REMAP:
            if re.match(pattern, nk):
                nk = re.sub(pattern, repl, nk)
                break
        out[nk] = v
    return out


class MangaOcrEngine:
    """日文 OCR（manga-ocr-base）。"""

    name = "manga-ocr"

    def __init__(self, repo: str = _JP_REPO, device: str | None = None):
        import torch
        from transformers import (
            AutoTokenizer,
            GenerationMixin,
            VisionEncoderDecoderModel,
        )

        self._torch = torch
        local = _ensure_snapshot(repo)
        # 没装 torchvision 时 ViTImageProcessor 会退回 PIL 实现并刷一条警告；
        # 直接优先用 PIL 版，输出干净，行为等价。
        try:
            from transformers import ViTImageProcessorPil as _ImgProc
        except Exception:
            from transformers import ViTImageProcessor as _ImgProc
        self.processor = _ImgProc.from_pretrained(str(local))
        self.tokenizer = AutoTokenizer.from_pretrained(str(local), tokenizer_type="bert-japanese")

        class _Model(VisionEncoderDecoderModel, GenerationMixin):
            pass

        model = _Model.from_pretrained(str(local))
        # 只在「模型要新键名」时读取并重映射权重；4.x 布局直接由 from_pretrained 完整加载，
        # 避免重复从磁盘读一遍 400MB+ 权重文件。
        if _wants_split_encoder(model):
            sd = _read_weights(local)
            if _uses_legacy_encoder_keys(sd):
                sd = _remap_state_dict(sd)
            missing, _unexpected = model.load_state_dict(sd, strict=False)
            still_missing = [k for k in missing if "encoder.layers" in k or "encoder.embeddings" in k]
            if still_missing:
                raise OcrError(f"manga-ocr 权重未完整加载：{still_missing[:3]}")

        if device is None:
            device = "cuda" if torch.cuda.is_available() else "cpu"
        self.device = device
        self.model = model.to(device).eval()

    def recognize_batch(self, imgs: list[Image.Image]) -> list[str]:
        """一次前向识别多张裁剪图。

        自回归解码在 batch 维上是并行的：单框 0.10~0.5 s，8 张一起送进去只要 0.4 s
        （RTX 3070 实测 4~6 倍）。输出与逐张识别逐字相同。
        """
        if not imgs:
            return []
        px = self.processor([i.convert("L").convert("RGB") for i in imgs],
                            return_tensors="pt").pixel_values
        with self._torch.inference_mode():
            ids = self.model.generate(px.to(self.device), max_length=300)
        return [post_process_ja(self.tokenizer.decode(x, skip_special_tokens=True))
                for x in ids.cpu()]

    def recognize(self, img: Image.Image) -> str:
        return self.recognize_batch([img])[0]


# 随包模型目录：把模型放这里，换台电脑就不需要联网下载。
# 用 tools/export_models.py 从本机缓存导出，或者手动把快照目录里的文件拷进来。
VENDOR_MODEL_DIR = Path(__file__).resolve().parent.parent / "data" / "models" / "manga-ocr-base"

_MODEL_FILES = ["config.json", "preprocessor_config.json", "special_tokens_map.json",
                "tokenizer_config.json", "vocab.txt", "pytorch_model.bin", "model.safetensors"]


def vendor_model_dir() -> Path:
    """当前生效的随包模型目录（可用环境变量 MANGA_TRANS_MODEL_DIR 覆盖）。"""
    d = os.environ.get("MANGA_TRANS_MODEL_DIR") or VENDOR_MODEL_DIR
    return Path(d)


def _has_model(d: Path) -> bool:
    if not (d / "config.json").is_file():
        return False
    return (d / "model.safetensors").is_file() or (d / "pytorch_model.bin").is_file()


def copy_model_files(src: Path, dst: Path) -> tuple[list[str], int]:
    """把快照目录里的配置 + 一份权重复制到 dst。

    HF 缓存里是符号链接，shutil.copy2 默认跟随链接，拷出来是实体文件。
    只带一份权重（优先 safetensors），避免目录里多躺一份 400MB+ 的等价数据。
    """
    import shutil

    weight = next((w for w in ("model.safetensors", "pytorch_model.bin") if (src / w).is_file()), None)
    if weight is None:
        raise OcrError(f"{src} 下找不到模型权重（model.safetensors / pytorch_model.bin）")

    names = [f for f in _MODEL_FILES if f != weight] + [weight]
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    total = 0
    for name in names:
        s_file = src / name
        if not s_file.is_file():
            continue
        target = dst / name
        shutil.copy2(s_file, target)
        total += target.stat().st_size
        copied.append(name)

    # 另一种格式的旧权重清理掉，别留下没用的几百 MB
    for name in ("model.safetensors", "pytorch_model.bin"):
        stale = dst / name
        if name != weight and stale.is_file():
            stale.unlink()
    return copied, total


def _ensure_snapshot(repo: str) -> Path:
    """模型一律落在应用目录，C 盘用户缓存只作为迁移来源，不作为长期依赖。"""
    vendored = vendor_model_dir()
    if _has_model(vendored):
        return vendored

    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    offline = bool(os.environ.get("MANGA_TRANS_OFFLINE"))

    # 1) 本机 HF 缓存里已有：复制到应用目录，之后与 C 盘无关
    if not offline:
        try:
            cached = Path(snapshot_download(repo, allow_patterns=_MODEL_FILES, local_files_only=True))
        except LocalEntryNotFoundError:
            cached = None
        except Exception:
            cached = None
        if cached is not None:
            try:
                copy_model_files(cached, vendored)
                return vendored
            except Exception:
                pass  # 复制失败（权限/空间）就退回下面的下载路径

    # 2) 没有缓存：直接下到应用目录，别在 C 盘再堆一份
    try:
        return Path(
            snapshot_download(
                repo,
                allow_patterns=_MODEL_FILES,
                local_files_only=offline,
                local_dir=str(vendored),
            )
        )
    except Exception as e:
        raise OcrError(
            f"找不到日文 OCR 模型，联网下载也失败了（{e}）。\n"
            f"离线部署：先在有网且已跑过的机器上执行 `python tools/export_models.py`，"
            f"把生成的 data/models 一起拷过来；或手动把模型文件放进 {vendored}。"
        ) from e


def _read_weights(local: Path) -> dict[str, Any]:
    import torch

    st = local / "model.safetensors"
    if st.is_file():
        from safetensors.torch import load_file

        try:
            return load_file(str(st))
        except Exception:
            pass
    for name in ("pytorch_model.bin", "model.bin"):
        p = local / name
        if p.is_file():
            return torch.load(str(p), map_location="cpu", weights_only=True)
    raise OcrError(f"{local} 下找不到模型权重")


# ---------------------------------------------------------------- 英文

class RapidOcrEngine:
    """通用 OCR（中英混排），用于英文页。"""

    name = "rapidocr"

    def __init__(self):
        from rapidocr_onnxruntime import RapidOCR

        self._engine = RapidOCR()

    def recognize(self, img: Image.Image) -> str:
        arr = np.array(img.convert("RGB"))
        try:
            res, _ = self._engine(arr)
        except Exception:
            return ""
        if not res:
            return ""
        # 按阅读顺序（上→下，左→右）拼接
        items = []
        for box, text, score in res:
            ys = [p[1] for p in box]
            xs = [p[0] for p in box]
            items.append((min(ys), min(xs), text, float(score)))
        items.sort(key=lambda t: (round(t[0] / 12), t[1]))
        return " ".join(t[2] for t in items if t[2]).strip()

    def recognize_batch(self, imgs: list[Image.Image]) -> list[str]:
        """RapidOCR 内部本来就是一次性处理整张图，逐张循环即可。"""
        return [self.recognize(i) for i in imgs]


def recognize_many(engine, crops: list, batch: int = 8) -> list[str]:
    """批量识别一组裁剪图，返回与输入等长的文本列表。

    - `crops` 里的 None 表示这张裁剪失败，对应结果为空串；
    - 整批抛异常时退回逐张识别——一个坏裁剪不该毁掉整页；
    - 引擎没有 recognize_batch 时自动退化（AttributeError 被下面接住）。
    """
    out = [""] * len(crops)
    todo = [i for i, c in enumerate(crops) if c is not None]
    for start in range(0, len(todo), batch):
        chunk = todo[start:start + batch]
        imgs = [crops[i] for i in chunk]
        try:
            texts = engine.recognize_batch(imgs)
        except Exception:
            texts = []
            for im in imgs:
                try:
                    texts.append(engine.recognize(im))
                except Exception:
                    texts.append("")
        for i, t in zip(chunk, texts):
            out[i] = (t or "").strip()
    return out


# ---------------------------------------------------------------- 调度

_ENGINES: dict[str, Any] = {}
_LOCK = threading.Lock()
_ENGINE_ERRORS: dict[str, str] = {}


def get_engine(lang: str):
    lang = "ja" if lang not in ("ja", "en") else lang
    with _LOCK:
        if lang in _ENGINES:
            return _ENGINES[lang]
        try:
            eng = MangaOcrEngine() if lang == "ja" else RapidOcrEngine()
        except Exception as e:  # 模型下载失败等：记入状态但允许后续重试（例如配好网络后）
            _ENGINE_ERRORS[lang] = f"{lang} OCR 引擎初始化失败：{e}"
            raise OcrError(_ENGINE_ERRORS[lang]) from e
        _ENGINE_ERRORS.pop(lang, None)
        _ENGINES[lang] = eng
        return eng


def engine_status() -> dict[str, str]:
    out = {k: "ready" for k in _ENGINES}
    out.update({k: f"error: {v}" for k, v in _ENGINE_ERRORS.items()})
    return out


# ---------------------------------------------------------------- 裁剪

def crop_text_region(img_rgb: np.ndarray, polygon: list[list[int]], pad: int = 6) -> Image.Image:
    """从页面里裁出真正含文字的那一块（收紧到暗像素外接框）。

    只在框自己的外接矩形里建掩码。以前每个框都要造一张**全页**掩码
    （4441×6213 时是 27 MB 的 PIL 图 + 同尺寸 numpy 数组），16 个框光这一步就要
    5 秒，比 OCR 本身还贵；裁剪是等价的（只是换了原点）。
    """
    from PIL import ImageDraw

    h, w = img_rgb.shape[:2]
    xs = [int(p[0]) for p in polygon]
    ys = [int(p[1]) for p in polygon]
    bx0, by0 = max(0, min(xs)), max(0, min(ys))
    bx1, by1 = min(w, max(xs) + 1), min(h, max(ys) + 1)
    if bx1 - bx0 < 2 or by1 - by0 < 2:
        return Image.fromarray(img_rgb[0:min(h, 4), 0:min(w, 4)])

    sub = img_rgb[by0:by1, bx0:bx1]
    sh, sw = sub.shape[:2]
    mask = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(mask).polygon([(px - bx0, py - by0) for px, py in polygon], fill=255)
    m = np.array(mask) > 0

    gray = (sub @ np.array([0.299, 0.587, 0.114])).astype(np.uint8)
    dark = (gray < 128) & m
    if dark.sum() < 8:
        yy, xx = np.where(m)
        box = (xx.min(), yy.min(), xx.max() + 1, yy.max() + 1)
    else:
        yy, xx = np.where(dark)
        box = (xx.min(), yy.min(), xx.max() + 1, yy.max() + 1)

    x0, y0, x1, y1 = box
    x0 = max(0, int(x0) + bx0 - pad)
    y0 = max(0, int(y0) + by0 - pad)
    x1 = min(w, int(x1) + bx0 + pad)
    y1 = min(h, int(y1) + by0 + pad)
    if x1 - x0 < 4 or y1 - y0 < 4:
        x0, y0, x1, y1 = 0, 0, w, h
    return Image.fromarray(img_rgb[y0:y1, x0:x1])


# ---------------------------------------------------------------- 切行 / 切块
#
# manga-ocr 的预处理把任何输入压成 224×224（见 preprocessor_config 的 size: 224）。
# 所以一块「3607×757 的整段 11 行文字」送进去，横向压 16 倍，每个字只剩 1~2 像素，
# 模型只能凭空编（实测输出「青春町田2012年12月の大阪駅編訳…」这种与原文无关的句子）。
#
# 训练数据（manga109）都是**紧贴文字的短文本框**，长宽比 1:1 ~ 1:8。所以正确做法是
# 先把一块文字按书写方向切成行，长的行再切成「宽高比不超过 CHUNK_MAX_RATIO 的小块」，
# 这样每次送进模型的都是一小段文字，压扁比例可接受。

CHUNK_MAX_RATIO = 10.0     # 单块 长边/短边 上限（约 10 个字）
INK_THRESHOLD = 160        # 判定「有墨」的灰度阈值


def _ink_mask(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L")) < INK_THRESHOLD


def _bands(mask: np.ndarray, along: int, gate: float = 0.005, min_size: int = 6) -> list[tuple[int, int]]:
    """沿 `along` 方向切出墨迹带。

    along=0 按 y 切（返回行区间，用于横排文字）；
    along=1 按 x 切（返回列区间，用于竖排文字）。
    只沿书写方向切，所以跨字符的窄缝不会误切。
    """
    prof = mask.sum(axis=1 - along) / max(1, mask.shape[1 - along])
    out: list[tuple[int, int]] = []
    start = None
    for i in range(len(prof)):
        if prof[i] > gate:
            if start is None:
                start = i
        elif start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(prof)))

    merged: list[tuple[int, int]] = []
    for a, b in out:
        if merged and a - merged[-1][1] < 3:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [s for s in merged if s[1] - s[0] >= min_size]


def _gaps(prof: np.ndarray, gate: float) -> list[tuple[int, int]]:
    """一维投影里所有「空」区间。"""
    out, start = [], None
    for i, v in enumerate(prof <= gate):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(prof)))
    return out


def _text_axis(mask: np.ndarray, w: int, h: int) -> int:
    """判断书写方向：1 = 横排（按行切），0 = 竖排（按列切）。

    书写方向上「带」的条数是行数/列数，另一个方向上则是字数，所以取更少的那个。
    单行/单列时两者可能相等，用长宽比兜底。
    """
    rows = len(_bands(mask, 0))
    cols = len(_bands(mask, 1))
    if rows == cols:
        return 1 if w >= h else 0
    return 1 if rows < cols else 0


def _tight(img: Image.Image, pad: int = 2) -> Image.Image:
    """把图收紧到墨迹外接框。

    一行文字裁下来的带是「整块宽度」，短行的尾巴是一大片空白；空白块送进模型
    会被编成「そういえば、」这类与原文无关的填充句（实测短行末尾连出 4 块空白，
    每块都复读一句）。所以每行都要各自收紧。
    """
    m = _ink_mask(img)
    ys, xs = np.where(m)
    if len(xs) == 0:
        return img
    x0, x1 = max(0, int(xs.min()) - pad), min(img.width, int(xs.max()) + 1 + pad)
    y0, y1 = max(0, int(ys.min()) - pad), min(img.height, int(ys.max()) + 1 + pad)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return img
    return img.crop((x0, y0, x1, y1))


def _split_long(img: Image.Image, horizontal: bool,
                max_ratio: float = CHUNK_MAX_RATIO) -> list[Image.Image]:
    """把一行沿阅读方向切成若干块，切点尽量落在字与字的缝隙里。

    10 是实测出来的：把同一批整段文字按 6 / 8 / 10 / 12 / 14 倍切块，10 倍的总
    字符错误率最低（16% vs 6 倍的 30%）；再大就抖得厉害（12 倍时某个切点正好
    切穿关键词，单页错到 54%）。大约 10 个字一块，正好是模型训练时见过的长度。
    """
    img = _tight(img)
    m = _ink_mask(img)
    if horizontal:
        prof, short = m.sum(axis=0), img.height
    else:
        prof, short = m.sum(axis=1), img.width
    long_side = len(prof)
    limit = max(int(short * max_ratio), 16)
    if long_side <= limit:
        return [img]

    gaps = _gaps(prof, 0)
    cuts = [0]
    lo = max(1, int(short * 0.55))
    while long_side - cuts[-1] > limit:
        start = cuts[-1]
        target = start + limit
        # 优先切在空白缝隙里；没有缝隙就在窗口内挑「墨最少」的那一列。
        # 直接按 limit 硬切会切穿半个字（实测「再録版」被切成「再金永片反」）。
        cand = [g[1] for g in gaps if start + lo < g[1] <= target]
        if cand:
            cuts.append(cand[-1])
        else:
            win = prof[start + lo:target]
            if len(win):
                cuts.append(start + lo + int(np.argmin(win)))
            else:
                cuts.append(target)
    cuts.append(long_side)
    out = []
    for i in range(len(cuts) - 1):
        a, b = cuts[i], cuts[i + 1]
        if b - a < 8:
            continue
        out.append(img.crop((a, 0, b, img.height)) if horizontal else img.crop((0, a, img.width, b)))
    return out or [img]


def _drop_slivers(bands: list[tuple[int, int]], ratio: float = 0.35) -> list[tuple[int, int]]:
    """丢掉明显比别的带窄很多的带——多半是气泡边框、相邻图文的一小截。

    不丢的话，一条 11px 宽的边框条会被当成一「列」再切成十几块。
    """
    if len(bands) < 2:
        return bands
    thick = sorted(b - a for a, b in bands)
    med = thick[len(thick) // 2]
    keep = [x for x in bands if (x[1] - x[0]) >= med * ratio]
    return keep or bands


def split_text_block(crop: Image.Image) -> list[list[Image.Image]]:
    """把一块文字裁图拆成「一次前向能看清」的最小单位（按阅读顺序分行返回）。

    返回 [[行1的第1块, 行1的第2块...], [行2...]]：外层按行分组，
    这样调用方可以整行拼接后再截复读尾巴（复读往往横跨好几个块）。
    """
    w, h = crop.size
    if w < 8 or h < 8:
        return [[crop]]
    m = _ink_mask(crop)
    if not m.any():
        return [[crop]]

    horizontal = _text_axis(m, w, h) == 1
    if not horizontal:
        # 竖排（漫画气泡的常态）不切：模型就是按「一列/几列竖排气泡」训练的，
        # 整块压成 224 也认得出；反倒在列边界上切会切掉半截字，实测更差。
        return [[_tight(crop)]]

    bands = _drop_slivers(_bands(m, 0))
    if len(bands) < 2:
        return [_split_long(crop, True)]

    # 行高要均匀才算切对了。行距近的手写体常把两行黏成一条（实测出现过
    # 71 / 68 / 247 三条），按它切会把一行劈成两半、再拼回乱码——宁可不切。
    thick = [b - a for a, b in bands]
    if max(thick) > min(thick) * 1.6:
        return [[_tight(crop)]]

    lines = [crop.crop((0, a, w, b)) for a, b in bands]
    out: list[list[Image.Image]] = []
    for line in lines:
        chunks = _split_long(line, True)
        if chunks:
            out.append(chunks)
    return out or [[crop]]


def _cut_degeneration(text: str) -> str:
    """截掉模型退化的复读尾巴。

    窄块属于训练分布之外，模型常常不肯输出 EOS，于是一路复读到 max_length，
    例如「…となります。そういえば、そういえば、そういえば、…」。
    这里找最早出现的「同一段 >=3 字连续重复 3 次」并从此截断。
    """
    n = len(text)
    for unit in range(3, 13):
        for i in range(0, max(0, n - unit * 3 + 1)):
            seg = text[i:i + unit]
            if text[i + unit:i + 2 * unit] == seg and text[i + 2 * unit:i + 3 * unit] == seg:
                return text[:i]
    return text


def _has_text_ink(img: Image.Image, min_ratio: float = 0.008, min_px: int = 40) -> bool:
    """这块里到底有没有「够多的墨」。

    气泡内部的空白、气泡边框的一小截，送进模型它不会返回空串，而是编一句
    通用台词（实测「そういうことで、」「そういえば、」「そして、」）。所以空白块
    必须在识别前就丢掉，不能指望模型自己说「看不见字」。
    """
    m = _ink_mask(img)
    n = int(m.sum())
    return n >= min_px and n >= m.size * min_ratio


def recognize_block(engine: Any, crops: list[Image.Image], batch: int = 8) -> list[str]:
    """识别一组「整块文字」裁图（内部先切行/切块，再批量前向）。

    `crops` 里的 None 表示这张裁剪失败，对应结果为空串。
    """
    units: list[Image.Image] = []
    owner: list[tuple[int, int]] = []      # (框下标, 行号)
    for i, c in enumerate(crops):
        if c is None:
            continue
        for li, line in enumerate(split_text_block(c)):
            for u in line:
                if not _has_text_ink(u):
                    continue
                units.append(u)
                owner.append((i, li))

    texts = recognize_many(engine, units, batch=batch)
    lines: dict[int, dict[int, str]] = {i: {} for i in range(len(crops))}
    for (box_i, li), t in zip(owner, texts):
        if t:
            lines[box_i][li] = lines[box_i].get(li, "") + t

    out: list[str] = []
    for i in range(len(crops)):
        # 逐行截复读尾巴，再拼行——整块拼完再截会把后半段正文一起删掉
        joined = "".join(_cut_degeneration(lines[i].get(k, "")) for k in sorted(lines[i]))
        out.append(_cut_degeneration(joined))
    return out
