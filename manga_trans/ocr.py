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
        sd = _read_weights(local)
        # 只在「模型要新键名、权重文件还是旧键名」时重映射。
        # 反过来（transformers 4.x）强行重映射会把整批编码器权重变成 unexpected，
        # 一加载就报"权重未完整加载"——依赖写 >=4.40 却装到 4.x 时会踩这条。
        if _wants_split_encoder(model) and _uses_legacy_encoder_keys(sd):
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
        if lang in _ENGINE_ERRORS:
            raise OcrError(_ENGINE_ERRORS[lang])
        try:
            eng = MangaOcrEngine() if lang == "ja" else RapidOcrEngine()
        except Exception as e:  # 模型下载失败等
            _ENGINE_ERRORS[lang] = f"{lang} OCR 引擎初始化失败：{e}"
            raise OcrError(_ENGINE_ERRORS[lang]) from e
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
