# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""全局配置：默认值、持久化、字体发现。

配置优先级：data/config.json > 环境变量 > 内置默认值。
"""
from __future__ import annotations

import base64
import copy
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CONFIG_PATH = DATA_DIR / "config.json"
BLACKLIST_PATH = DATA_DIR / "sfx_blacklist.yaml"
FONT_DIR = DATA_DIR / "fonts"

DEFAULTS: dict[str, Any] = {
    # auto / ja / en —— auto 时由 OCR 结果自动判定
    "source_lang": "auto",
    "api": {
        # OpenAI 兼容接口，任何兼容服务改 base_url 即可
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "temperature": 0.35,
        "timeout": 120,
        "chunk_size": 30,
        "use_glossary": True,
    },
    "detect": {
        # 白色区域面积占整页的比例上下限。上限不能太松：人物轮廓围出来的
        # 大面积白区往往占 10%~25%，而单个气泡很少超过 15%
        "min_area_ratio": 0.0006,
        "max_area_ratio": 0.20,
        # 闭运算核（像素），用于闭合气泡描边的细小缺口
        "close_gap": 2,
        # 区域平均亮度下限，低于此值视为画面而非气泡
        "min_luma": 165,
        # 区域内暗像素（文字）占比区间
        "min_text_ratio": 0.004,
        "max_text_ratio": 0.55,
        # 区域填充率下限：网点铺满的画格会碎成 fill≈0.3 的碎块
        "min_fill": 0.50,
        # 圆度下限 4πA/P²：气泡≈0.8，人物轮廓围出的白区≈0.3。这是防误检的关键一项。
        "min_circularity": 0.60,
        # 字符级连通块（15~900 像素）至少要有几个，否则不是文字
        "min_charlike": 2,
        # 长线条（>900 像素笔画）占油墨的比例上限，超过说明是衣褶/轮廓线
        "max_line_ink": 0.35,
        # 笔画连通块平均面积下限（区分文字笔画与网点小点）
        "min_stroke_area": 15,
        "max_strokes": 400,
        # 是否顺带找气泡外的手写/自由文字（只作建议框，默认不处理）
        "free_text": True,
        "free_text_max": 10,
    },
    "render": {
        "font": "",  # 空 = 自动挑选系统字体
        "min_font_size": 10,
        "max_font_size": 46,
        "inset": 0.10,       # 内接矩形相对边距
        "line_spacing": 1.12,
        "color": [0, 0, 0],
        "direction": "h",    # h 横排 / v 竖排
        # 擦除时填充的背景色策略：auto=采样 / white=纯白
        "bg_mode": "auto",
    },
}

# 设置面板「检测调参」里可调的 8 个参数，顺序即界面顺序。
# 前端 app.js 的 DETECT_PRESETS / DETECT_FIELDS 是同一份数据的另一个副本，
# 单测会拿这个元组去逐个键比对，任何一边漏改都会挂测试。
DETECT_TUNABLES = (
    "min_luma", "max_area_ratio", "min_stroke_area", "close_gap",
    "min_circularity", "min_charlike", "max_line_ink", "min_fill",
)


def _deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()
_RETRY_DELAYS = (0.02, 0.04, 0.08, 0.12, 0.20, 0.30, 0.50)


def path_lock(path: Path) -> threading.RLock:
    """按规范化路径返回可重入锁，消除同进程并发读写同一文件引起的 WinError 5/32。"""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _is_transient_lock_error(err: OSError) -> bool:
    return isinstance(err, PermissionError) or getattr(err, "winerror", None) in (5, 32, 33)


def _write_text_direct(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            # 网络盘 / 某些 SMB 实现不支持 fsync，退化成仅 flush。
            # 断电时丢最后这一笔，但不会因此让整次保存直接失败。
            pass


def read_text_safe(path: Path, encoding: str = "utf-8") -> str:
    """带路径锁和瞬态锁定重试的文本读取。"""
    with path_lock(path):
        for delay in _RETRY_DELAYS[:4]:
            try:
                return path.read_text(encoding)
            except OSError as e:
                if not _is_transient_lock_error(e):
                    raise
                time.sleep(delay)
        return path.read_text(encoding)


def atomic_write_text(path: Path, text: str) -> None:
    """整文件原子替换。

    直接 write_text 时进程被杀（关窗、断电、任务中断）会留下截断的 JSON，
    读侧只能当坏文件丢掉——那份页面数据里的译文就白翻了。

    临时文件名**不能以点开头**：以前用 `.{name}.tmp`，页面叫 `_P01.jpg` 时就变成
    `._P01.json.tmp`。不少 SMB 服务端（Synology 之类，以及 macOS 共享出来的盘）把
    `._*` 当作 AppleDouble 元数据文件，直接拒绝创建，报 "系统找不到指定的文件"。
    症状是打开素材目录后每一页都 500，但图片接口本身正常。改成
    `{name}.{随机}.tmp` 就绕开了，同目录仍是原子 replace。

    在 Windows / SMB 网络盘上，连续保存+渲染或杀毒软件/资源管理器预览可能短暂占用
    目标文件句柄，导致 `os.replace` 报 `[WinError 5] 拒绝访问` 或 `WinError 32`。
    这里按路径加锁并退避重试；若服务端仍拒绝覆盖重命名，则退回原地覆写。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with path_lock(path):
        try:
            _write_text_direct(tmp, text)
            try:
                os.replace(tmp, path)
                return
            except OSError as e:
                if not _is_transient_lock_error(e):
                    raise
                if path.exists():
                    try:
                        os.chmod(path, 0o666)
                    except OSError:
                        pass
                for delay in _RETRY_DELAYS:
                    time.sleep(delay)
                    try:
                        os.replace(tmp, path)
                        return
                    except OSError as err:
                        if not _is_transient_lock_error(err):
                            raise
                # 某些 SMB/NAS 或外部读句柄禁止覆盖重命名：退回原地覆写并短暂重试
                for attempt in range(3):
                    try:
                        _write_text_direct(path, text)
                        return
                    except OSError as err:
                        if not _is_transient_lock_error(err) or attempt == 2:
                            raise
                        time.sleep(_RETRY_DELAYS[attempt])
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------- 密钥落盘
#
# config.json 可能会被整个目录打包拷走。明文 key 等于随包分发，所以在 Windows 上
# 用 DPAPI（CryptProtectData）加密：密文只对「当前用户 + 当前机器」可解，
# 换台电脑解不开就当作未配置，不会把 key 带给别人。
# 非 Windows 或 API 调用失败时退回明文，行为与旧版一致。

_PROTECT_PREFIX = "dpapi:1:"


def _dpapi(data: bytes, protect: bool) -> bytes | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _Blob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD),
                        ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                       ctypes.POINTER(_Blob)]
        fn.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL

        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _Blob()
        # CRYPTPROTECT_UI_FORBIDDEN = 0x1：后台线程里不弹任何 UI
        if not fn(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
            return None
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, wintypes.HLOCAL))
    except Exception:
        return None


def _protect_key(key: str) -> str | None:
    raw = _dpapi(key.encode("utf-8"), True)
    if not raw:
        return None
    return _PROTECT_PREFIX + base64.b64encode(raw).decode("ascii")


def _unprotect_key(blob: str) -> str | None:
    if not isinstance(blob, str) or not blob.startswith(_PROTECT_PREFIX):
        return None
    try:
        raw = base64.b64decode(blob[len(_PROTECT_PREFIX):])
    except Exception:
        return None
    out = _dpapi(raw, False)
    return out.decode("utf-8", "replace") if out else None


def _read_raw_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_LEGACY_KEY_CHECKED = False

# v1.10.0 之前的「宽松」档就是这 8 个值。其中 close_gap=4 是错的：
# 膨胀半径等于 gap，字块会跟气泡描边粘成一片，塞满字的气泡圆度从 0.8 掉到 0.08，
# 整块被判掉——越「宽松」越漏。v1.10.1 把宽松档改成了 2，但用户盘上存的还是旧值，
# 不主动点一下预设就永远不生效，等于升级了个寂寞。这里做一次性迁移。
_OLD_LOOSE = {
    "min_luma": 130, "max_area_ratio": 0.40, "min_stroke_area": 9, "close_gap": 4,
    "min_circularity": 0.42, "min_charlike": 1, "max_line_ink": 0.55, "min_fill": 0.38,
}

_MIGRATE_DETECT_CHECKED = False


def _migrate_loose_gap() -> None:
    """把盘上恰好等于旧宽松档的配置里的 close_gap 从 4 改成 2。

    只在「其余 7 个参数都和旧宽松档完全一致」时动手：用户自己手调过的话，
    说明他知道自己在做什么，不要替他改。
    """
    global _MIGRATE_DETECT_CHECKED
    if _MIGRATE_DETECT_CHECKED:
        return
    _MIGRATE_DETECT_CHECKED = True
    raw = _read_raw_config()
    det = raw.get("detect") if isinstance(raw, dict) else None
    if not isinstance(det, dict):
        return
    try:
        same = all(abs(float(det.get(k, _OLD_LOOSE[k])) - v) < 1e-9
                   for k, v in _OLD_LOOSE.items())
    except (TypeError, ValueError):
        return
    if not same:
        return
    det["close_gap"] = 2
    try:
        atomic_write_text(CONFIG_PATH, json.dumps(raw, ensure_ascii=False, indent=2))
        log = DATA_DIR / "config.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 检测参数迁移："
                    "旧「宽松」档 close_gap 4 → 2（gap=4 会让塞满字的气泡漏检）\n")
    except Exception:
        pass


def _migrate_legacy_key() -> None:
    """旧版把 api_key 明文写在 config.json 里。首次加载时顺手加密一次。

    只在本机 DPAPI 可用、且盘上确实是明文 key 时才改写；失败就保持原样，
    下一次保存设置时也会走到同样的加密路径。
    """
    global _LEGACY_KEY_CHECKED
    if _LEGACY_KEY_CHECKED:
        return
    _LEGACY_KEY_CHECKED = True
    if os.environ.get("MANGA_TRANS_API_KEY"):
        return                      # 用环境变量供 key 的机器不碰文件
    raw = _read_raw_config()
    api = raw.get("api") if isinstance(raw, dict) else None
    if not isinstance(api, dict):
        return
    if not (api.get("api_key") or "").strip() or api.get("api_key_enc"):
        return
    try:
        save_config(load_config())
    except Exception:
        pass


def load_config() -> dict[str, Any]:
    # 先做一次性迁移：它可能改写盘上的文件，之后读到的就是新值
    _migrate_loose_gap()
    cfg = copy.deepcopy(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg = _deep_merge(cfg, json.loads(CONFIG_PATH.read_text("utf-8")))
        except Exception:
            pass
    # 密文只对本机当前用户有效；解不开就保持空，等用户重填
    enc = cfg["api"].pop("api_key_enc", None) if isinstance(cfg.get("api"), dict) else None
    if enc and not cfg["api"].get("api_key"):
        cfg["api"]["api_key"] = _unprotect_key(enc) or ""
    # 环境变量兜底（不写回文件，避免 key 落盘）
    if os.environ.get("MANGA_TRANS_API_KEY"):
        cfg["api"]["api_key"] = os.environ["MANGA_TRANS_API_KEY"]
    if os.environ.get("MANGA_TRANS_BASE_URL"):
        cfg["api"]["base_url"] = os.environ["MANGA_TRANS_BASE_URL"]
    if os.environ.get("MANGA_TRANS_MODEL"):
        cfg["api"]["model"] = os.environ["MANGA_TRANS_MODEL"]
    _migrate_legacy_key()
    return cfg


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """保存配置。key 优先 DPAPI 加密后落盘；与环境变量一致时干脆不存。"""
    cleaned = copy.deepcopy(cfg or {})
    incoming_key: str | None = None
    if isinstance(cleaned.get("api"), dict):
        cleaned["api"].pop("api_key_masked", None)
        cleaned["api"].pop("api_key_enc", None)
        if "api_key" in cleaned["api"]:
            incoming_key = (cleaned["api"].get("api_key") or "").strip()

    merged = _deep_merge(DEFAULTS, cleaned)
    merged["api"].pop("api_key_masked", None)
    merged["api"].pop("api_key_enc", None)

    # 调用方没带 key（例如只改检测参数）时沿用盘上已有的，别把它清空
    if incoming_key is None:
        old = _read_raw_config().get("api") or {}
        incoming_key = old.get("api_key") or ""
        if not incoming_key and old.get("api_key_enc"):
            incoming_key = _unprotect_key(old["api_key_enc"]) or ""

    env_key = os.environ.get("MANGA_TRANS_API_KEY") or ""
    if incoming_key and env_key and incoming_key == env_key:
        incoming_key = ""      # 与环境变量一致，不落盘

    if incoming_key:
        blob = _protect_key(incoming_key)
        if blob:
            merged["api"]["api_key"] = ""
            merged["api"]["api_key_enc"] = blob
        else:
            merged["api"]["api_key"] = incoming_key   # 无 DPAPI 时退回明文
    else:
        merged["api"]["api_key"] = ""

    atomic_write_text(CONFIG_PATH, json.dumps(merged, ensure_ascii=False, indent=2))
    return load_config()


# ---------------------------------------------------------------- 字体

# Windows 常见中文字体，按漫画嵌字观感排序（黑体类优先）
_FONT_CANDIDATES = [
    ("思源黑体", ["SourceHanSansSC-Regular.otf", "SourceHanSansCN-Regular.otf", "NotoSansSC-Regular.otf"]),
    ("微软雅黑", ["msyh.ttc", "msyh.ttf"]),
    ("冬青黑体", ["YuGothM.ttc"]),
    ("黑体", ["simhei.ttf"]),
    ("等线", ["Deng.ttf"]),
    ("宋体", ["simsun.ttc"]),
]


# 主字体缺字时的回退字体。顺序即优先级：
# 符号字体在前（♪ ♡ ✓ ☀ ♠ 这类只有它们有），CJK 字体在后（生僻字、异体字）。
# 中文主字体普遍没有音符、扑克花色、勾叉和 emoji，不兜底就是一个个豆腐块。
_SYMBOL_FONT_CANDIDATES = [
    ("Segoe UI Symbol", ["seguisym.ttf"]),
    ("Segoe UI Emoji", ["seguiemj.ttf"]),
    ("Noto Sans Symbols 2", ["NotoSansSymbols2-Regular.ttf", "NotoSansSymbols-Regular.ttf"]),
    ("Noto Color Emoji", ["NotoColorEmoji.ttf"]),
    ("Apple Symbols", ["Apple Symbols.ttf"]),
    ("Symbola", ["Symbola.ttf"]),
]


def _font_dirs() -> list[Path]:
    dirs = [FONT_DIR]
    win = os.environ.get("WINDIR", r"C:\Windows")
    dirs.append(Path(win) / "Fonts")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    # macOS / Linux：同一个函数顺带找一下，省得换平台要改两处
    dirs += [Path("/System/Library/Fonts"), Path("/Library/Fonts"),
             Path.home() / "Library" / "Fonts", Path("/usr/share/fonts")]
    return [d for d in dirs if d and d.is_dir()]


_FONT_CACHE: tuple[tuple, list[dict[str, str]]] | None = None


def _dirs_stamp(dirs: list[Path]) -> tuple:
    """目录指纹：路径 + mtime。用来判断字体列表缓存是否还能用。"""
    out = []
    for d in dirs:
        try:
            out.append((str(d), d.stat().st_mtime_ns))
        except OSError:
            out.append((str(d), 0))
    return tuple(out)


def discover_fonts() -> list[dict[str, str]]:
    """返回可用中文字体列表 [{name, path}]，项目 data/fonts 优先。

    结果按「字体目录的 mtime」缓存：排版时每个框都要 resolve_font → 这里，
    30 个框就是 30 次扫盘（iterdir 系统字体目录最慢）。目录没变就直接给上次的列表；
    往 data/fonts 里丢新字体、装新字体都会改动目录 mtime，缓存自然失效。
    """
    global _FONT_CACHE
    dirs = _font_dirs()
    stamp = _dirs_stamp(dirs)
    if _FONT_CACHE and _FONT_CACHE[0] == stamp:
        return [dict(f) for f in _FONT_CACHE[1]]

    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for label, filenames in _FONT_CANDIDATES:
        for d in dirs:
            for fn in filenames:
                p = d / fn
                if p.is_file() and str(p).lower() not in seen:
                    seen.add(str(p).lower())
                    found.append({"name": label, "path": str(p)})
    # data/fonts 下任何 ttf/otf/ttc 都收进来
    if FONT_DIR.is_dir():
        for p in sorted(FONT_DIR.iterdir()):
            if p.suffix.lower() in (".ttf", ".otf", ".ttc") and str(p).lower() not in seen:
                seen.add(str(p).lower())
                found.append({"name": p.stem, "path": str(p)})
    _FONT_CACHE = (stamp, [dict(f) for f in found])
    return found


def resolve_font(preferred: str = "") -> str:
    """把配置里的字体名/路径解析成真实路径；找不到则退回第一个可用字体。"""
    fonts = discover_fonts()
    if not fonts:
        return ""
    if preferred:
        for f in fonts:
            if preferred in (f["path"], f["name"]):
                return f["path"]
        p = Path(preferred)
        if p.is_file():
            return str(p)
    return fonts[0]["path"]


def fallback_font_paths(primary: str = "") -> list[str]:
    """主字体缺字时可以顶上的字体，按优先级排序（不包含主字体本身）。

    符号字体排前面：它们才有 ♪ ♡ ✓ ☀ 和 emoji；中文字体排后面，负责生僻字。
    用户在 data/fonts 里放的字体已经在 discover_fonts() 里，一并作为兜底。
    """
    out: list[str] = []
    seen = {str(primary).lower()}
    dirs = _font_dirs()
    for _label, names in _SYMBOL_FONT_CANDIDATES:
        for d in dirs:
            for fn in names:
                p = d / fn
                key = str(p).lower()
                if p.is_file() and key not in seen:
                    seen.add(key)
                    out.append(str(p))
    for f in discover_fonts():
        key = f["path"].lower()
        if key not in seen:
            seen.add(key)
            out.append(f["path"])
    return out
