# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""页面数据契约。

一个页面 = 一份 PageDoc，序列化成 JSON 存在
  [中国翻译]<源目录>/.mangatrans/pages/<页名>.json
这份 JSON 是整个工具的中间产物：检测、识别、翻译、嵌字、人工校对全部围绕它转。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any


def _now() -> float:
    return round(time.time(), 3)


# ---------------------------------------------------------------- 格式版本
#
# 页面 JSON 是这台机器的唯一真值，还可能被用户手改或用脚本批处理，
# 所以结构本身需要一个自报版本：读到旧版能升级，读到新版要拒绝，而不是
# 用 d.get(默认值) 把不认识的东西悄悄填平。
#
# 改动 boxes/style 的字段（新增、改名、类型变化）时：SCHEMA_VERSION += 1，
# 并在 _migrate() 里补一段从上一版到这一版的升级逻辑。
SCHEMA_VERSION = 1


class SchemaVersionError(RuntimeError):
    """页面数据由更新版本的程序写出，当前版本无法安全解析。"""


def _migrate(d: dict[str, Any], ver: int) -> dict[str, Any]:
    """把旧版页面数据升到当前结构。

    v1 是首个带版本号的格式，无需转换。以后每加一版，在这里按 ver 逐级补齐：
        if ver < 2: ...
    """
    return d


@dataclass
class Style:
    font: str = ""          # 空 = 跟随全局配置
    size: int = 0           # 0 = 自动适配
    direction: str = "h"    # h 横排 / v 竖排
    color: list[int] = field(default_factory=lambda: [0, 0, 0])
    line_spacing: float = 1.12
    inset: float = 0.10
    align: str = "center"   # center / left / right（横排有效）
    dx: int = 0             # 整体位移微调
    dy: int = 0
    area: list[int] | None = None  # 手动指定的文字区域 [x,y,w,h]；None = 按气泡轮廓自动算

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Style":
        d = d or {}
        return cls(
            font=d.get("font", ""),
            size=int(d.get("size", 0) or 0),
            direction=d.get("direction", "h") if d.get("direction") in ("h", "v") else "h",
            color=list(d.get("color", [0, 0, 0])),
            line_spacing=float(d.get("line_spacing", 1.12)),
            inset=float(d.get("inset", 0.10)),
            align=d.get("align", "center") if d.get("align") in ("center", "left", "right") else "center",
            dx=int(d.get("dx", 0)),
            dy=int(d.get("dy", 0)),
            area=[int(v) for v in d["area"]] if isinstance(d.get("area"), (list, tuple)) and len(d["area"]) == 4 else None,
        )


@dataclass
class TextBox:
    id: int
    polygon: list[list[int]]              # 文字区域轮廓（擦除用）
    kind: str = "bubble"                  # bubble / narration / free / sfx
    src_text: str = ""
    tgt_text: str = ""
    enabled: bool = True                  # False = 不处理，保留原图
    status: str = "new"                   # new / ocr / translated / rendered / skipped / failed / manual
    style: Style = field(default_factory=Style)
    fit_size: int = 0                     # 上次渲染实际用的字号（style.size=0 时由引擎算出，只读）
    bg: list[int] | None = None           # 擦除填充色（None = 自动采样）
    note: str = ""
    ocr_conf: float = 0.0

    @property
    def rect(self) -> list[int]:
        if not self.polygon:
            return [0, 0, 0, 0]
        xs = [p[0] for p in self.polygon]
        ys = [p[1] for p in self.polygon]
        return [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]

    @property
    def area(self) -> int:
        if not self.polygon:
            return 1
        xs = [p[0] for p in self.polygon]
        ys = [p[1] for p in self.polygon]
        return max(1, (max(xs) - min(xs)) * (max(ys) - min(ys)))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TextBox":
        poly = [[int(p[0]), int(p[1])] for p in d.get("polygon") or []]
        return cls(
            id=int(d.get("id", 0)),
            polygon=poly,
            kind=d.get("kind", "bubble"),
            src_text=d.get("src_text", "") or "",
            tgt_text=d.get("tgt_text", "") or "",
            enabled=bool(d.get("enabled", True)),
            status=d.get("status", "new"),
            style=Style.from_dict(d.get("style")),
            fit_size=int(d.get("fit_size", 0) or 0),
            bg=list(d["bg"]) if d.get("bg") else None,
            note=d.get("note", "") or "",
            ocr_conf=float(d.get("ocr_conf", 0.0) or 0.0),
        )


@dataclass
class PageDoc:
    page: str                             # 文件名，如 p001.jpg
    width: int = 0
    height: int = 0
    lang: str = ""                        # 识别出的源语言 ja/en
    boxes: list[TextBox] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rendered: bool = False
    updated_at: float = field(default_factory=_now)

    # ---------------------------------------------------------------- 工具
    def next_id(self) -> int:
        return max((b.id for b in self.boxes), default=0) + 1

    def box(self, box_id: int) -> TextBox | None:
        for b in self.boxes:
            if b.id == box_id:
                return b
        return None

    def pending(self) -> list[TextBox]:
        """需要翻译的框：启用、非拟声词、有原文。"""
        return [b for b in self.boxes if b.enabled and b.kind != "sfx" and b.src_text.strip()]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "page": self.page,
            "width": self.width,
            "height": self.height,
            "lang": self.lang,
            "boxes": [b.to_dict() for b in self.boxes],
            "warnings": list(self.warnings),
            "rendered": self.rendered,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PageDoc":
        try:
            ver = int(d.get("schema_version", 1) or 1)
        except (TypeError, ValueError):
            ver = 1
        if ver > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"{d.get('page') or '页面数据'} 的格式版本是 {ver}，当前程序只支持到 "
                f"{SCHEMA_VERSION}；请升级 Manga-Trans 后再打开，避免旧版覆盖新数据。"
            )
        d = _migrate(d, ver)
        return cls(
            page=d.get("page", ""),
            width=int(d.get("width", 0) or 0),
            height=int(d.get("height", 0) or 0),
            lang=d.get("lang", "") or "",
            boxes=[TextBox.from_dict(b) for b in d.get("boxes", [])],
            warnings=list(d.get("warnings", [])),
            rendered=bool(d.get("rendered", False)),
            updated_at=float(d.get("updated_at", 0) or 0),
        )
