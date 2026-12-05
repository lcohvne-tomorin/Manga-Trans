"""项目存储：页面 JSON 读写、拟声词黑名单、目录扫描。

输出目录约定：[中国翻译]<源目录名>/
  ├─ p001.jpg           渲染结果
  └─ .mangatrans/
       ├─ project.json
       └─ pages/p001.json   ← 中间产物，可手改、可重跑
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import yaml

from .config import BLACKLIST_PATH, DATA_DIR, atomic_write_text, path_lock, read_text_safe
from .models import PageDoc, SchemaVersionError

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}

DEFAULT_BLACKLIST = {
    "exact": [
        "ドキドキ", "ドキッ", "ドドド", "ドドドド", "ゴゴゴ", "ゴゴゴゴ", "ズズズ", "ザワザワ",
        "バキッ", "バキバキ", "ガキッ", "グキッ", "ゴキッ", "バン", "バンッ", "ドン", "ドンッ",
        "ガシャン", "ガシャーン", "ガラガラ", "ガチャ", "ピシャッ", "バシャッ", "ザーッ",
        "シュッ", "シュン", "ヒュン", "ビュン", "ビシッ", "ピシッ", "パキッ", "メキッ",
        "ズバッ", "ズバズバ", "スパッ", "ギャー", "うわあ", "あああ", "はぁ", "はあ",
        "ふぅ", "ふう", "ちっ", "チッ", "ふん", "フン", "ん？", "え？",
        "BOOM", "BANG", "BAM", "THUD", "CRASH", "SLAM", "WHAM", "KRAK", "SNAP", "RUMBLE",
        "GASP", "SIGH", "HUH", "EH", "?!", "!?", "...",
    ],
    "pattern": [
        r"^[・…‥\-―ー~〜]{2,}$",
        r"^(.)\1{2,}$",
        # 片假名两字叠用：ドキドキ / ゴゴゴゴ / バキバキ。叠字几乎不可能是对白，
        # 比「全片假名且 2~4 字」安全得多——后者会把 ダメ / バカ / ウソ 这类喊话吞掉。
        r"^([ァ-ヴー]{2})\1+$",
        r"^[!?！？。、…]{1,6}$",
    ],
}

_BL_CACHE: dict[str, Any] | None = None
_BL_STAMP: tuple[Path, bool, int] | None = None


def _norm(text: str) -> str:
    return re.sub(r"[\s\u3000]+", "", text or "")


def load_blacklist() -> dict[str, Any]:
    global _BL_CACHE, _BL_STAMP
    try:
        st = BLACKLIST_PATH.stat()
        stamp = (BLACKLIST_PATH, True, st.st_mtime_ns)
    except OSError:
        stamp = (BLACKLIST_PATH, False, 0)
    if _BL_CACHE is not None and _BL_STAMP == stamp:
        return _BL_CACHE
    data = DEFAULT_BLACKLIST
    if stamp[1]:
        try:
            loaded = yaml.safe_load(BLACKLIST_PATH.read_text("utf-8")) or {}
            if isinstance(loaded, dict):
                data = {
                    "exact": list(loaded.get("exact") or []) + DEFAULT_BLACKLIST["exact"],
                    "pattern": list(loaded.get("pattern") or []) + DEFAULT_BLACKLIST["pattern"],
                }
        except Exception:
            pass
    _BL_CACHE = {
        "exact": {_norm(t) for t in data["exact"]},
        "pattern": [re.compile(p) for p in data["pattern"]],
    }
    _BL_STAMP = stamp
    return _BL_CACHE


def is_sfx(text: str) -> bool:
    """判断这段文字是不是拟声词（命中即不翻译、保留原图）。

    只认「黑名单完全命中」和「形状像音效的正则」（叠字、长破折号、纯标点）。
    以前还有一条「全片假名且 2~4 字」的兜底，被删掉了：ダメ / バカ / ウソ / ハイ /
    ヤダ 这些漫画里出现频率最高的喊话全在里面，一命中就把气泡标成 sfx 不翻，
    而且同样的话写成平假名（だめ / うそ）反而不跳——行为取决于字形而不是语义。
    """
    t = _norm(text)
    if not t:
        return False
    bl = load_blacklist()
    if t in bl["exact"]:
        return True
    for p in bl["pattern"]:
        if p.match(t):
            return True
    return False


# ---------------------------------------------------------------- 目录

def list_images(src_dir: str | Path) -> list[Path]:
    d = Path(src_dir)
    if not d.is_dir():
        return []
    files = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    files.sort(key=lambda p: _natural_key(p.name))
    return files


def _natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


OUTPUT_DIR_PREFIX = "[中国翻译]"


def project_dir(src_dir: str | Path) -> Path:
    """源目录对应的输出目录：`[中国翻译]<源目录名>`，放在同级。

    前缀而不是后缀，是为了在资源管理器里一眼认出来，而且 `[` 开头会排到
    字母/数字前面，一屏里所有译文目录自然聚在一起。

    注意这个前缀只用**半角**方括号：全角【】在部分终端和脚本里宽度对不齐。
    也别随手改成以点开头（比如 `.{name}`）—— SMB 盘会把 `._*` 当 AppleDouble
    拒收，参见 config.atomic_write_text。
    """
    src = Path(src_dir)
    return src.parent / f"{OUTPUT_DIR_PREFIX}{src.name}"


def meta_dir(src_dir: str | Path) -> Path:
    return project_dir(src_dir) / ".mangatrans"


def page_json(src_dir: str | Path, page_name: str) -> Path:
    return meta_dir(src_dir) / "pages" / f"{Path(page_name).stem}.json"


def _quarantine(path: Path, err: Exception) -> None:
    """把读不动的页面 JSON 改名留档，而不是默默当成「没做过」。

    以前 load_page 吞掉异常返回 None，上层就会把这一页重新检测+识别，
    原来翻好的译文无声无息地没了，磁盘上还看不出发生过什么。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.bad-{stamp}")
    n = 1
    while target.exists():
        n += 1
        target = path.with_name(f"{path.name}.bad-{stamp}-{n}")
    try:
        path.replace(target)
        line = (f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 页面数据损坏，已隔离："
                f"{path.name} -> {target.name}（{type(err).__name__}: {err}）\n")
        log = DATA_DIR / "store.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def load_page(src_dir: str | Path, page_name: str) -> PageDoc | None:
    p = page_json(src_dir, page_name)
    if not p.is_file():
        return None
    try:
        raw = read_text_safe(p)
        return PageDoc.from_dict(json.loads(raw))
    except SchemaVersionError:
        # 数据本身没坏，只是比程序新——绝不能当坏文件隔离，更不能被旧版覆盖
        raise
    except OSError:
        # 网络盘偶发锁定（PermissionError / WinError 5/32）绝不能当坏文件隔离
        raise
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError, KeyError) as e:
        _quarantine(p, e)
        return None


def save_page(src_dir: str | Path, doc: PageDoc) -> None:
    p = page_json(src_dir, doc.page)
    atomic_write_text(p, json.dumps(doc.to_dict(), ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- 术语表

GLOSSARY_FILE = "glossary.json"


def glossary_path(src_dir: str | Path) -> Path:
    return meta_dir(src_dir) / GLOSSARY_FILE


def empty_glossary() -> dict[str, Any]:
    return {"terms": [], "based_on": {"count": 0, "pages": 0}, "extracted_at": 0.0, "model": ""}


def load_glossary(src_dir: str | Path) -> dict[str, Any]:
    """读整书术语表。读不动就当没有，不隔离也不抛。

    这一点和页面 JSON 刻意不同：页面里有译文，丢了不可重建，所以坏文件要留档；
    术语表随时能重提一份，为它抛异常挡住翻译反而因小失大。
    """
    p = glossary_path(src_dir)
    if not p.is_file():
        return empty_glossary()
    try:
        data = json.loads(read_text_safe(p))
    except Exception:
        return empty_glossary()
    if not isinstance(data, dict):
        return empty_glossary()

    out = empty_glossary()
    for t in data.get("terms") or []:
        if not isinstance(t, dict):
            continue
        src = str(t.get("src") or "").strip()
        zh = str(t.get("zh") or "").strip()
        if src and zh:
            out["terms"].append({"src": src, "zh": zh, "manual": bool(t.get("manual"))})
    based = data.get("based_on")
    if isinstance(based, dict):
        out["based_on"] = {"count": int(based.get("count") or 0), "pages": int(based.get("pages") or 0)}
    out["extracted_at"] = float(data.get("extracted_at") or 0)
    out["model"] = str(data.get("model") or "")
    return out


def save_glossary(src_dir: str | Path, data: dict[str, Any]) -> Path:
    p = glossary_path(src_dir)
    atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))
    return p


def output_path(src_dir: str | Path, page_name: str) -> Path:
    return project_dir(src_dir) / page_name



_IMG_RETRY_DELAYS = (0.03, 0.08, 0.16, 0.30)


def _write_out_with_retry(out: Path, writer) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with path_lock(out):
        for delay in _IMG_RETRY_DELAYS:
            try:
                writer()
                return out
            except OSError as e:
                if not (isinstance(e, PermissionError) or getattr(e, "winerror", None) in (5, 32, 33)):
                    raise
                if out.exists():
                    try:
                        os.chmod(out, 0o666)
                    except OSError:
                        pass
                time.sleep(delay)
        writer()
    return out


def copy_original(src_dir: str | Path, page_name: str) -> Path:
    """把原图原样复制到输出目录。

    这一页不需要重绘（没译文 / 全被排除）时用它——逐字节复制，不重新编码，
    画质零损失，也保证输出目录始终是完整的一整套图。
    """
    src = Path(src_dir) / page_name
    out = output_path(src_dir, page_name)

    def _do() -> None:
        shutil.copy2(src, out)
        # copy2 会把源文件的旧 mtime 一起带过来。前端拿 mtime 当图片版本号做缓存失效，
        # 时间戳倒退可能让它继续用缓存里的旧图——这里统一改成"现在"。
        os.utime(out, None)

    return _write_out_with_retry(out, _do)


def save_image(img_rgb, src_dir: str | Path, page_name: str) -> Path:
    import io
    from PIL import Image

    out = output_path(src_dir, page_name)
    im = img_rgb if isinstance(img_rgb, Image.Image) else Image.fromarray(img_rgb)
    ext = out.suffix.lower()
    buf = io.BytesIO()
    if ext in (".jpg", ".jpeg"):
        im.save(buf, format="JPEG", quality=95, subsampling=0)
    elif ext == ".webp":
        im.save(buf, format="WEBP", quality=95)
    else:
        fmt = Image.registered_extensions().get(ext) or "PNG"
        im.save(buf, format=fmt)
    raw = buf.getvalue()

    def _do() -> None:
        out.write_bytes(raw)

    return _write_out_with_retry(out, _do)
