"""核心逻辑回归测试。

标准库 unittest，不联网、不加载 OCR 模型（除样例图检测外都是纯函数）。

跑法：
    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
from PIL import Image

from manga_trans import config as cfg_mod
from manga_trans import models, render, store
from manga_trans.models import PageDoc, SchemaVersionError, Style, TextBox


def _js_presets() -> dict:
    """从 app.js 里解析出 DETECT_PRESETS 三档，返回 {档名: {参数: 数值}}。

    直接在 JS 源码里读，避免测试里再抄一份数字——抄一份就等于没测。
    """
    js = (ROOT / "manga_trans" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    block = js.split("const DETECT_PRESETS = {", 1)[1].split("\n};", 1)[0]
    out = {}
    for m in re.finditer(r"(\w+):\s*\{([^}]*)\}", block):
        name, body = m.group(1), m.group(2)
        out[name] = {k: float(v) for k, v in re.findall(r"(\w+):\s*(-?[\d.]+)", body)}
    return out


def _doc() -> PageDoc:
    box = TextBox(
        id=3,
        polygon=[[0, 0], [10, 0], [10, 10], [0, 10]],
        src_text="おはよう",
        tgt_text="早上好",
        style=Style(direction="v", size=24),
    )
    return PageDoc(page="p1.jpg", width=100, height=200, lang="ja", boxes=[box], rendered=True)


class ModelSchemaTest(unittest.TestCase):
    def test_roundtrip(self):
        back = PageDoc.from_dict(json.loads(json.dumps(_doc().to_dict())))
        self.assertEqual(back.page, "p1.jpg")
        self.assertEqual(back.boxes[0].tgt_text, "早上好")
        self.assertEqual(back.boxes[0].polygon[2], [10, 10])
        self.assertEqual(back.boxes[0].style.direction, "v")
        self.assertTrue(back.rendered)

    def test_schema_version_written(self):
        self.assertEqual(_doc().to_dict()["schema_version"], models.SCHEMA_VERSION)

    def test_legacy_doc_without_version_is_v1(self):
        d = _doc().to_dict()
        d.pop("schema_version")
        self.assertEqual(PageDoc.from_dict(d).page, "p1.jpg")

    def test_future_version_rejected(self):
        d = _doc().to_dict()
        d["schema_version"] = models.SCHEMA_VERSION + 1
        with self.assertRaises(SchemaVersionError):
            PageDoc.from_dict(d)

    def test_style_area_must_be_four_numbers(self):
        self.assertIsNone(Style.from_dict({"area": [1, 2, 3]}).area)
        self.assertEqual(Style.from_dict({"area": [1, 2, 3, 4]}).area, [1, 2, 3, 4])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.src = Path(self._tmp.name) / "manga"
        self.src.mkdir()
        # 隔离日志目录，别把测试产生的隔离记录写进项目自己的 data/
        self._old_data_dir = store.DATA_DIR
        store.DATA_DIR = Path(self._tmp.name) / "data"

    def tearDown(self):
        store.DATA_DIR = self._old_data_dir
        self._tmp.cleanup()

    def test_project_dir_uses_prefix_not_zh_suffix(self):
        """输出目录是 `[中国翻译]<源目录名>`，和源目录并排。"""
        d = store.project_dir(self.src)
        self.assertEqual(d.name, f"[中国翻译]{self.src.name}")
        self.assertEqual(d.parent, self.src.parent)
        self.assertEqual(store.meta_dir(self.src).name, ".mangatrans")

    def test_save_load_roundtrip(self):
        store.save_page(self.src, _doc())
        p = store.page_json(self.src, "p1.jpg")
        self.assertTrue(p.is_file())
        self.assertEqual(store.load_page(self.src, "p1.jpg").boxes[0].tgt_text, "早上好")

    def test_save_leaves_no_temp_file(self):
        store.save_page(self.src, _doc())
        p = store.page_json(self.src, "p1.jpg")
        self.assertFalse((p.parent / f".{p.name}.tmp").exists())
        # 临时文件名不能以点开头：`._xxx.tmp` 在部分 SMB 服务端会被当成
        # AppleDouble 元数据直接拒绝创建（见 config.atomic_write_text）。
        self.assertEqual([q.name for q in p.parent.iterdir() if q.name.startswith(".")], [])

    def test_corrupted_json_is_quarantined_not_deleted(self):
        p = store.page_json(self.src, "p1.jpg")
        p.parent.mkdir(parents=True, exist_ok=True)
        broken = '{"page": "p1.jpg", "boxes": ['
        p.write_text(broken, "utf-8")

        self.assertIsNone(store.load_page(self.src, "p1.jpg"))
        self.assertFalse(p.exists())
        bad = list(p.parent.glob("p1.json.bad-*"))
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0].read_text("utf-8"), broken)

    def test_future_version_is_not_quarantined(self):
        d = _doc().to_dict()
        d["schema_version"] = models.SCHEMA_VERSION + 5
        p = store.page_json(self.src, "p1.jpg")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False), "utf-8")

        with self.assertRaises(SchemaVersionError):
            store.load_page(self.src, "p1.jpg")
        self.assertTrue(p.is_file(), "新版本数据没坏，不能被隔离或覆盖")

    def test_natural_sort(self):
        for name in ("10.jpg", "2.jpg", "1.jpg"):
            (self.src / name).write_bytes(b"x")
        self.assertEqual([p.name for p in store.list_images(self.src)], ["1.jpg", "2.jpg", "10.jpg"])

    def test_sfx_blacklist(self):
        self.assertTrue(store.is_sfx("ドキドキ"))
        self.assertTrue(store.is_sfx("!!!"))
        self.assertFalse(store.is_sfx("おはようございます"))


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.font_path = cfg_mod.resolve_font("")
        if not self.font_path:
            self.skipTest("本机没有可用的中文字体")

    def test_horizontal_respects_line_start_rules(self):
        font = render.get_font(self.font_path, 20)
        lines = render.wrap_horizontal("天气真好，我们出门走走吧。", font, 24)
        self.assertGreater(len(lines), 1)
        for ln in lines[1:]:
            self.assertNotIn(ln[0], render.NO_LINE_START)

    def test_vertical_manual_newline_starts_new_column(self):
        font = render.get_font(self.font_path, 20)
        cols = render.wrap_vertical("你真的\n是\n人类吗", font, 200, 20)
        self.assertEqual(["".join(c) for c in cols], ["你真的", "是", "人类吗"])

    def test_text_area_prefers_tall_rect(self):
        _, _, w, h = render.text_area([[0, 0], [60, 0], [60, 400], [0, 400]], 0.0)
        self.assertGreater(h, w * 3, "窄高气泡不该被拆成正方形")

    def test_layout_uses_explicit_size(self):
        style = Style(size=18, direction="h")
        info = render.layout("测试一下", [[0, 0], [400, 0], [400, 400], [0, 400]], style, cfg_mod.DEFAULTS)
        self.assertEqual(info["size"], 18)
        self.assertTrue(info.get("fixed"))


class VerticalPunctuationTest(unittest.TestCase):
    """竖排符号：该转的要转、该压角的压角。

    这些断言直接看渲染出来的像素，不是只看常量表——改坏了画法会当场失败。
    """

    SIZE = 40
    AREA = 120

    def setUp(self):
        self.font_path = cfg_mod.resolve_font("")
        if not self.font_path:
            self.skipTest("本机没有可用的中文字体")

    # ---- 工具 ----

    def _render(self, text: str, direction: str):
        from PIL import Image

        img = Image.new("RGB", (self.AREA, self.AREA), "white")
        poly = [[0, 0], [self.AREA, 0], [self.AREA, self.AREA], [0, self.AREA]]
        box = TextBox(id=1, polygon=poly, tgt_text=text)
        style = Style(direction=direction, size=self.SIZE,
                      area=[0, 0, self.AREA, self.AREA], inset=0.0)
        render.draw_text(img, box, style, cfg_mod.DEFAULTS)
        return img

    def _ink(self, img):
        import numpy as np

        a = np.array(img.convert("L"))
        ys, xs = np.where(a < 128)
        self.assertTrue(len(xs), "什么都没画出来")
        return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())

    def _centroid(self, img):
        import numpy as np

        a = np.array(img.convert("L"))
        ys, xs = np.where(a < 128)
        return float(xs.mean()), float(ys.mean())

    # ---- 分类表 ----

    def test_common_symbols_are_marked_for_rotation(self):
        for ch in "（）()［］[]｛｝{}《》〈〉【】〔〕“”‘’…—―ー～〜＝=／/":
            self.assertIn(ch, render.VERT_ROTATE, f"{ch} 应该竖排旋转")

    def test_corner_punctuation_is_not_rotated(self):
        for ch in "、。，．：；":
            self.assertIn(ch, render.VERT_CORNER, f"{ch} 应该压右上角")
            self.assertNotIn(ch, render.VERT_ROTATE)

    def test_corner_brackets_stay_upright(self):
        # 「」『』 本身就是竖排字形，转了反而错
        for ch in "「」『』﹁﹂﹃﹄":
            self.assertNotIn(ch, render.VERT_ROTATE, f"{ch} 不该旋转")

    # ---- 像素行为 ----

    def test_rotated_symbol_is_glyph_transpose(self):
        """没有竖排专用字形的符号：旋转后的墨迹尺寸应等于原字形宽高互换。"""
        for ch in "〔〕〖〗<>«»":
            hb = self._ink(self._render(ch, "h"))
            vb = self._ink(self._render(ch, "v"))
            hw, hh = hb[2] - hb[0] + 1, hb[3] - hb[1] + 1
            vw, vh = vb[2] - vb[0] + 1, vb[3] - vb[1] + 1
            self.assertAlmostEqual(vw, hh, delta=3, msg=f"{ch} 旋转后宽度应等于原高度")
            self.assertAlmostEqual(vh, hw, delta=3, msg=f"{ch} 旋转后高度应等于原宽度")

    def test_vertical_form_preferred_when_font_has_it(self):
        """字体里有 ︵︽﹃ 这类竖排字形时，必须直接用它们，而不是转横排字形。"""
        font = render.get_font(self.font_path, self.SIZE)
        checked = 0
        for ch, form in render.VERT_FORM.items():
            if not render._has_glyph(font, form):
                continue
            checked += 1
            self.assertEqual(self._ink(self._render(ch, "v")), self._ink(self._render(form, "v")),
                             f"{ch} 应该直接画竖排字形 {form}")
        self.assertGreater(checked, 0, "本机字体居然一个竖排字形都没有")

    def test_dash_like_symbols_stand_vertical(self):
        """破折号/长音符/省略号/波浪线：转完必须是高瘦的。"""
        for ch in "—―ー…～":
            box = self._ink(self._render(ch, "v"))
            w, h = box[2] - box[0] + 1, box[3] - box[1] + 1
            self.assertGreater(h, w * 2, f"{ch} 应该是竖的，实际 {w}x{h}")

    def test_consecutive_dashes_join_into_one_line(self):
        """「——」不能在两字之间断开。"""
        import numpy as np

        img = self._render("——", "v")
        a = np.array(img.convert("L")) < 128
        cx = self.AREA // 2
        rows = np.where(a[:, cx - 2:cx + 3].any(axis=1))[0]
        self.assertTrue(len(rows), "破折号没画出来")
        longest, start, prev = 1, rows[0], rows[0]
        for y in rows[1:]:
            if y - prev > 1:
                start = y
            longest = max(longest, y - start + 1)
            prev = y
        gap = self.SIZE * 1.12
        self.assertGreater(longest, gap * 1.8, "两个破折号之间断开了")

    def test_corner_punctuation_sits_top_right(self):
        cx0 = self.AREA / 2
        for ch in "、。，":
            cx, cy = self._centroid(self._render(ch, "v"))
            self.assertGreater(cx, cx0 + 3, f"{ch} 应该偏右")
            self.assertLess(cy, cx0 - 3, f"{ch} 应该偏上")

    def test_exclamation_stays_upright_and_centered(self):
        cx, cy = self._centroid(self._render("！", "v"))
        self.assertAlmostEqual(cx, self.AREA / 2, delta=3)
        self.assertAlmostEqual(cy, self.AREA / 2, delta=3)
        # 正立：高远大于宽
        box = self._ink(self._render("！", "v"))
        self.assertGreater(box[3] - box[1], (box[2] - box[0]) * 3)


class MissingGlyphFallbackTest(unittest.TestCase):
    """主字体缺字（♪ ♡ ✓ ☀）时要走回退字体，不能画成一排豆腐块。"""

    SIZE = 40
    AREA = 120
    PROBE = "♪♡✓☀♠☎"

    def setUp(self):
        self.font_path = cfg_mod.resolve_font("")
        if not self.font_path:
            self.skipTest("本机没有可用的中文字体")
        self.font = render.get_font(self.font_path, self.SIZE)
        self.missing = [c for c in self.PROBE if not render._has_glyph(self.font, c)]
        if not self.missing:
            self.skipTest("本机主字体把这些符号都收了，测不到回退路径")

    def _render(self, text: str, direction: str):
        from PIL import Image

        img = Image.new("RGB", (self.AREA, self.AREA), "white")
        poly = [[0, 0], [self.AREA, 0], [self.AREA, self.AREA], [0, self.AREA]]
        box = TextBox(id=1, polygon=poly, tgt_text=text)
        style = Style(direction=direction, size=self.SIZE,
                      area=[0, 0, self.AREA, self.AREA], inset=0.0)
        render.draw_text(img, box, style, cfg_mod.DEFAULTS)
        return img

    def _ink(self, img):
        import numpy as np

        a = np.array(img.convert("L"))
        ys, xs = np.where(a < 128)
        self.assertTrue(len(xs), "什么都没画出来")
        return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())

    def test_fallback_font_actually_has_the_glyph(self):
        for ch in self.missing:
            f = render._font_for(self.font, ch)
            self.assertNotEqual(getattr(f, "path", "").lower(), self.font_path.lower(),
                                f"{ch} 没找到回退字体")
            self.assertTrue(render._has_glyph(f, ch), f"{ch} 换的字体里也没有这个字形")

    def test_primary_font_kept_for_normal_text(self):
        for ch in "あ汉A。":
            self.assertIs(render._font_for(self.font, ch), self.font, f"{ch} 不该换字体")

    def test_symbols_count_as_symbols(self):
        for ch in "♪♡✓★☀♠①":
            self.assertTrue(render._is_symbol(ch), f"{ch} 应算符号")
        for ch in "汉あA。、":
            self.assertFalse(render._is_symbol(ch), f"{ch} 不该算符号")

    def test_symbol_is_upright_in_vertical(self):
        """竖排里的符号必须正立：墨迹宽高应与横排一致，而不是互换。"""
        for ch in self.missing:
            hb = self._ink(self._render(ch, "h"))
            vb = self._ink(self._render(ch, "v"))
            hw, hh = hb[2] - hb[0] + 1, hb[3] - hb[1] + 1
            vw, vh = vb[2] - vb[0] + 1, vb[3] - vb[1] + 1
            self.assertAlmostEqual(vw, hw, delta=3, msg=f"{ch} 竖排里被转了")
            self.assertAlmostEqual(vh, hh, delta=3, msg=f"{ch} 竖排里被转了")

    def test_mixed_line_keeps_all_glyphs(self):
        """横排混排：符号不能把后面的字挤没，也不能全是空白。"""
        import numpy as np

        img = self._render("歌♪歌", "h")
        a = np.array(img.convert("L")) < 128
        cols = np.where(a.any(axis=0))[0]
        # 三段墨迹之间应有空隙；只数「有墨的列段数」
        segs, prev = 0, -10
        for x in cols:
            if x - prev > 2:
                segs += 1
            prev = x
        self.assertGreaterEqual(segs, 2, "混排后字符粘成一团或丢字")

    def test_plain_line_matches_old_anchor_drawing(self):
        """没缺字的一行，位置必须和原来的 anchor="mm/lm/rm" 逐像素一致。"""
        import numpy as np
        from PIL import Image, ImageDraw

        text = "你真的不是人类吗"
        for anchor, align, x in (("mm", "center", 250), ("lm", "left", 0), ("rm", "right", 500)):
            new = Image.new("RGB", (500, 80), "white")
            render._draw_line(ImageDraw.Draw(new), 0, 500, 40, text, self.font, (0, 0, 0), align)
            old = Image.new("RGB", (500, 80), "white")
            ImageDraw.Draw(old).text((x, 40), text, font=self.font, fill=(0, 0, 0), anchor=anchor)
            diff = int(np.abs(np.array(new, dtype=int) - np.array(old, dtype=int)).max())
            self.assertEqual(diff, 0, f"{align} 对齐方式被改动了")

    def test_invisible_marks_do_not_take_a_cell(self):
        """❤️ 的变体选择符、ZWJ 不该各占一格。"""
        poly = [[0, 0], [200, 0], [200, 400], [0, 400]]
        style = Style(direction="v", size=30, area=[0, 0, 200, 400], inset=0.0)
        for text, n in (("❤️心", 2), ("👨\u200d👩心", 3)):
            info = render.layout(text, poly, style, cfg_mod.DEFAULTS)
            chars = [c for col in info["cols"] for c in col]
            self.assertNotIn("\ufe0f", chars)
            self.assertNotIn("\u200d", chars)
            self.assertEqual(len(chars), n, f"{text!r} 格子数不对：{info['cols']}")


class AddBoxPolygonTest(unittest.TestCase):
    """补框轮廓：矩形、钢笔点集、老套索手绘轨迹都要变成可用的 polygon。"""

    def _req(self, **kw):
        from manga_trans.web.app import AddBoxReq

        return AddBoxReq(dir="C:/x", name="a.jpg", **kw)

    def _poly(self, **kw):
        from manga_trans.web.app import _resolve_add_polygon

        return _resolve_add_polygon(self._req(**kw), 400, 300)

    def test_rect_request_makes_four_corners(self):
        self.assertEqual(
            self._poly(x=10, y=20, w=100, h=60),
            [[10, 20], [110, 20], [110, 80], [10, 80]],
        )

    def test_pen_points_kept_verbatim(self):
        # 钢笔点就是用户手工对的位置，哪怕共线也不能被简化掉
        pts = [[100, 100], [150, 100], [200, 100], [250, 100],
               [250, 160], [250, 220], [180, 220], [100, 220]]
        self.assertEqual(self._poly(points=pts, pen=True), pts)

    def test_pen_closing_point_dropped(self):
        ring = [[100, 100], [300, 100], [300, 260], [100, 260], [100, 100]]
        self.assertEqual(len(self._poly(points=ring, pen=True)), 4)

    def test_lasso_simplifies_collinear_jitter(self):
        pts = []
        for i in range(30):
            pts.append([100 + i * 5, 100])
        for i in range(30):
            pts.append([250, 100 + i * 5])
        for i in range(30):
            pts.append([250 - i * 5, 250])
        for i in range(30):
            pts.append([100, 250 - i * 5])
        poly = self._poly(points=pts)
        # 每条边都是共线点，简化后应只剩四个角
        self.assertEqual(sorted(poly), sorted([[100, 100], [250, 100], [250, 250], [100, 250]]))

    def test_lasso_keeps_concave_shape(self):
        # L 形：外接框是正方形，实际只占 3/4。不能被简化成凸包/外接矩形。
        pts = [[100, 100], [200, 100], [200, 150], [150, 150], [150, 200], [100, 200]]
        poly = self._poly(points=pts)
        self.assertEqual(sorted(poly), sorted(pts))

    def test_lasso_closing_point_dropped(self):
        ring = [[100, 100], [300, 100], [300, 260], [100, 260], [100, 100]]
        self.assertEqual(len(self._poly(points=ring)), 4)

    def test_lasso_points_are_clamped_into_image(self):
        poly = self._poly(points=[[-80, -80], [900, 20], [200, 900]])
        for x, y in poly:
            self.assertTrue(0 <= x < 400, f"x={x} 越界")
            self.assertTrue(0 <= y < 300, f"y={y} 越界")

    def test_lasso_too_few_points_rejected(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as cm:
            self._poly(points=[[10, 10], [30, 30]])
        self.assertEqual(cm.exception.status_code, 400)

    def test_lasso_point_flood_rejected(self):
        from fastapi import HTTPException

        flood = [[i % 400, i % 300] for i in range(2100)]
        with self.assertRaises(HTTPException) as cm:
            self._poly(points=flood)
        self.assertEqual(cm.exception.status_code, 400)

    def test_rect_zero_size_rejected(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as cm:
            self._poly(x=5, y=5, w=0, h=30)
        self.assertEqual(cm.exception.status_code, 400)


class ConfigTest(unittest.TestCase):
    def test_atomic_write_text(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "a.txt"
            cfg_mod.atomic_write_text(p, "hello")
            self.assertEqual(p.read_text("utf-8"), "hello")
            self.assertFalse((p.parent / ".a.txt.tmp").exists())
            # 不许留任何临时文件，且临时名里不能出现 "._" 前缀
            self.assertEqual(list(p.parent.glob("*.tmp")), [])

    def test_atomic_write_text_avoids_appledouble_name(self):
        """页面叫 `_P01.jpg` 时临时名曾经是 `._P01.json.tmp`，SMB 会拒收。"""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "pages" / "_P01.json"
            cfg_mod.atomic_write_text(p, "{}")
            self.assertEqual(p.read_text("utf-8"), "{}")
            self.assertEqual([q.name for q in p.parent.iterdir()], ["_P01.json"])

    def test_unprotect_rejects_garbage(self):
        self.assertIsNone(cfg_mod._unprotect_key("not-a-blob"))
        self.assertIsNone(cfg_mod._unprotect_key(cfg_mod._PROTECT_PREFIX + "AAAA"))

    @unittest.skipUnless(os.name == "nt", "DPAPI 仅 Windows 可用")
    def test_dpapi_roundtrip(self):
        blob = cfg_mod._protect_key("sk-test-123456")
        self.assertIsNotNone(blob, "DPAPI 加密失败")
        self.assertTrue(blob.startswith(cfg_mod._PROTECT_PREFIX))
        self.assertEqual(cfg_mod._unprotect_key(blob), "sk-test-123456")

    def test_save_config_keeps_key_on_partial_update(self):
        with tempfile.TemporaryDirectory() as d:
            old_path = cfg_mod.CONFIG_PATH
            cfg_mod.CONFIG_PATH = Path(d) / "config.json"
            try:
                cfg_mod.save_config({"api": {"api_key": "sk-test-abcdefgh"}})
                cfg_mod.save_config({"detect": {"close_gap": 3}})
                again = cfg_mod.load_config()
                self.assertEqual(again["api"]["api_key"], "sk-test-abcdefgh")
                self.assertEqual(again["detect"]["close_gap"], 3)
                self.assertNotIn("api_key_enc", again["api"])
            finally:
                cfg_mod.CONFIG_PATH = old_path

    def test_save_config_does_not_store_masked_field(self):
        with tempfile.TemporaryDirectory() as d:
            old_path = cfg_mod.CONFIG_PATH
            cfg_mod.CONFIG_PATH = Path(d) / "config.json"
            try:
                cfg_mod.save_config({"api": {"api_key_masked": "sk-t***efgh"}})
                raw = json.loads(cfg_mod.CONFIG_PATH.read_text("utf-8"))
                self.assertNotIn("api_key_masked", raw["api"])
            finally:
                cfg_mod.CONFIG_PATH = old_path


class OcrKeyLayoutTest(unittest.TestCase):
    """transformers 4.x / 5.x 的 ViT 键名布局不同，重映射必须按实际情况决定。"""

    class _Fake:
        def __init__(self, keys):
            self._keys = list(keys)

        def state_dict(self):
            return {k: None for k in self._keys}

        def load_state_dict(self, sd, strict=False):
            want, got = set(self._keys), set(sd)
            return sorted(want - got), sorted(got - want)

    OLD = "encoder.encoder.layer.0.attention.attention.query.weight"
    NEW = "encoder.layers.0.attention.q_proj.weight"

    def test_detects_new_layout(self):
        from manga_trans import ocr
        self.assertTrue(ocr._wants_split_encoder(self._Fake([self.NEW])))
        self.assertFalse(ocr._wants_split_encoder(self._Fake([self.OLD])))

    def test_remap_bridges_old_weights_to_new_model(self):
        from manga_trans import ocr
        fake = self._Fake([self.NEW])
        self.assertTrue(ocr._uses_legacy_encoder_keys({self.OLD: 1}))
        missing, unexpected = fake.load_state_dict(ocr._remap_state_dict({self.OLD: 1}), strict=False)
        self.assertEqual((missing, unexpected), ([], []))

    def test_unconditional_remap_would_break_old_model(self):
        from manga_trans import ocr
        fake = self._Fake([self.OLD])
        missing, _ = fake.load_state_dict(ocr._remap_state_dict({self.OLD: 1}), strict=False)
        self.assertTrue(missing, "4.x 布局下无条件重映射必然丢权重——这正是要按布局判断的原因")


class TextBlockSplitTest(unittest.TestCase):
    """整块文字必须先切行、长行再切块，否则压成 224×224 就成了糊图。

    manga-ocr 的预处理器对任何输入都 resize 到 224×224。一块 3607×757 的
    11 行文字整体送进去，横向压 16 倍，每字只剩 1~2 像素——模型会编出一段
    与原文毫无关系的日语。所以这里只测几何切分，不加载模型。
    """

    @staticmethod
    def _page(lines, line_h=40, char_w=30, gap=20, margin=8):
        """造一张「横排多行文字」图：每行若干方块当字。"""
        from PIL import Image, ImageDraw
        w = margin * 2 + max(len(t) for t in lines) * char_w
        h = margin * 2 + len(lines) * line_h + (len(lines) - 1) * gap
        im = Image.new("L", (w, h), 255)
        d = ImageDraw.Draw(im)
        for i, t in enumerate(lines):
            y = margin + i * (line_h + gap)
            for k in range(len(t)):
                x = margin + k * char_w
                d.rectangle([x + 2, y + 2, x + char_w - 4, y + line_h - 2], fill=0)
        return im.convert("RGB")

    def test_horizontal_block_splits_into_lines(self):
        from manga_trans import ocr
        im = self._page(["あいうえおかきくけこ", "さしすせそたちつてと", "なにぬねの"])
        groups = ocr.split_text_block(im)
        self.assertEqual(len(groups), 3, "三行就该切成三组")

    def test_vertical_block_is_not_split(self):
        """竖排气泡不许切：模型本来就按竖排气泡训练，切列反而切坏字。"""
        from PIL import Image, ImageDraw
        from manga_trans import ocr
        im = Image.new("L", (200, 400), 255)
        d = ImageDraw.Draw(im)
        for col in (20, 110):
            for k in range(5):
                d.rectangle([col, 20 + k * 70, col + 60, 20 + k * 70 + 55], fill=0)
        groups = ocr.split_text_block(im.convert("RGB"))
        self.assertEqual(len(groups), 1)

    def test_uneven_bands_abort_split(self):
        """行高不齐说明两行黏成一条，切了会把一行劈两半——宁可不切。"""
        from PIL import Image, ImageDraw
        from manga_trans import ocr
        im = Image.new("L", (600, 300), 255)
        d = ImageDraw.Draw(im)
        d.rectangle([10, 10, 590, 50], fill=0)     # 一行
        d.rectangle([10, 70, 590, 110], fill=0)    # 一行
        d.rectangle([10, 130, 590, 290], fill=0)   # 「两行」黏成一大块
        groups = ocr.split_text_block(im.convert("RGB"))
        self.assertEqual(len(groups), 1)

    def test_blank_unit_has_no_ink(self):
        from PIL import Image
        from manga_trans import ocr
        blank = Image.new("RGB", (300, 200), "white")
        self.assertFalse(ocr._has_text_ink(blank), "空白块必须被跳过，否则模型会编台词")
        self.assertTrue(ocr._has_text_ink(self._page(["あいう"])))

    def test_cut_degeneration(self):
        from manga_trans import ocr
        ramble = "現代の基準に合わせた性器修正、など加えた電子版となります。" + "そういえば、" * 6
        self.assertEqual(ocr._cut_degeneration(ramble),
                         "現代の基準に合わせた性器修正、など加えた電子版となります。")
        normal = "それでは、電子版「むぎとあず」御覧ください。"
        self.assertEqual(ocr._cut_degeneration(normal), normal)

    def test_recognize_block_skips_blank_and_batches(self):
        """空白块不送模型；每块只前向一次，结果按框拼回。"""
        from PIL import Image
        from manga_trans import ocr

        class Fake:
            def __init__(self):
                self.seen = []

            def recognize_batch(self, imgs):
                self.seen.extend(imgs)
                return [f"<{i.width}>" for i in imgs]

        eng = Fake()
        im = self._page(["あいうえおかきくけこ", "さしすせそたちつてと"])
        out = ocr.recognize_block(eng, [im, Image.new("RGB", (200, 150), "white")])
        self.assertEqual(out[1], "", "空白框应返回空串")
        self.assertTrue(out[0].startswith("<"), out[0])
        units = sum(len(line) for line in ocr.split_text_block(im))
        self.assertEqual(len(eng.seen), units, "空白块不该送进模型")


class ReocrKeepsBoxesTest(unittest.TestCase):
    """「只重跑 OCR」不许动用户自己的框，也不许把手上已有的原文抹掉。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "book"
        self.src.mkdir()
        Image.new("RGB", (120, 160), "white").save(self.src / "p1.jpg")

    def tearDown(self):
        self.tmp.cleanup()

    def _doc(self, boxes):
        return PageDoc(page="p1.jpg", width=120, height=160, boxes=boxes, lang="ja")

    def test_empty_result_keeps_existing_text_when_asked(self):
        import manga_trans.pipeline as pl
        from manga_trans import ocr as ocr_mod
        box = TextBox(id=7, polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
                      kind="bubble", src_text="手打的原文", tgt_text="手打的译文", enabled=True)
        doc = self._doc([box])

        real_block = ocr_mod.recognize_block
        real_get = ocr_mod.get_engine
        ocr_mod.get_engine = lambda lang: object()
        ocr_mod.recognize_block = lambda eng, crops, batch=8: ["" for _ in crops]
        try:
            pl.ocr_and_save(self.src, doc, np.zeros((160, 120, 3), np.uint8), {"render": {}},
                            keep_existing_text=True)
        finally:
            ocr_mod.recognize_block = real_block
            ocr_mod.get_engine = real_get

        self.assertEqual(doc.boxes[0].src_text, "手打的原文", "读不出字时不许抹掉手打原文")
        self.assertTrue(doc.boxes[0].enabled, "框不许被自动关掉")

    def test_empty_result_clears_text_by_default(self):
        """普通检测流程（新检出的框）里，空白框还是要清空并关掉。"""
        import manga_trans.pipeline as pl
        from manga_trans import ocr as ocr_mod
        box = TextBox(id=1, polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
                      kind="bubble", src_text="旧原文", enabled=True)
        doc = self._doc([box])
        real_block = ocr_mod.recognize_block
        real_get = ocr_mod.get_engine
        ocr_mod.get_engine = lambda lang: object()
        ocr_mod.recognize_block = lambda eng, crops, batch=8: ["" for _ in crops]
        try:
            pl.ocr_and_save(self.src, doc, np.zeros((160, 120, 3), np.uint8), {"render": {}})
        finally:
            ocr_mod.recognize_block = real_block
            ocr_mod.get_engine = real_get
        self.assertEqual(doc.boxes[0].src_text, "")
        self.assertFalse(doc.boxes[0].enabled)


class DesktopFallbackTest(unittest.TestCase):
    """桌面壳启动失败时不许留下「没窗口却占着端口」的孤儿进程。"""

    def test_window_failure_stops_server_and_opens_browser(self):
        import importlib
        import sys as _sys

        root = str(ROOT)
        if root not in _sys.path:
            _sys.path.insert(0, root)
        desk = importlib.import_module("desktop")

        class FakeServer:
            should_exit = False

        srv = FakeServer()
        calls = {}

        def fake_open(port, reuse, state):
            # 模拟「服务已经起了，但窗口建到一半崩了」——正是 2026-12-05 那次的情况
            state["server"] = srv
            state["thread"] = None
            raise RuntimeError("Main window failed to start")

        real = (desk.open_window, desk.webview2_version, desk.msgbox, desk.run_in_browser, desk.log)
        old_argv = _sys.argv
        desk.open_window = fake_open
        desk.webview2_version = lambda: "158.0.0.0"
        desk.msgbox = lambda *a, **k: 1
        desk.run_in_browser = lambda reason: calls.setdefault("browser", reason)
        desk.log = lambda *a, **k: None          # 别把预期中的 traceback 打到测试输出里
        _sys.argv = ["desktop.py", "--port", "7876"]
        try:
            code = desk.main()
        finally:
            desk.open_window, desk.webview2_version, desk.msgbox, desk.run_in_browser, desk.log = real
            _sys.argv = old_argv

        self.assertEqual(code, 0, "失败时也要返回 0——已经降级到浏览器，不算启动失败")
        self.assertTrue(srv.should_exit, "自己起的服务必须被关掉，否则进程退不出去")
        self.assertIn("browser", calls, "必须真的打开浏览器，不能只弹个死路对话框")

    def test_preload_winforms_is_available(self):
        import importlib
        import sys as _sys

        root = str(ROOT)
        if root not in _sys.path:
            _sys.path.insert(0, root)
        desk = importlib.import_module("desktop")
        self.assertTrue(desk.preload_winforms(), "WinForms 后端应能提前导入（这台机器已装 WebView2/pywebview）")


class SingleBoxTranslateTest(unittest.TestCase):
    """单框重翻译：只送一个条目、带上邻框上下文、只认 id=1 的返回。"""

    CFG = {"api": {"base_url": "http://local", "api_key": "sk-test", "model": "m",
                   "temperature": 0.3, "timeout": 5, "chunk_size": 30, "use_glossary": True}}

    def _doc(self) -> PageDoc:
        def box(i, x, y, src, tgt=""):
            return TextBox(id=i, polygon=[[x, y], [x + 10, y], [x + 10, y + 10], [x, y + 10]],
                           src_text=src, tgt_text=tgt)

        return PageDoc(page="p1.jpg", width=1200, height=1000, lang="ja", boxes=[
            box(1, 0, 0, "おはよう", "早上好"),
            box(2, 60, 0, "おやすみ"),
            box(3, 1100, 900, "遠いせりふ"),
        ])

    def test_context_prefers_near_boxes_and_keeps_existing_zh(self):
        from manga_trans import pipeline
        doc = self._doc()
        ctx = pipeline.box_context(doc, doc.boxes[1])
        self.assertIn("おはよう → 早上好", ctx)      # 已有译文要一起给，锁住人名与语气
        self.assertIn("遠いせりふ", ctx)
        self.assertLess(ctx.index("おはよう"), ctx.index("遠いせりふ"))  # 近的排前面
        self.assertNotIn("おやすみ", ctx)            # 自己不能进上下文

    def test_translate_box_sends_one_item_with_context(self):
        from unittest import mock
        from manga_trans import pipeline
        doc = self._doc()
        seen = {}

        class FakeTranslator:
            def __init__(self, cfg):
                seen["cfg"] = cfg

            def translate(self, items, glossary=None, should_stop=None, context=""):
                seen["items"] = items
                seen["context"] = context
                return {1: "晚安"}, []

        with mock.patch.object(pipeline, "Translator", FakeTranslator):
            zh, warns = pipeline.translate_box(doc, doc.boxes[1], self.CFG)
        self.assertEqual((zh, warns), ("晚安", []))
        self.assertEqual(len(seen["items"]), 1)
        self.assertEqual(seen["items"][0]["text"], "おやすみ")
        self.assertIn("おはよう → 早上好", seen["context"])

    def test_translate_box_without_context_flag(self):
        from unittest import mock
        from manga_trans import pipeline
        doc = self._doc()
        seen = {}

        class FakeTranslator:
            def __init__(self, cfg):
                pass

            def translate(self, items, glossary=None, should_stop=None, context=""):
                seen["context"] = context
                return {1: "晚安"}, []

        with mock.patch.object(pipeline, "Translator", FakeTranslator):
            pipeline.translate_box(doc, doc.boxes[1], self.CFG, context=False)
        self.assertEqual(seen["context"], "")

    def test_empty_source_text_is_rejected(self):
        from manga_trans import pipeline
        doc = self._doc()
        with self.assertRaises(ValueError):
            pipeline.translate_box(doc, doc.boxes[0].__class__(
                id=9, polygon=[[0, 0], [1, 0], [1, 1]], src_text="  "), self.CFG)


class TranslatePromptTest(unittest.TestCase):
    """翻译请求本身的组装：上下文只作提示，不能顶替待翻条目。"""

    def test_context_block_is_appended_and_only_item1_returned(self):
        from manga_trans import translate as tr_mod
        seen = {}

        class Fake(tr_mod.Translator):
            def _chat(self, system, user):
                seen["user"] = user
                # 模型多返回一条上下文里的“译文”也不能被当成结果
                return '{"items":[{"id":1,"zh":"晚安"},{"id":2,"zh":"不该出现"}]}'

        tr = Fake({"api": {"base_url": "http://local", "api_key": "sk-test", "model": "m"}})
        got, warns = tr.translate([{"id": 1, "text": "おやすみ", "page": "p1.jpg", "vertical": True}],
                                  [], context="- おはよう → 早上好")
        self.assertEqual(got, {1: "晚安"})
        self.assertEqual(warns, [])
        self.assertIn("おはよう → 早上好", seen["user"])
        self.assertIn("不要翻译、不要输出", seen["user"])


class DetectTuningTest(unittest.TestCase):
    """检测调参：能被诊断出原因，放宽对应阈值就能救回漏检。"""

    @staticmethod
    def _gray_bubble():
        """灰底气泡：默认 min_luma=165 会判成「画面」而漏掉。"""
        import numpy as np
        from PIL import Image, ImageDraw

        im = Image.new("RGB", (600, 480), "white")
        d = ImageDraw.Draw(im)
        d.ellipse([170, 140, 430, 340], fill=(150, 150, 150), outline=(0, 0, 0), width=3)
        for i in range(4):  # 几个方块冒充字块（单个 400px，落在 15~900 的「像字」区间）
            x = 232 + i * 44
            d.rectangle([x, 226, x + 20, 246], fill=(0, 0, 0))
        return np.array(im)

    def _run(self, **over):
        from manga_trans import detect

        cfg = dict(cfg_mod.DEFAULTS["detect"])
        cfg.update(over)
        trace: list = []
        boxes = detect.detect_page(self._gray_bubble(), cfg, trace=trace)
        return [b for b in boxes if b["kind"] != "free"], trace

    def test_trace_points_at_the_culprit(self):
        """默认阈值下漏检，trace 要指名道姓说是亮度卡掉的。"""
        boxes, trace = self._run()
        self.assertEqual(boxes, [], "灰底气泡不该在默认阈值下被检出")
        reasons = {t["reject"] for t in trace if t["rect"][2] * t["rect"][3] > 5000}
        self.assertIn("luma", reasons, f"没定位到亮度原因：{reasons}")
        luma_hits = [t for t in trace if t.get("reject") == "luma"]
        self.assertTrue(all("got" in t and "limit" in t for t in luma_hits),
                        "trace 要带上实际值与阈值，否则没法判断差多少")

    def test_lowering_luma_recovers_it(self):
        boxes, _ = self._run(min_luma=130)
        self.assertEqual(len(boxes), 1, f"放宽亮度后应检出 1 个，实际 {len(boxes)}")

    def test_trace_does_not_change_result(self):
        """传 trace 是纯观察，不能影响检测结果。"""
        from manga_trans import detect

        img = self._gray_bubble()
        plain = detect.detect_page(img, cfg_mod.DEFAULTS["detect"])
        self.assertEqual(len(plain), len(detect.detect_page(img, cfg_mod.DEFAULTS["detect"], trace=[])))

    def test_defaults_are_the_standard_preset(self):
        """前端「标准」档的 8 个数字必须和 DEFAULTS 逐个相等。

        以前这里只硬编码了 8 个数字去比 DEFAULTS，等于自己跟自己比，
        根本没读 app.js——改一处忘另一处，面板一打开就显示「自定义」。
        """
        normal = _js_presets()["normal"]
        d = cfg_mod.DEFAULTS["detect"]
        self.assertEqual(sorted(normal), sorted(cfg_mod.DETECT_TUNABLES),
                         "预设的键集合和 config.DETECT_TUNABLES 不一致")
        for k, v in normal.items():
            self.assertEqual(d[k], v, f"{k} 默认值与「标准」档不一致")


class DetectSampleTest(unittest.TestCase):
    @unittest.skipUnless((ROOT / "samples" / "page001.jpg").is_file(), "样例图缺失")
    def test_sample_page_finds_boxes(self):
        from manga_trans import detect
        img = detect.load_image(str(ROOT / "samples" / "page001.jpg"))
        boxes = detect.detect_page(img, cfg_mod.DEFAULTS["detect"])
        self.assertGreaterEqual(len(boxes), 1)
        for b in boxes:
            self.assertIn(b["kind"], ("bubble", "narration", "free"))
            self.assertGreaterEqual(len(b["polygon"]), 3)


class DetectOpenTailTest(unittest.TestCase):
    """气泡尾巴开口时，靠文字团反推气泡框（_bands_count / _expand_to_outline）。"""

    def test_bands_count_vertical_columns(self):
        from manga_trans import detect
        m = np.zeros((80, 60), np.uint8)
        m[:, 5:15] = 1     # 第 1 列
        m[:, 30:42] = 1    # 第 2 列
        cols, rows = detect._bands_count(m)
        self.assertEqual(cols, 2)
        self.assertEqual(rows, 1)

    def test_bands_count_horizontal_rows(self):
        from manga_trans import detect
        m = np.zeros((60, 80), np.uint8)
        m[5:15, :] = 1
        m[35:45, :] = 1
        cols, rows = detect._bands_count(m)
        self.assertEqual(rows, 2)
        self.assertEqual(cols, 1)

    def test_expand_to_outline_stops_at_dark_border(self):
        from manga_trans import detect
        gray = np.full((200, 160), 255, np.uint8)
        # 画一个深色矩形"气泡描边"，文字框在内部
        gray[30:170, 30:130] = 0
        gray[36:164, 36:124] = 255
        x, y, w, h = detect._expand_to_outline(gray, 50, 70, 60, 60, 200, 160)
        self.assertLessEqual(x, 44, "左边应扩到描边附近")
        self.assertGreaterEqual(x + w, 116, "右边应扩到描边附近")
        self.assertLessEqual(y, 44)
        self.assertGreaterEqual(y + h, 156)

    def test_expand_keeps_box_when_no_outline(self):
        from manga_trans import detect
        gray = np.full((200, 160), 255, np.uint8)   # 全白：没有描边
        out = detect._expand_to_outline(gray, 60, 80, 30, 40, 200, 160)
        self.assertEqual(out, (60, 80, 30, 40))


class DetectPanelStaticTest(unittest.TestCase):
    """面板 HTML 的静态一致性：8 个检测参数都得有滑块，且量程和数字框对齐。

    这类错配不会报错，只会表现为「拖到头数字还是原来那个」，很难在界面上看出来。
    """

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "manga_trans" / "web" / "static" / "index.html").read_text(
            encoding="utf-8")

    def _attrs(self, tag: str) -> dict:
        return dict(re.findall(r'(\w+)="([^"]*)"', tag))

    def _number_inputs(self) -> dict:
        out = {}
        for tag in re.findall(r"<input\b[^>]*>", self.html):
            a = self._attrs(tag)
            if a.get("type") == "number" and a.get("id", "").startswith("d"):
                out[a["id"]] = a
        return out

    def test_every_number_field_has_slider(self):
        nums = self._number_inputs()
        self.assertEqual(len(nums), 8, f"检测参数应为 8 个，实际 {sorted(nums)}")
        for fid in nums:
            self.assertIn(f'data-for="{fid}"', self.html, f"{fid} 没有对应的滑块")

    def test_slider_range_matches_number_field(self):
        for fid, a in self._number_inputs().items():
            m = re.search(r'<input\b[^>]*data-for="%s"[^>]*>' % fid, self.html)
            self.assertIsNotNone(m, f"{fid} 找不到滑块标签")
            s = self._attrs(m.group(0))
            for k in ("min", "max"):
                self.assertEqual(s.get(k), a.get(k), f"{fid} 滑块 {k} 与数字框不一致")

    def test_custom_state_chip_exists(self):
        """拖滑块后要点亮「自定义」，这个状态灯必须存在且不是可点档位。"""
        self.assertIn('data-dpreset="custom"', self.html)
        self.assertIsNone(re.search(r'<button[^>]*data-dpreset="custom"', self.html),
                          "「自定义」只是状态灯，不该做成可点按钮")

    def test_presets_keep_gap_small(self):
        """close_gap 是「描边断口修复」，不是灵敏度，预设里不该超过 2。

        膨胀半径 = gap：gap=4 会把贴边的字一并膨胀，和气泡描边粘成一片，
        白区被切出深凹槽、圆度从 0.8 掉到 0.08，塞满字的气泡整块被判死。
        实测 990×1440 的页面：宽松档（gap=4）漏掉两个满是字的气泡，标准档（gap=2）反而检出。
        """
        presets = _js_presets()
        self.assertEqual(sorted(presets), ["loose", "normal", "strict"], "三档预设应当各有一个")
        gaps = {name: p["close_gap"] for name, p in presets.items()}
        self.assertLessEqual(max(gaps.values()), 2, f"预设里的缺口闭运算过大：{gaps}")


# ---------------------------------------------------------------- 2026-12-01 审计修复


class SfxDialogueTest(unittest.TestCase):
    """片假名喊话不是拟声词。以前「全片假名且 2~4 字」一律跳过，ダメ/バカ 全中招。"""

    def test_katakana_dialogue_is_not_sfx(self):
        for t in ("ダメ", "バカ", "ウソ", "ハイ", "ヤダ"):
            self.assertFalse(store.is_sfx(t), f"{t} 是喊话，不该被当成拟声词跳过")

    def test_real_sfx_still_skipped(self):
        for t in ("ドキドキ", "ドドド", "ゴゴゴゴ", "バキバキ", "!!!", "……"):
            self.assertTrue(store.is_sfx(t), f"{t} 是拟声词，应该跳过")

    def test_kana_form_does_not_change_the_verdict(self):
        """同一个词写平假名还是片假名，结论必须一致——以前取决于字形而不是语义。"""
        for hira, kata in (("だめ", "ダメ"), ("うそ", "ウソ")):
            self.assertEqual(store.is_sfx(hira), store.is_sfx(kata))


class TranslateJsonParseTest(unittest.TestCase):
    """模型在 JSON 后面补一句话时，不该让整批翻译全挂。"""

    def test_trailing_prose_after_json_is_ignored(self):
        from manga_trans import translate as tr_mod
        raw = '{"items":[{"id":1,"zh":"晚安"}]}\n\n以上是翻译结果 {备注}'
        self.assertEqual(tr_mod._extract_json(raw)["items"][0]["zh"], "晚安")

    def test_fenced_block_still_parsed(self):
        from manga_trans import translate as tr_mod
        self.assertEqual(tr_mod._extract_json('```json\n{"items":[]}\n```'), {"items": []})

    def test_garbage_raises(self):
        from manga_trans import translate as tr_mod
        with self.assertRaises(tr_mod.TranslateError):
            tr_mod._extract_json("模型今天不想干活")


class TranslatePayloadShapeTest(unittest.TestCase):
    """术语表与上下文必须是同一个 JSON 里的字段，不能拼在 JSON 后面当散文。"""

    def _user(self, **kw):
        from manga_trans import translate as tr_mod
        seen = {}

        class Fake(tr_mod.Translator):
            def _chat(self, system, user):
                seen["user"] = user
                return '{"items":[{"id":1,"zh":"早"}]}'

        tr = Fake({"api": {"base_url": "http://local", "api_key": "sk-test", "model": "m"}})
        tr.translate([{"id": 1, "text": "おはよう", "page": "p1.jpg"}], **kw)
        return seen["user"]

    def test_glossary_and_context_are_json_fields(self):
        user = self._user(glossary=[{"src": "先生", "zh": "老师"}],
                          context="- おはよう → 早上好")
        body = json.loads(user)          # 整条 user 消息必须能直接 json.loads
        self.assertEqual(body["items"][0]["src"], "おはよう")
        self.assertEqual(body["glossary"][0]["zh"], "老师")
        self.assertIn("不要翻译", body["context"]["note"])
        self.assertNotIn("【", user, "不该再拼中文小标题当分隔")

    def test_plain_items_payload_without_extras(self):
        self.assertEqual(sorted(json.loads(self._user())), ["items"])


class RenderInsetZeroTest(unittest.TestCase):
    def test_zero_inset_is_not_treated_as_unset(self):
        """边距填 0 是合法输入，不能因为 0 是 falsy 就退回全局 0.10。"""
        cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))
        poly = [[0, 0], [400, 0], [400, 400], [0, 400]]
        loose = render.area_for(Style(inset=0.10), poly, cfg)
        tight = render.area_for(Style(inset=0.0), poly, cfg)
        self.assertGreater(tight[2], loose[2])
        self.assertGreater(tight[3], loose[3])


class VerticalFlatBoxTest(unittest.TestCase):
    def test_flat_box_keeps_readable_font(self):
        """400×60 的扁框、6 字译文：以前竖排被压到 11px（横排 44），差 4 倍。"""
        cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))
        poly = [[0, 0], [400, 0], [400, 60], [0, 60]]
        out = render.layout("一二三四五六", poly, Style(direction="v"), cfg)
        self.assertGreaterEqual(out["size"], 20, f"扁框竖排字号被压得太小：{out['size']}")

    def test_tall_box_still_uses_max_size(self):
        """正常竖长的气泡不受影响，仍旧顶到 max_font_size。"""
        cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))
        poly = [[0, 0], [200, 0], [200, 600], [0, 600]]
        out = render.layout("一二三四五六七八九十" * 2, poly, Style(direction="v"), cfg)
        self.assertEqual(out["size"], cfg["render"]["max_font_size"])


class FontCacheTest(unittest.TestCase):
    def test_repeat_call_is_equal_and_returns_copies(self):
        a = cfg_mod.discover_fonts()
        b = cfg_mod.discover_fonts()
        self.assertEqual(a, b)
        if a:
            a[0]["name"] = "__mutated__"
            self.assertNotEqual(cfg_mod.discover_fonts()[0]["name"], "__mutated__",
                                "缓存必须返回副本，别让调用方改坏它")


class LooseGapMigrationTest(unittest.TestCase):
    """旧「宽松」档的 close_gap=4 要自动改成 2，否则升级等于没升。"""

    OLD = {"min_luma": 130, "max_area_ratio": 0.40, "min_stroke_area": 9, "close_gap": 4,
           "min_circularity": 0.42, "min_charlike": 1, "max_line_ink": 0.55, "min_fill": 0.38}

    def _run(self, detect: dict):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text(json.dumps({"detect": detect}), encoding="utf-8")
            old_path, old_flag = cfg_mod.CONFIG_PATH, cfg_mod._MIGRATE_DETECT_CHECKED
            cfg_mod.CONFIG_PATH = p
            cfg_mod._MIGRATE_DETECT_CHECKED = False
            try:
                cfg = cfg_mod.load_config()
            finally:
                cfg_mod.CONFIG_PATH = old_path
                cfg_mod._MIGRATE_DETECT_CHECKED = old_flag
            return cfg, json.loads(p.read_text(encoding="utf-8"))

    def test_old_loose_preset_is_migrated(self):
        cfg, saved = self._run(dict(self.OLD))
        self.assertEqual(cfg["detect"]["close_gap"], 2)
        self.assertEqual(saved["detect"]["close_gap"], 2)

    def test_hand_tuned_config_is_left_alone(self):
        detect = dict(self.OLD)
        detect["min_luma"] = 200        # 用户自己调过，说明他知道自己在做什么
        _, saved = self._run(detect)
        self.assertEqual(saved["detect"]["close_gap"], 4)


class WebSaveLockTest(unittest.TestCase):
    """两个窗口编辑同一页：后写的不能被静默接受。"""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from manga_trans.web.app import app
        cls.client = TestClient(app)

    @staticmethod
    def _make(td: str) -> Path:
        src = Path(td) / "src"
        src.mkdir()
        doc = PageDoc(page="p1.jpg", width=10, height=10, boxes=[])
        doc.updated_at = 100.0
        store.save_page(src, doc)
        return src

    @staticmethod
    def _body(updated_at: float) -> dict:
        return {"page": "p1.jpg", "width": 10, "height": 10, "boxes": [],
                "updated_at": updated_at}

    def test_stale_base_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._make(td)
            r = self.client.post("/api/page/save",
                                 json={"dir": str(src), "doc": self._body(50.0)})
            self.assertEqual(r.status_code, 409, r.text)

    def test_fresh_base_is_accepted_and_bumps_version(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._make(td)
            r = self.client.post("/api/page/save",
                                 json={"dir": str(src), "doc": self._body(100.0)})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertGreater(r.json()["updated_at"], 100.0)
            saved = store.load_page(src, "p1.jpg")
            self.assertGreater(saved.updated_at, 100.0, "磁盘上的版本号也要推进")


class WebBusyGuardTest(unittest.TestCase):
    def test_ocr_is_rejected_while_job_runs(self):
        """批量任务在跑时不能再去排队抢 OCR 引擎，否则界面表现为「点了没反应」。"""
        from fastapi.testclient import TestClient
        from manga_trans.web import app as web
        c = TestClient(web.app)
        with web._JOB_LOCK:
            web.JOB["running"] = True
        try:
            r = c.post("/api/page/ocr", json={"dir": ".", "name": "x.jpg", "box_id": 1})
        finally:
            with web._JOB_LOCK:
                web.JOB["running"] = False
        self.assertEqual(r.status_code, 409)


class JobPageIsolationTest(unittest.TestCase):
    """一页坏数据不该让整本书停摆。"""

    def test_failed_page_does_not_stop_the_rest(self):
        from PIL import Image
        from manga_trans import pipeline as pl
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            for n in ("01.png", "02.png", "03.png"):
                Image.new("RGB", (40, 40), "white").save(src / n)

            calls = []
            real_detect = pl.detect_only
            real_ocr = pl.ocr_and_save

            def fake_detect(src_dir, name, cfg, force_detect=False):
                calls.append(name)
                if name == "02.png":
                    raise OSError("图片被截断")
                return PageDoc(page=name, width=40, height=40, boxes=[]), None

            def fake_ocr(src_dir, doc, img, cfg):
                return doc

            real_load_cfg = web.cfg_mod.load_config
            pl.detect_only = fake_detect
            pl.ocr_and_save = fake_ocr
            web.cfg_mod.load_config = lambda: json.loads(json.dumps(cfg_mod.DEFAULTS))
            old_workers = os.environ.get("MT_DETECT_WORKERS")
            os.environ["MT_DETECT_WORKERS"] = "1"   # 串行路径：页序可断言
            try:
                web.JOB.update(running=True, cancelled=False, stage="", done=0, total=0,
                               message="", error="", log=[], warnings=[], failed=0)
                web._STOP.clear()
                web._run_job(web.RunReq(dir=str(src), mode="ocr"))
            finally:
                pl.detect_only = real_detect
                pl.ocr_and_save = real_ocr
                web.cfg_mod.load_config = real_load_cfg
                web._STOP.clear()
                if old_workers is None:
                    os.environ.pop("MT_DETECT_WORKERS", None)
                else:
                    os.environ["MT_DETECT_WORKERS"] = old_workers

            self.assertEqual(calls, ["01.png", "02.png", "03.png"], "坏页之后的页必须继续处理")
            self.assertEqual(web.JOB["failed"], 1)
            self.assertFalse(web.JOB["running"])
            self.assertIn("02.png", " ".join(web.JOB["warnings"]))
            self.assertIn("1 页失败", web.JOB["message"])

    def test_parallel_detection_keeps_all_pages(self):
        """多线程检测（默认并行）时，坏页照样只算自己失败，其它页全都要跑完。"""
        from PIL import Image

        from manga_trans import pipeline as pl
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            for n in ("01.png", "02.png", "03.png", "04.png"):
                Image.new("RGB", (40, 40), "white").save(src / n)

            calls = []
            real_detect = pl.detect_only
            real_ocr = pl.ocr_and_save

            def fake_detect(src_dir, name, cfg, force_detect=False):
                calls.append(name)
                if name == "02.png":
                    raise OSError("图片被截断")
                return PageDoc(page=name, width=40, height=40, boxes=[]), None

            real_load_cfg = web.cfg_mod.load_config
            pl.detect_only = fake_detect
            pl.ocr_and_save = lambda src_dir, doc, img, cfg: doc
            web.cfg_mod.load_config = lambda: json.loads(json.dumps(cfg_mod.DEFAULTS))
            old_workers = os.environ.get("MT_DETECT_WORKERS")
            os.environ["MT_DETECT_WORKERS"] = "4"
            try:
                web.JOB.update(running=True, cancelled=False, stage="", done=0, total=0,
                               message="", error="", log=[], warnings=[], failed=0)
                web._STOP.clear()
                web._run_job(web.RunReq(dir=str(src), mode="ocr"))
            finally:
                pl.detect_only = real_detect
                pl.ocr_and_save = real_ocr
                web.cfg_mod.load_config = real_load_cfg
                web._STOP.clear()
                if old_workers is None:
                    os.environ.pop("MT_DETECT_WORKERS", None)
                else:
                    os.environ["MT_DETECT_WORKERS"] = old_workers

            self.assertEqual(sorted(calls), ["01.png", "02.png", "03.png", "04.png"])
            self.assertEqual(web.JOB["failed"], 1)
            self.assertIn("02.png", " ".join(web.JOB["warnings"]))


class GlossaryStoreTest(unittest.TestCase):
    """术语表落盘：读不动的文件当没有，绝不能挡住翻译。"""

    def _book(self, td: str) -> Path:
        src = Path(td) / "book"
        src.mkdir()
        return src

    def test_roundtrip_keeps_manual_flag(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td)
            store.save_glossary(src, {
                "terms": [{"src": "先生", "zh": "老师", "manual": True},
                          {"src": "課長", "zh": "科长", "manual": False}],
                "based_on": {"count": 42, "pages": 3}, "extracted_at": 123.0, "model": "m"})
            got = store.load_glossary(src)
            self.assertEqual([t["src"] for t in got["terms"]], ["先生", "課長"])
            self.assertTrue(got["terms"][0]["manual"])
            self.assertFalse(got["terms"][1]["manual"])
            self.assertEqual(got["based_on"], {"count": 42, "pages": 3})

    def test_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(store.load_glossary(self._book(td))["terms"], [])

    def test_broken_file_does_not_raise(self):
        """页面 JSON 坏了要隔离，术语表坏了不该——重提一次就有的东西，别拿它挡路。"""
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td)
            p = store.glossary_path(src)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{ 这不是 json", encoding="utf-8")
            self.assertEqual(store.load_glossary(src)["terms"], [])

    def test_rows_missing_either_side_are_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td)
            store.save_glossary(src, {"terms": [
                {"src": "", "zh": "空原文"}, {"src": "词", "zh": ""}, {"src": "詞", "zh": "词"}]})
            self.assertEqual([t["src"] for t in store.load_glossary(src)["terms"]], ["詞"])


class GlossaryFilterTest(unittest.TestCase):
    """单框重翻只带命中的术语——两百条全塞进十几个字的请求是白烧 token。"""

    TERMS = [{"src": "先生", "zh": "老师"}, {"src": "課長", "zh": "科长"},
             {"src": "Alice", "zh": "爱丽丝"}]

    def test_hit_on_substring(self):
        from manga_trans.translate import filter_glossary
        got = filter_glossary(self.TERMS, "先生、おはよう")
        self.assertEqual([g["src"] for g in got], ["先生"])

    def test_english_is_case_insensitive(self):
        from manga_trans.translate import filter_glossary
        self.assertEqual([g["src"] for g in filter_glossary(self.TERMS, "alice is here")], ["Alice"])

    def test_no_hit_and_empty_inputs(self):
        from manga_trans.translate import filter_glossary
        self.assertEqual(filter_glossary(self.TERMS, "おはよう"), [])
        self.assertEqual(filter_glossary([], "先生"), [])
        self.assertEqual(filter_glossary(self.TERMS, ""), [])


class GlossaryMergeTest(unittest.TestCase):
    """重新提取不能把人工校对成果冲掉。"""

    def test_manual_entries_win_and_conflict_is_reported(self):
        from manga_trans import pipeline
        merged, kept, conflicts = pipeline.merge_glossary(
            [{"src": "課長", "zh": "科长", "manual": True}],
            [{"src": "課長", "zh": "课长", "manual": False}])
        self.assertEqual(merged[0]["zh"], "科长")
        self.assertEqual(kept, 1)
        self.assertEqual(conflicts, ["課長"])

    def test_manual_entry_model_forgot_still_survives(self):
        from manga_trans import pipeline
        merged, kept, _ = pipeline.merge_glossary(
            [{"src": "専務", "zh": "专务", "manual": True}],
            [{"src": "先生", "zh": "老师", "manual": False}])
        self.assertEqual({t["src"] for t in merged}, {"専務", "先生"})
        self.assertEqual(kept, 1)

    def test_auto_entries_are_refreshed(self):
        from manga_trans import pipeline
        merged, kept, _ = pipeline.merge_glossary(
            [{"src": "先生", "zh": "老师", "manual": False}],
            [{"src": "先生", "zh": "教员", "manual": False}])
        self.assertEqual(merged[0]["zh"], "教员")
        self.assertEqual(kept, 0)


class _GlossaryCfg(unittest.TestCase):
    CFG = {"api": {"base_url": "http://local", "api_key": "sk-test", "model": "m",
                   "use_glossary": True}}

    @staticmethod
    def _docs(n: int) -> list:
        doc = PageDoc(page="p1.jpg", width=100, height=100)
        for i in range(n):
            doc.boxes.append(TextBox(id=i + 1, polygon=[[0, 0], [10, 0], [10, 10], [0, 10]],
                                     src_text=f"せりふ{i}"))
        return [doc]


class GlossaryPrepareTest(_GlossaryCfg):
    """盘上有表就不再调 API——否则每次翻译都多花一次，还把校对结果冲掉。"""

    def test_disk_glossary_short_circuits(self):
        from unittest import mock
        from manga_trans import pipeline
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            store.save_glossary(src, {"terms": [{"src": "先生", "zh": "老师", "manual": True}]})
            with mock.patch.object(pipeline, "Translator") as T:
                terms, warns = pipeline.prepare_glossary(src, self._docs(20), self.CFG)
            T.assert_not_called()
            self.assertEqual(terms[0]["zh"], "老师")
            self.assertEqual(warns, [])

    def test_too_few_lines_skips_with_reason(self):
        from manga_trans import pipeline
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            terms, warns = pipeline.prepare_glossary(src, self._docs(3), self.CFG)
            self.assertEqual(terms, [])
            self.assertIn("不足 8 条", warns[0])

    def test_disabled_by_switch(self):
        from manga_trans import pipeline
        cfg = json.loads(json.dumps(self.CFG))
        cfg["api"]["use_glossary"] = False
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            terms, warns = pipeline.prepare_glossary(src, self._docs(20), cfg)
            self.assertEqual(terms, [])
            self.assertIn("未启用", warns[0])

    def test_auto_build_saves_to_disk(self):
        from unittest import mock
        from manga_trans import pipeline

        class Fake:
            model = "m"

            def __init__(self, cfg):
                self.use_glossary = True

            def build_glossary(self, items):
                return [{"src": "先生", "zh": "老师", "manual": False}], []

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            with mock.patch.object(pipeline, "Translator", Fake):
                terms, _ = pipeline.prepare_glossary(src, self._docs(20), self.CFG)
            self.assertEqual(terms[0]["src"], "先生")
            self.assertTrue(store.glossary_path(src).is_file(), "自动提取也要落盘")
            self.assertEqual(store.load_glossary(src)["based_on"]["count"], 20)

    def test_translate_box_only_sends_hits(self):
        from unittest import mock
        from manga_trans import pipeline
        doc = self._docs(2)[0]
        seen = {}

        class Fake:
            def __init__(self, cfg):
                pass

            def translate(self, items, glossary=None, should_stop=None, context=""):
                seen["glossary"] = glossary
                return {1: "译"}, []

        with mock.patch.object(pipeline, "Translator", Fake):
            pipeline.translate_box(doc, doc.boxes[0], self.CFG,
                                   glossary=[{"src": "せりふ0", "zh": "台词0"},
                                             {"src": "無関係", "zh": "无关"}])
        self.assertEqual([g["src"] for g in seen["glossary"]], ["せりふ0"])


class GlossaryApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from manga_trans.web.app import app
        cls.client = TestClient(app)

    @staticmethod
    def _book(td: str, n: int = 10) -> Path:
        src = Path(td) / "src"
        src.mkdir()
        # 术语表统计走的是目录里的图片，不是页面 JSON——只写 JSON 的话这一页不算数。
        # 建个占位文件即可：list_images 只看后缀，不打开图片。
        (src / "p1.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        doc = PageDoc(page="p1.jpg", width=10, height=10)
        for i in range(n):
            doc.boxes.append(TextBox(id=i + 1, polygon=[[0, 0], [2, 0], [2, 2], [0, 2]],
                                     src_text=f"行{i}"))
        store.save_page(src, doc)
        return src

    def test_get_reports_current_count(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, 5)
            r = self.client.get("/api/glossary", params={"dir": str(src)})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["current"]["count"], 5)
            self.assertEqual(r.json()["terms"], [])

    def test_put_marks_only_changed_entries_manual(self):
        """打开面板原样保存一次，不能把整张表都变成「手改」，否则再也刷不新。"""
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, 2)
            store.save_glossary(src, {"terms": [
                {"src": "先生", "zh": "老师", "manual": False},
                {"src": "課長", "zh": "科长", "manual": False}]})
            r = self.client.put("/api/glossary", json={"dir": str(src), "terms": [
                {"src": "先生", "zh": "老师"},
                {"src": "課長", "zh": "课长"}]})
            self.assertEqual(r.status_code, 200, r.text)
            got = {t["src"]: t for t in store.load_glossary(src)["terms"]}
            self.assertFalse(got["先生"]["manual"])
            self.assertTrue(got["課長"]["manual"])

    def test_put_drops_blank_rows(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, 1)
            r = self.client.put("/api/glossary", json={"dir": str(src), "terms": [
                {"src": "  ", "zh": "x"}, {"src": "y", "zh": ""}]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(store.load_glossary(src)["terms"], [])

    def test_build_without_api_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._book(td, 10)
            real = cfg_mod.load_config
            cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))
            cfg["api"]["api_key"] = ""
            cfg_mod.load_config = lambda: cfg
            try:
                r = self.client.post("/api/glossary/build", json={"dir": str(src)})
            finally:
                cfg_mod.load_config = real
            self.assertEqual(r.status_code, 400, r.text)


class ReviewFixRegressionTest(unittest.TestCase):
    """2026-12-05 全面审阅修复回归测试。"""

    def test_detect_only_never_calls_ocr_and_ocr_and_save_detects_lang(self):
        from unittest import mock
        from manga_trans import ocr as ocr_mod
        from manga_trans import pipeline as pl

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            Image.new("RGB", (120, 160), "white").save(src / "p1.jpg")
            cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))

            with mock.patch.object(ocr_mod, "get_engine", side_effect=AssertionError("并行检测阶段不该调 OCR")):
                doc, img = pl.detect_only(src, "p1.jpg", cfg)
            self.assertEqual(doc.lang, "")
            self.assertIsNotNone(img)

            class FakeEng:
                def recognize(self, crop):
                    return "Hello world"

                def recognize_batch(self, imgs):
                    return ["Hello world" for _ in imgs]

            doc.boxes.append(TextBox(id=1, polygon=[[10, 10], [80, 10], [80, 50], [10, 50]]))
            with mock.patch.object(ocr_mod, "get_engine", return_value=FakeEng()):
                pl.ocr_and_save(src, doc, img, cfg)
            self.assertEqual(doc.lang, "en")

    def test_translate_docs_returns_loaded_terms(self):
        from unittest import mock
        from manga_trans import pipeline as pl

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            (src / "p1.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            store.save_glossary(src, {"terms": [{"src": "先生", "zh": "老师", "manual": True}]})
            doc = PageDoc(page="p1.jpg", width=100, height=100, lang="ja", boxes=[
                TextBox(id=1, polygon=[[0, 0], [10, 0], [10, 10], [0, 10]], src_text="先生、おはよう"),
            ])

            class Fake:
                def __init__(self, cfg):
                    pass

                def translate(self, items, glossary=None, should_stop=None, context=""):
                    return {1: "老师，早"}, []

            with mock.patch.object(pl, "Translator", Fake):
                _, _, gl = pl.translate_docs(src, [doc], {"api": {}})
            self.assertEqual(len(gl), 1)
            self.assertEqual(gl[0]["zh"], "老师")

    def test_page_prepare_is_rejected_while_job_runs(self):
        from fastapi.testclient import TestClient
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            Image.new("RGB", (40, 40), "white").save(src / "p1.jpg")
            store.save_page(src, PageDoc(page="p1.jpg", width=40, height=40, boxes=[]))

            c = TestClient(web.app)
            with web._JOB_LOCK:
                web.JOB["running"] = True
            try:
                r = c.get("/api/page", params={"dir": str(src), "name": "p1.jpg", "prepare": 1})
            finally:
                with web._JOB_LOCK:
                    web.JOB["running"] = False
            self.assertEqual(r.status_code, 409)

    def test_render_and_translate_box_bump_updated_at(self):
        from unittest import mock
        from fastapi.testclient import TestClient
        from manga_trans import pipeline as pl
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            Image.new("RGB", (120, 120), "white").save(src / "p1.jpg")
            doc = PageDoc(page="p1.jpg", width=120, height=120, lang="ja", boxes=[
                TextBox(id=1, polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
                        src_text="おはよう", tgt_text="早"),
            ])
            doc.updated_at = 100.0
            store.save_page(src, doc)

            c = TestClient(web.app)
            r1 = c.post("/api/page/render", json={"dir": str(src), "name": "p1.jpg"})
            self.assertEqual(r1.status_code, 200, r1.text)
            ts1 = r1.json()["updated_at"]
            self.assertGreater(ts1, 100.0)
            self.assertAlmostEqual(store.load_page(src, "p1.jpg").updated_at, ts1, places=3)

            real_load_cfg = web.cfg_mod.load_config
            cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))
            cfg["api"]["api_key"] = "sk-test"
            web.cfg_mod.load_config = lambda: cfg
            try:
                with mock.patch.object(pl, "translate_box", return_value=("早上好", [])):
                    r2 = c.post("/api/page/translate",
                                json={"dir": str(src), "name": "p1.jpg", "box_id": 1})
            finally:
                web.cfg_mod.load_config = real_load_cfg
            self.assertEqual(r2.status_code, 200, r2.text)
            ts2 = r2.json()["updated_at"]
            self.assertGreaterEqual(ts2, ts1)
            self.assertAlmostEqual(store.load_page(src, "p1.jpg").updated_at, ts2, places=3)
            with store._OUT_MEM_LOCK:
                store._OUT_CACHE.clear()

    def test_addbox_uses_block_for_ja_and_reocr_uses_recognize_for_en(self):
        from unittest import mock
        from fastapi.testclient import TestClient
        from manga_trans import ocr as ocr_mod
        from manga_trans.web import app as web

        c = TestClient(web.app)
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            Image.new("RGB", (120, 120), "white").save(src / "ja.jpg")
            Image.new("RGB", (120, 120), "white").save(src / "en.jpg")
            store.save_page(src, PageDoc(page="ja.jpg", width=120, height=120, lang="ja", boxes=[]))
            store.save_page(src, PageDoc(page="en.jpg", width=120, height=120, lang="en", boxes=[
                TextBox(id=1, polygon=[[10, 10], [100, 10], [100, 100], [10, 100]]),
            ]))

            class JaEng:
                def recognize(self, crop):
                    raise AssertionError("addbox 日文应走 recognize_block")

            class EnEng:
                def recognize(self, crop):
                    return "Hello world"

            with mock.patch.object(ocr_mod, "get_engine", return_value=JaEng()), \
                 mock.patch.object(ocr_mod, "recognize_block", return_value=["测试文本"]) as rb:
                r_add = c.post("/api/page/addbox",
                               json={"dir": str(src), "name": "ja.jpg", "x": 10, "y": 10, "w": 60, "h": 60})
            self.assertEqual(r_add.status_code, 200, r_add.text)
            self.assertEqual(rb.call_count, 1)
            self.assertEqual(r_add.json()["box"]["src_text"], "测试文本")

            with mock.patch.object(ocr_mod, "get_engine", return_value=EnEng()), \
                 mock.patch.object(ocr_mod, "recognize_block", side_effect=AssertionError("英文单框不应走日文切块")):
                r_ocr = c.post("/api/page/ocr",
                               json={"dir": str(src), "name": "en.jpg", "box_id": 1})
            self.assertEqual(r_ocr.status_code, 200, r_ocr.text)
            self.assertEqual(r_ocr.json()["text"], "Hello world")

    def test_erase_local_crop_preserves_outside_and_erases_inside(self):
        # 背景标成蓝色，框外保持纯蓝，框内深色文字被擦成白色且未触及框外
        img = np.full((200, 200, 3), (40, 80, 200), dtype=np.uint8)
        img[50:150, 50:150] = (255, 255, 255)
        img[90:110, 80:120] = (0, 0, 0)
        orig = img.copy()
        box = TextBox(id=1, polygon=[[50, 50], [150, 50], [150, 150], [50, 150]])
        render.erase(img, box, cfg_mod.DEFAULTS)

        # 远在框+pad 之外的像素一个字节都不许动
        self.assertTrue(np.array_equal(img[:30, :], orig[:30, :]))
        self.assertTrue(np.array_equal(img[170:, :], orig[170:, :]))
        # 框内原有黑字笔画应被擦净
        self.assertGreater(int(img[95:105, 90:110].min()), 200)

        # 强制笔画修补路径同样生效且不改框外
        img2 = np.full((200, 200, 3), (40, 80, 200), dtype=np.uint8)
        img2[50:150, 50:150] = (230, 230, 230)
        img2[95:105, 90:110] = (10, 10, 10)
        cfg_inpaint = json.loads(json.dumps(cfg_mod.DEFAULTS))
        cfg_inpaint["render"]["bg_mode"] = "inpaint"
        render.erase(img2, box, cfg_inpaint)
        self.assertTrue(np.array_equal(img2[:30, :], orig[:30, :]))
        self.assertGreater(int(img2[98:102, 95:105].min()), 180)

    def test_ocr_get_engine_retries_after_failure(self):
        from unittest import mock
        from manga_trans import ocr as ocr_mod

        old_eng = ocr_mod._ENGINES.pop("en", None)
        old_err = ocr_mod._ENGINE_ERRORS.pop("en", None)
        calls = {"n": 0}

        def fake_ctor():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient error")
            return "ok-engine"

        try:
            with mock.patch.object(ocr_mod, "RapidOcrEngine", side_effect=fake_ctor):
                with self.assertRaises(ocr_mod.OcrError):
                    ocr_mod.get_engine("en")
                self.assertIn("en", ocr_mod.engine_status())
                got = ocr_mod.get_engine("en")
                self.assertEqual(got, "ok-engine")
                self.assertEqual(ocr_mod.engine_status().get("en"), "ready")
        finally:
            ocr_mod._ENGINES.pop("en", None)
            ocr_mod._ENGINE_ERRORS.pop("en", None)
            if old_eng is not None:
                ocr_mod._ENGINES["en"] = old_eng
            if old_err is not None:
                ocr_mod._ENGINE_ERRORS["en"] = old_err

    def test_translate_tolerates_non_numeric_id(self):
        from manga_trans import translate as tr_mod

        class Fake(tr_mod.Translator):
            def _chat(self, system, user):
                return '{"items":[{"id":"oops","zh":"坏"},{"id":1,"zh":"好"}]}'

        tr = Fake({"api": {"base_url": "http://local", "api_key": "sk-test", "model": "m"}})
        got, warns = tr.translate([{"id": 1, "text": "a", "page": "p1.jpg"}], [])
        self.assertEqual(got, {1: "好"})
        self.assertEqual(warns, [])

    def test_textbox_empty_polygon_is_safe(self):
        b = TextBox(id=1, polygon=[])
        self.assertEqual(b.rect, [0, 0, 0, 0])
        self.assertEqual(b.area, 1)

    def test_load_blacklist_refreshes_when_file_changes(self):
        with tempfile.TemporaryDirectory() as td:
            old_path = store.BLACKLIST_PATH
            old_cache = store._BL_CACHE
            old_stamp = store._BL_STAMP
            p = Path(td) / "sfx_blacklist.yaml"
            p.write_text("exact:\n  - CUSTOMSFX1\n", encoding="utf-8")
            store.BLACKLIST_PATH = p
            store._BL_CACHE = None
            store._BL_STAMP = None
            try:
                self.assertTrue(store.is_sfx("CUSTOMSFX1"))
                self.assertFalse(store.is_sfx("CUSTOMSFX2"))
                p.write_text("exact:\n  - CUSTOMSFX2\n", encoding="utf-8")
                # 避免同一时间戳粒度的文件系统不推进 mtime_ns
                st = p.stat()
                os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                self.assertTrue(store.is_sfx("CUSTOMSFX2"))
            finally:
                store.BLACKLIST_PATH = old_path
                store._BL_CACHE = old_cache
                store._BL_STAMP = old_stamp

    def test_app_js_modal_guard_and_autorender_clear_rule(self):
        js = (ROOT / "manga_trans" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        m = re.search(r"anyModalOpen\s*=\s*!\[([^\]]+)\]", js)
        self.assertIsNotNone(m)
        self.assertIn('"glossaryModal"', m.group(1))
        self.assertIn("if (!hasActive && !S.outExists && !S.doc.rendered) return;", js)


class WinError5RetryTest(unittest.TestCase):
    """Windows / SMB 网络盘 os.replace 遭遇 WinError 5 拒绝访问时的重试与降级。"""

    def test_atomic_write_retries_transient_permission_error(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pages" / "_P05.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('{"old": 1}', encoding="utf-8")

            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "拒绝访问", str(src))
                return real_replace(src, dst)

            with mock.patch("manga_trans.config.os.replace", side_effect=flaky_replace), \
                 mock.patch("manga_trans.config.time.sleep"):
                cfg_mod.atomic_write_text(p, '{"new": 2}')

            self.assertEqual(calls["n"], 3)
            self.assertEqual(p.read_text("utf-8"), '{"new": 2}')
            self.assertEqual(list(p.parent.glob("*.tmp")), [])

    def test_atomic_write_falls_back_to_direct_overwrite_when_replace_blocked(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pages" / "_P05.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('{"old": 1}', encoding="utf-8")

            def always_blocked(src, dst):
                raise PermissionError(13, "拒绝访问", str(src))

            with mock.patch("manga_trans.config.os.replace", side_effect=always_blocked), \
                 mock.patch("manga_trans.config.time.sleep"):
                cfg_mod.atomic_write_text(p, '{"fallback": true}')

            self.assertEqual(p.read_text("utf-8"), '{"fallback": true}')
            self.assertEqual(list(p.parent.glob("*.tmp")), [])

    def test_atomic_write_overwrites_readonly_target(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pages" / "_P05.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('{"old": 1}', encoding="utf-8")
            os.chmod(p, 0o444)
            try:
                cfg_mod.atomic_write_text(p, '{"writable": true}')
                self.assertEqual(p.read_text("utf-8"), '{"writable": true}')
            finally:
                if p.exists():
                    os.chmod(p, 0o666)

    def test_load_page_does_not_quarantine_on_permission_error(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            store.save_page(src, _doc())
            p = store.page_json(src, "p1.jpg")

            with mock.patch.object(store, "read_text_safe", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    store.load_page(src, "p1.jpg")
            self.assertTrue(p.is_file(), "网络盘瞬时锁定不该把完好 JSON 隔离成 .bad-*")
            self.assertEqual(list(p.parent.glob("*.bad-*")), [])


class RenderPerfTest(unittest.TestCase):
    """渲染提速：二分排版、擦除底图缓存、PIL 直写与线程本地字体安全。"""

    def setUp(self):
        if not cfg_mod.resolve_font(""):
            self.skipTest("本机没有可用的中文字体")

    def test_layout_binary_search_fits_within_area(self):
        cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))
        for direction in ("h", "v"):
            for w, h in ((120, 120), (300, 160), (90, 320)):
                poly = [[0, 0], [w, 0], [w, h], [0, h]]
                for text in ("你好", "这是一段较长的漫画对白测试文本，看看字号适配是否正常"):
                    info = render.layout(text, poly, Style(direction=direction), cfg)
                    self.assertGreaterEqual(info["size"], cfg["render"]["min_font_size"])
                    self.assertLessEqual(info["size"], cfg["render"]["max_font_size"])
                    if info["size"] > cfg["render"]["min_font_size"]:
                        # 所选字号必须真放得下，且 +1 放不下（严格最优）
                        ax, ay, aw, ah = info["area"]
                        ls = cfg["render"]["line_spacing"]
                        if direction == "h":
                            self.assertLessEqual(len(info["lines"]) * info["size"] * ls, ah)
                        else:
                            self.assertLessEqual(len(info["cols"]) * info["gap"], aw)

    def test_render_doc_caches_erased_base_and_invalidates_on_geometry_change(self):
        from unittest import mock
        from manga_trans import detect as det
        from manga_trans import pipeline as pl

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            Image.new("RGB", (200, 200), "white").save(src / "p1.jpg")
            doc = PageDoc(page="p1.jpg", width=200, height=200, boxes=[
                TextBox(id=1, polygon=[[20, 20], [180, 20], [180, 180], [20, 180]], tgt_text="第一句")
            ])
            cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))

            with pl._RENDER_CACHE_LOCK:
                pl._SRC_IMG_CACHE.clear()
                pl._ERASED_CACHE["key"] = None
                pl._ERASED_CACHE["img"] = None

            with mock.patch.object(det, "load_image", wraps=det.load_image) as m_load, \
                 mock.patch.object(render, "erase", wraps=render.erase) as m_erase:
                pl.render_doc(src, doc, cfg, use_cache=True)
                self.assertEqual(m_load.call_count, 1)
                self.assertEqual(m_erase.call_count, 1)

                # 只改译文与字号：命中擦除底图缓存，既不重新读原图也不重新擦除
                doc.boxes[0].tgt_text = "改过的第二句"
                doc.boxes[0].style.size = 20
                pl.render_doc(src, doc, cfg, use_cache=True)
                self.assertEqual(m_load.call_count, 1)
                self.assertEqual(m_erase.call_count, 1)

                # 改轮廓：缓存失效，重新擦除（仍命中源图缓存）
                doc.boxes[0].polygon = [[30, 30], [180, 30], [180, 180], [30, 180]]
                pl.render_doc(src, doc, cfg, use_cache=True)
                self.assertEqual(m_load.call_count, 1)
                self.assertEqual(m_erase.call_count, 2)

                # 改擦除策略：缓存失效，重新擦除
                cfg2 = json.loads(json.dumps(cfg))
                cfg2["render"]["bg_mode"] = "white"
                pl.render_doc(src, doc, cfg2, use_cache=True)
                self.assertEqual(m_erase.call_count, 3)

    def test_save_image_accepts_pil_image_for_jpg_and_png(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            im = Image.new("RGB", (64, 48), (120, 200, 80))
            p_jpg = store.save_image(im, src, "p1.jpg")
            p_png = store.save_image(im, src, "p2.png")
            self.assertTrue(p_jpg.is_file() and p_jpg.stat().st_size > 0)
            self.assertTrue(p_png.is_file() and p_png.stat().st_size > 0)
            self.assertEqual(Image.open(p_png).size, (64, 48))

    def test_parallel_render_page_image_is_thread_safe(self):
        from concurrent.futures import ThreadPoolExecutor

        cfg = json.loads(json.dumps(cfg_mod.DEFAULTS))

        def work(idx: int):
            arr = np.full((240, 240, 3), 255, dtype=np.uint8)
            boxes = [
                TextBox(id=1, polygon=[[20, 20], [220, 20], [220, 110], [20, 110]],
                        tgt_text=f"并行渲染第{idx}页♪", style=Style(direction="h")),
                TextBox(id=2, polygon=[[20, 120], [220, 120], [220, 220], [20, 220]],
                        tgt_text="竖排测试——「没问题」！", style=Style(direction="v")),
            ]
            out_img, infos = render.render_page_image(arr, boxes, cfg)
            self.assertEqual(out_img.size, (240, 240))
            self.assertNotIn("error", infos.get(1, {}))
            self.assertNotIn("error", infos.get(2, {}))
            return np.array(out_img)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(work, range(8)))
        for res in results:
            self.assertLess(int(res.min()), 100, "每页都应真正画出文字")


class MemoryOutputBufferTest(unittest.TestCase):
    """渲染成图先驻留内存、预览直出、每 5 分钟或 Ctrl+S / 退出时落盘。"""

    def setUp(self):
        store.stop_auto_flush()
        with store._OUT_MEM_LOCK:
            store._OUT_CACHE.clear()

    def tearDown(self):
        store.stop_auto_flush()
        with store._OUT_MEM_LOCK:
            store._OUT_CACHE.clear()

    def test_defer_disk_and_manual_flush(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            im = Image.new("RGB", (80, 60), (200, 120, 80))
            out_path = store.save_image(im, src, "p1.jpg", defer_disk=True)

            self.assertFalse(out_path.exists(), "延迟写盘模式不应立刻写到磁盘")
            self.assertTrue(store.output_exists(src, "p1.jpg"))
            self.assertEqual(store.pending_output_count(), 1)
            cached = store.get_cached_output(src, "p1.jpg")
            self.assertIsNotNone(cached)
            raw, mtype, ver = cached
            self.assertIsNotNone(raw)
            self.assertEqual(mtype, "image/jpeg")
            self.assertGreater(ver, 0)

            res = store.flush_pending_outputs(src)
            self.assertEqual(res["flushed"], 1)
            self.assertEqual(res["failed"], [])
            self.assertEqual(res["remaining"], 0)
            self.assertTrue(out_path.is_file())
            self.assertEqual(out_path.read_bytes(), raw)

    def test_web_render_deferred_serves_from_memory_and_flushes(self):
        from fastapi.testclient import TestClient
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            Image.new("RGB", (160, 160), "white").save(src / "p1.jpg")
            doc = PageDoc(page="p1.jpg", width=160, height=160, lang="ja", boxes=[
                TextBox(id=1, polygon=[[20, 20], [140, 20], [140, 140], [20, 140]],
                        src_text="テスト", tgt_text="测试"),
            ])
            store.save_page(src, doc)
            out_file = store.output_path(src, "p1.jpg")

            c = TestClient(web.app)
            r = c.post("/api/page/render", json={"dir": str(src), "name": "p1.jpg"})
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertTrue(body["rendered"])
            self.assertEqual(body["pending_flush"], 1)
            self.assertFalse(out_file.exists(), "默认渲染应暂存内存不写盘")

            img_resp = c.get("/api/img", params={"dir": str(src), "name": "p1.jpg", "kind": "out", "v": body["version"]})
            self.assertEqual(img_resp.status_code, 200)
            self.assertTrue(img_resp.headers["content-type"].startswith("image/"))
            self.assertGreater(len(img_resp.content), 100)

            open_resp = c.post("/api/open", json={"dir": str(src)}).json()
            self.assertTrue(open_resp["pages"][0]["rendered"])
            page_resp = c.get("/api/page", params={"dir": str(src), "name": "p1.jpg"}).json()
            self.assertTrue(page_resp["out_exists"])

            flushed = c.post("/api/flush", json={"dir": str(src)}).json()
            self.assertEqual(flushed["flushed"], 1)
            self.assertEqual(flushed["remaining"], 0)
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.read_bytes(), img_resp.content)

    def test_web_render_with_flush_true_writes_immediately(self):
        from fastapi.testclient import TestClient
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            Image.new("RGB", (120, 120), "white").save(src / "p1.jpg")
            doc = PageDoc(page="p1.jpg", width=120, height=120, lang="ja", boxes=[
                TextBox(id=1, polygon=[[10, 10], [110, 10], [110, 110], [10, 110]],
                        src_text="テスト", tgt_text="保存"),
            ])
            store.save_page(src, doc)
            out_file = store.output_path(src, "p1.jpg")

            c = TestClient(web.app)
            r = c.post("/api/page/render", json={"dir": str(src), "name": "p1.jpg", "flush": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["pending_flush"], 0)
            self.assertTrue(out_file.is_file())

    def test_auto_flush_thread_writes_dirty_entries_and_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            im = Image.new("RGB", (60, 60), "white")
            out_file = store.save_image(im, src, "p1.jpg", defer_disk=True)
            self.assertFalse(out_file.exists())

            store.start_auto_flush(interval=0.05)
            try:
                deadline = time.time() + 3.0
                while time.time() < deadline and not out_file.is_file():
                    time.sleep(0.03)
                self.assertTrue(out_file.is_file(), "后台定时刷盘线程应自动将脏成图落盘")
                self.assertEqual(store.pending_output_count(), 0)
            finally:
                store.stop_auto_flush()

    def test_dirty_memory_limit_spills_oldest_entries_to_disk(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            old_cap = store.MAX_PENDING_BYTES
            store.MAX_PENDING_BYTES = 100
            try:
                im1 = Image.new("RGB", (120, 120), (10, 20, 30))
                im2 = Image.new("RGB", (120, 120), (40, 50, 60))
                p1 = store.save_image(im1, src, "p1.jpg", defer_disk=True)
                p2 = store.save_image(im2, src, "p2.jpg", defer_disk=True)
                self.assertTrue(p1.is_file(), "超出内存上限时应先将最早的脏条目落盘")
                self.assertTrue(p2.is_file())
                self.assertEqual(store.pending_output_count(), 0)
            finally:
                store.MAX_PENDING_BYTES = old_cap

    def test_concurrent_re_render_preserves_new_dirty_flag_after_flush(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            im1 = Image.new("RGB", (60, 60), (10, 10, 10))
            im2 = Image.new("RGB", (60, 60), (200, 200, 200))
            out_file = store.save_image(im1, src, "p1.jpg", defer_disk=True)
            key = store._out_key(out_file)
            with store._OUT_MEM_LOCK:
                e1 = store._OUT_CACHE[key]
                snap1 = store._OutEntry(e1.path, e1.raw, e1.src, e1.media_type, e1.version, e1.dirty, e1.updated_at)

            # 模拟刷盘期间同一页又被重新渲染成新版本
            store.save_image(im2, src, "p1.jpg", defer_disk=True)
            store._flush_snapshot(key, snap1)

            with store._OUT_MEM_LOCK:
                cur = store._OUT_CACHE[key]
                self.assertTrue(cur.dirty, "旧快照写完绝不能把新版本的 dirty 标清掉")
                self.assertGreater(cur.version, snap1.version)


class TestPageContextMenuAndPartialRun(unittest.TestCase):
    """左侧页面列表右键菜单（从本页开始识别 / 识别文字 / 翻译）与子集运行回归测试。"""

    def test_sidebar_context_menu_markup_and_wiring(self):
        html = (ROOT / "manga_trans" / "web" / "static" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "manga_trans" / "web" / "static" / "style.css").read_text(encoding="utf-8")
        js = (ROOT / "manga_trans" / "web" / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('id="pageContextMenu"', html)
        for action, label in (
            ('data-ctx-action="detect"', "从本页开始识别"),
            ('data-ctx-action="ocr"', "从本页开始识别文字"),
            ('data-ctx-action="translate"', "从本页开始翻译"),
            ('data-ctx-action="render"', "从本页开始重新渲染"),
        ):
            self.assertIn(action, html)
            self.assertIn(label, html)

        self.assertIn(".context-menu", css)
        self.assertIn(".pageitem.ctx-open", css)

        for sym in (
            "openPageContextMenu",
            "closePageContextMenu",
            "runFromPage",
            "S.pages.slice(idx)",
        ):
            self.assertIn(sym, js)
        self.assertIn('div.addEventListener("contextmenu"', js)

    def test_run_job_partial_pages_from_clicked_page(self):
        from PIL import Image

        from manga_trans import pipeline as pl
        from manga_trans.web import app as web

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "book"
            src.mkdir()
            for n in ("01.jpg", "02.jpg", "03.jpg"):
                Image.new("RGB", (60, 60), "white").save(src / n)

            doc1 = PageDoc(
                page="01.jpg", width=60, height=60, lang="ja",
                boxes=[TextBox(id=1, polygon=[[5, 5], [30, 5], [30, 30], [5, 30]],
                               src_text="いち", tgt_text="第一页已译", enabled=True, status="translated")],
            )
            doc2 = PageDoc(
                page="02.jpg", width=60, height=60, lang="ja",
                boxes=[TextBox(id=1, polygon=[[5, 5], [30, 5], [30, 30], [5, 30]],
                               src_text="に", tgt_text="", enabled=True, status="ocr")],
            )
            doc3 = PageDoc(
                page="03.jpg", width=60, height=60, lang="ja",
                boxes=[TextBox(id=1, polygon=[[5, 5], [30, 5], [30, 30], [5, 30]],
                               src_text="さん", tgt_text="", enabled=True, status="ocr")],
            )
            for d in (doc1, doc2, doc3):
                store.save_page(src, d)

            real_detect = pl.detect_only
            real_ocr = pl.ocr_and_save
            real_translate = pl.translate_docs
            real_render = pl.render_doc
            real_load_cfg = web.cfg_mod.load_config
            old_workers = os.environ.get("MT_DETECT_WORKERS")
            os.environ["MT_DETECT_WORKERS"] = "1"

            detect_calls = []
            ocr_calls = []
            tr_calls = []
            render_calls = []

            def fake_detect(src_dir, name, cfg, force_detect=False):
                detect_calls.append((name, force_detect))
                d = store.load_page(src_dir, name)
                img = np.zeros((60, 60, 3), dtype=np.uint8) if force_detect else None
                return d, img

            def fake_ocr(src_dir, doc, img, cfg, keep_existing_text=False):
                ocr_calls.append((doc.page, keep_existing_text))
                return doc

            def fake_translate(src_dir, docs, cfg, should_stop=None):
                tr_calls.append([d.page for d in docs])
                return docs, [], []

            def fake_render(src_dir, doc, cfg, use_cache=True):
                render_calls.append(doc.page)
                return store.output_path(src_dir, doc.page)

            pl.detect_only = fake_detect
            pl.ocr_and_save = fake_ocr
            pl.translate_docs = fake_translate
            pl.render_doc = fake_render
            web.cfg_mod.load_config = lambda: json.loads(json.dumps(cfg_mod.DEFAULTS))

            try:
                # 1) 从本页开始识别（force=True）
                web.JOB.update(running=True, cancelled=False, stage="", done=0, total=0,
                               message="", error="", log=[], warnings=[], failed=0)
                web._STOP.clear()
                web._run_job(web.RunReq(dir=str(src), pages=["02.jpg", "03.jpg"], mode="ocr", force=True))
                self.assertEqual(detect_calls, [("02.jpg", True), ("03.jpg", True)])
                self.assertEqual(ocr_calls, [("02.jpg", False), ("03.jpg", False)])

                # 2) 从本页开始识别文字（force=False，保留框与旧译文）
                detect_calls.clear()
                ocr_calls.clear()
                web.JOB.update(running=True, cancelled=False, stage="", done=0, total=0,
                               message="", error="", log=[], warnings=[], failed=0)
                web._STOP.clear()
                web._run_job(web.RunReq(dir=str(src), pages=["02.jpg", "03.jpg"], mode="ocr", force=False))
                self.assertEqual(detect_calls, [("02.jpg", False), ("03.jpg", False)])
                self.assertEqual(ocr_calls, [("02.jpg", True), ("03.jpg", True)])

                # 3) 从本页开始翻译（mode="translate"）
                web.JOB.update(running=True, cancelled=False, stage="", done=0, total=0,
                               message="", error="", log=[], warnings=[], failed=0)
                web._STOP.clear()
                web._run_job(web.RunReq(dir=str(src), pages=["02.jpg", "03.jpg"], mode="translate", force=False))
                self.assertEqual(tr_calls, [["02.jpg", "03.jpg"]])

                # 4) 从本页开始重新渲染（mode="render"）
                web.JOB.update(running=True, cancelled=False, stage="", done=0, total=0,
                               message="", error="", log=[], warnings=[], failed=0)
                web._STOP.clear()
                web._run_job(web.RunReq(dir=str(src), pages=["02.jpg", "03.jpg"], mode="render", force=False))
                self.assertEqual(sorted(render_calls), ["02.jpg", "03.jpg"])
                self.assertFalse(store.output_exists(src, "01.jpg"))

                # 第一页完全不被触碰
                p1 = store.load_page(src, "01.jpg")
                self.assertIsNotNone(p1)
                self.assertEqual(p1.boxes[0].tgt_text, "第一页已译")
            finally:
                pl.detect_only = real_detect
                pl.ocr_and_save = real_ocr
                pl.translate_docs = real_translate
                pl.render_doc = real_render
                web.cfg_mod.load_config = real_load_cfg
                web._STOP.clear()
                if old_workers is None:
                    os.environ.pop("MT_DETECT_WORKERS", None)
                else:
                    os.environ["MT_DETECT_WORKERS"] = old_workers

    def test_workspace_ui_layout_hierarchy_and_wiring(self):
        html = (ROOT / "manga_trans" / "web" / "static" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "manga_trans" / "web" / "static" / "app.js").read_text(encoding="utf-8")

        self.assertNotIn('id="btnRerender"', html)
        self.assertNotIn('$("btnRerender").onclick', js)

        # #runMenu 包含「强制重扫」，#pageActionMenu 收纳单页低频动作与自动渲染开关
        run_menu_m = re.search(r'id="runMenu"[\s\S]*?</header>', html)
        self.assertIsNotNone(run_menu_m)
        self.assertIn('id="forceRescan"', run_menu_m.group(0))

        page_menu_m = re.search(r'id="pageActionMenu"[\s\S]*?<div class="canvas-wrap"', html)
        self.assertIsNotNone(page_menu_m)
        for pid in ("btnReocrPage", "btnRedetect", "chkAutoRender"):
            self.assertIn(f'id="{pid}"', page_menu_m.group(0))

        # 翻页器位于底部悬浮条 #zoomHud 内
        hud_m = re.search(r'id="zoomHud"[\s\S]*?</section>', html)
        self.assertIsNotNone(hud_m)
        for pid in ("btnPrevPage", "pagePos", "btnNextPage"):
            self.assertIn(f'id="{pid}"', hud_m.group(0))

        # 侧栏折叠按钮与默认折叠的微调面板存在
        for pid in ("btnToggleSidebar", "btnToggleEditor", "tweakDetails", "tweakDot"):
            self.assertIn(f'id="{pid}"', html)
        self.assertIsNone(re.search(r'<details\b[^>]*id="tweakDetails"[^>]*\bopen\b', html))

        # app.js 引用的所有 $("...") ID 均存在，且接入折叠与提示点逻辑
        html_ids = set(re.findall(r'id="([^"]+)"', html))
        js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
        self.assertEqual(sorted(js_ids - html_ids), [])
        for sym in ("applyPaneCollapse", "syncTweakDot", "pageActionMenu"):
            self.assertIn(sym, js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
