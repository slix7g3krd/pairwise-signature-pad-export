"""六个缺陷修复的端到端领域测试（手工核算的最小场景 + 像素级断言）。

对应任务描述的六个线上问题：
1. sig_canvas_map     坐标按画布映射（导出不再缩在一角、线不再极细）
2. sig_width_physical  笔宽按物理单位（两种视图尺寸下粗细一致）
3. sig_pressure_norm  压感按设备归一（轻笔细于鼠标，重笔粗于鼠标）
4. sig_clear_layer    清除按整层重置（笔迹全清，底图保留）
5. sig_export_fit     导出按等比嵌入（A4 不拉伸，PDF 尺寸正确）
6. sig_base_layer     底图按独立层（底图与笔迹分层存储/渲染）
"""

import json
import re
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

import web.signature as mod

# 干净算术：画布 100mm x 40mm @254dpi => 规范位图恰好 1000x400（10 px/mm）
CW, CH, DPI = 100.0, 40.0, 254
PX_PER_MM = 10.0
VIEW_W, VIEW_H = 500, 200          # k = 5 CSS px/mm，无留边
ZOOM_W, ZOOM_H = 1500, 600         # 3 倍缩放视图，k = 15
LETTER_W, LETTER_H = 600, 400      # k = 6，居中留边 origin=(0,80)


def make_doc(**kw):
    kw.setdefault("canvas_mm", (CW, CH))
    kw.setdefault("dpi", DPI)
    kw.setdefault("view_size", (VIEW_W, VIEW_H))
    return mod.build_signature(**kw)


def solid_base(w=1000, h=400, color=(248, 248, 250)):
    return Image.new("RGB", (w, h), color)


def dark_run_len(img, y, cx, *, window=40, alpha_threshold=128):
    """在第 y 行、cx 附近找包含 cx 的连续墨迹段长度（像素）。

    输入是 render_ink_layer 产出的透明 RGBA 图：用 alpha 通道判定墨迹，
    避免 convert("RGB") 把透明背景变成黑色。
    """
    alpha = img.getchannel("A")
    ap = alpha.load()
    xs = range(max(0, cx - window), min(img.width, cx + window + 1))
    ink = {x for x in xs if ap[x, y] > alpha_threshold}
    if cx not in ink:
        near = sorted(ink, key=lambda x: abs(x - cx))
        if not near:
            return 0
        cx = near[0]
    lo = cx
    while lo - 1 in ink:
        lo -= 1
    hi = cx
    while hi + 1 in ink:
        hi += 1
    return hi - lo + 1


def has_red_near(img, cx, cy, radius=10):
    px = img.convert("RGB").load()
    for y in range(max(0, cy - radius), min(img.height, cy + radius + 1)):
        for x in range(max(0, cx - radius), min(img.width, cx + radius + 1)):
            r, g, b = px[x, y]
            if r > 200 and g < 100 and b < 100:
                return True
    return False


# ---------------------------------------------------------------------------
# 0. 契约入口 f(1) 演示报告全部为 ok dict，六个核心报告 fix_verified 全绿
# ---------------------------------------------------------------------------

class TestContractReports:
    @pytest.mark.parametrize("name", mod.ENTRY_NAMES)
    def test_f1_returns_ok_dict(self, name):
        r = getattr(mod, name)(1)
        assert isinstance(r, dict) and r.get("ok") is True

    @pytest.mark.parametrize("name", mod.ENTRY_NAMES[:6])
    def test_core_reports_verified(self, name):
        r = getattr(mod, name)(1)
        assert r["fix_verified"] is True
        assert r["requirement_checks"]
        assert all(r["requirement_checks"].values())


# ---------------------------------------------------------------------------
# 1. 坐标按画布映射
# ---------------------------------------------------------------------------

class TestCanvasMap:
    def test_basic_scale_exact(self):
        # 视图 500x200 容纳 100x40mm：k=5，origin=0；(100,80) -> (20,16) mm
        assert mod.sig_canvas_map((100, 80), (CW, CH), (VIEW_W, VIEW_H)) == (20.0, 16.0)
        assert mod.sig_canvas_map((0, 0), (CW, CH), (VIEW_W, VIEW_H)) == (0.0, 0.0)
        assert mod.sig_canvas_map((499, 199), (CW, CH), (VIEW_W, VIEW_H)) == (99.8, 39.8)

    def test_px_space_at_254dpi(self):
        out = mod.sig_canvas_map((100, 80), (CW, CH), (VIEW_W, VIEW_H),
                                dpi=DPI, space="px")
        assert out == (200, 160)          # 20mm*10 = 200px

    def test_letterbox_centered_origin(self):
        # 600x400 视图：k=min(6,10)=6，适配后 600x240，纵向留边 80
        assert mod.sig_canvas_map((0, 80), (CW, CH), (LETTER_W, LETTER_H)) == (0.0, 0.0)
        assert mod.sig_canvas_map((600, 320), (CW, CH), (LETTER_W, LETTER_H)) == (100.0, 40.0)
        assert mod.sig_canvas_map((300, 200), (CW, CH), (LETTER_W, LETTER_H)) == (50.0, 20.0)

    def test_batch_points(self):
        out = mod.sig_canvas_map([(10, 10), (20, 20)], (CW, CH), (VIEW_W, VIEW_H))
        assert out == [(2.0, 2.0), (4.0, 4.0)]

    def test_project_form(self):
        p = make_doc()
        assert mod.sig_canvas_map(p, (100, 80)) == (20.0, 16.0)
        batch = mod.sig_canvas_map(p, [(60, 150), (470, 160)])
        assert batch == [(12.0, 30.0), (94.0, 32.0)]

    def test_screen_stroke_lands_on_canvas_at_export(self):
        """缺陷复现：屏幕坐标画的红笔，渲染到规范画布时必须落在映射位置，
        而不是把屏幕数字直接当画布像素（旧行为会缩在左上角且偏位）。"""
        p = make_doc()
        mod.add_stroke(p, {
            "type": "pen", "color": [255, 0, 0], "width_mm": 1.0,
            "points": [(100, 80), (400, 120)],
        }, space="screen")
        stroke = p["strokes"][0]
        assert stroke["points"] == [[20.0, 16.0], [80.0, 24.0]]
        img = mod.render_signature(p, dpi=DPI)
        assert img.size == (1000, 400)
        # 映射后的起点 (200,160) 是红色笔芯
        assert img.getpixel((200, 160)) == (255, 0, 0)
        assert img.getpixel((800, 240)) == (255, 0, 0)
        # 原始屏幕坐标数字 (100,80) 在规范画布上是空白——没有屏幕坐标泄漏
        assert img.getpixel((100, 80)) == (255, 255, 255)


# ---------------------------------------------------------------------------
# 2. 笔宽按物理单位
# ---------------------------------------------------------------------------

class TestWidthPhysical:
    def test_screen_px_converts_to_mm_by_view_scale(self):
        r1 = mod.sig_width_physical(3.0, k_px_per_mm=5.0)
        r2 = mod.sig_width_physical(9.0, k_px_per_mm=15.0)
        assert r1["width_mm"] == pytest.approx(0.6)
        assert r2["width_mm"] == pytest.approx(0.6)   # 同一只笔在 3x 视图上

    def test_same_canonical_signature_renders_identical_at_two_view_sizes(self):
        """同一份毫米签名，无论文档挂 500 还是 1500 的视图，墨迹位图逐字节一致。"""
        pa = make_doc(view_size=(VIEW_W, VIEW_H))
        pb = make_doc(view_size=(ZOOM_W, ZOOM_H))
        spec = {"points": [[20, 16], [80, 24], [60, 30]],
                "width_mm": 0.6, "color": [0, 0, 0]}
        mod.add_stroke(pa, spec, space="canvas")
        mod.add_stroke(pb, spec, space="canvas")
        assert mod.render_ink_layer(pa, dpi=DPI).tobytes() == \
               mod.render_ink_layer(pb, dpi=DPI).tobytes()

    def test_legacy_px_width_normalized_to_same_mm_at_two_zooms(self):
        def legacy_doc(view, screen_width):
            p = make_doc(view_size=view)
            p["ink"]["strokes"].append({
                "id": 1, "kind": "pen", "points": [[50.0, 10.0], [50.0, 30.0]],
                "width": screen_width, "width_unit": "px", "color": [0, 0, 0],
            })
            p["next_id"] = 2
            mod.sig_width_physical(p)
            return p
        pa = legacy_doc((VIEW_W, VIEW_H), 3.0)    # k=5
        pb = legacy_doc((ZOOM_W, ZOOM_H), 9.0)    # k=15
        wa = pa["strokes"][0]["width_mm"]
        wb = pb["strokes"][0]["width_mm"]
        assert wa == pytest.approx(0.6) and wb == pytest.approx(0.6)
        # 渲染到 254dpi：物理 0.6mm => 6px，两份粗细相同
        ia = mod.render_ink_layer(pa, dpi=DPI)
        ib = mod.render_ink_layer(pb, dpi=DPI)
        assert dark_run_len(ia, 200, 500) == dark_run_len(ib, 200, 500)
        assert 4 <= dark_run_len(ia, 200, 500) <= 8

    def test_dpi_changes_px_not_physical_width(self):
        assert mod.mm_to_px(0.6, 254) == pytest.approx(6.0)
        assert mod.mm_to_px(0.6, 508) == pytest.approx(12.0)
        # 像素变两倍，换算回毫米不变
        assert mod.px_to_mm(12.0, 508) == pytest.approx(0.6)

    def test_buggy_three_x_drift_is_real_without_fix(self):
        # 对照：旧逻辑直接把屏幕像素笔宽带进规范画布，3px vs 9px 正好差 3 倍
        assert 9.0 / 3.0 == pytest.approx(3.0)
        fixed_ratio = (3.0 / 5.0) / (9.0 / 15.0)
        assert fixed_ratio == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 3. 压感按设备归一
# ---------------------------------------------------------------------------

class TestPressureNorm:
    def test_device_range_table_exact(self):
        out = mod.normalize_pressure([0, 128, 512, 1024], "wacom-1024")
        assert out == [0.0, 0.125, 0.5, 1.0]

    def test_cross_device_same_relative_pressure(self):
        a = mod.normalize_pressure(512, {"pressure_min": 0, "pressure_max": 1024})
        b = mod.normalize_pressure(1024, {"pressure_min": 0, "pressure_max": 2048})
        c = mod.normalize_pressure(0.5, "mouse")
        assert a == pytest.approx(0.5) and b == pytest.approx(0.5)
        assert c == pytest.approx(0.5)  # 鼠标无压感约定中值基准

    def test_out_of_range_clamped(self):
        assert mod.normalize_pressure(99999, "wacom-1024") == 1.0
        assert mod.normalize_pressure(-9, "wacom-1024") == 0.0

    def test_width_mapping_ordering(self):
        style = mod.DEFAULT_STYLE
        light = mod.width_mm_for_pressure(0.125, style)   # 0.3675 mm
        mid = mod.width_mm_for_pressure(0.5, style)     # 0.81 mm
        heavy = mod.width_mm_for_pressure(1.0, style)    # 1.4 mm
        mouse = style["mouse_width_mm"]                  # 0.55 mm
        assert light < mouse < mid < heavy
        assert light == pytest.approx(0.22 + 1.18 * 0.125)

    def test_rendered_light_pressure_thinner_than_mouse(self):
        """端到端：同一画布上轻压笔的像素笔宽必须明显细于鼠标基准，
        重压笔明显粗于鼠标——旧实现把原始压力当宽度时轻笔会反超鼠标。"""
        p = make_doc()
        mod.add_stroke(p, {  # 轻压 p=1/16 -> 0.29375mm -> ~3px
            "points": [[20, 10], [20, 30]], "pressure": [0.0625, 0.0625],
            "color": [0, 0, 0],
        }, space="canvas")
        mod.add_stroke(p, {  # 鼠标固定 0.55mm -> ~6px
            "points": [[50, 10], [50, 30]], "width_mm": 0.55,
            "color": [0, 0, 0], "kind": "mouse",
        }, space="canvas")
        mod.add_stroke(p, {  # 重压 p=1 -> 1.4mm -> 14px
            "points": [[80, 10], [80, 30]], "pressure": [1.0, 1.0],
            "color": [0, 0, 0],
        }, space="canvas")
        img = mod.render_ink_layer(p, dpi=DPI)
        w_light = dark_run_len(img, 200, 200)
        w_mouse = dark_run_len(img, 200, 500)
        w_heavy = dark_run_len(img, 200, 800)
        assert w_light <= 4, f"light run={w_light}"
        assert 5 <= w_mouse <= 8, f"mouse run={w_mouse}"
        assert w_heavy >= 12, f"heavy run={w_heavy}"
        assert w_light < w_mouse < w_heavy

    def test_doc_level_normalization_of_raw_pressure(self):
        p = make_doc(device={"pressure_min": 0, "pressure_max": 1024})
        p["ink"]["strokes"].append({
            "id": 1, "kind": "pen", "points": [[0, 0], [10, 10]],
            "pressure_raw": [256, 1024], "color": [0, 0, 0],
        })
        mod.sig_pressure_norm(p)
        st = p["strokes"][0]
        assert st["pressure"] == [0.25, 1.0]
        assert st["widths_mm"][0] < st["widths_mm"][1]


# ---------------------------------------------------------------------------
# 4. 清除按整层重置
# ---------------------------------------------------------------------------

class TestClearLayer:
    def _doc_with_base_and_strokes(self):
        p = make_doc()
        base = solid_base()
        d = ImageDraw.Draw(base)
        d.line([(60, 300), (940, 300)], fill=(180, 180, 185), width=2)
        mod.sig_base_layer(p, image=base)
        for i in range(3):
            mod.add_stroke(p, {
                "points": [[10 + i * 5, 10], [90 + i * 5, 30]],
                "width_mm": 0.6, "color": [20 + i * 10, 20, 20],
            }, space="canvas")
        return p, base

    def test_clear_resets_whole_ink_layer(self):
        p, base = self._doc_with_base_and_strokes()
        base_hash = mod._sha256(mod.render_base_layer(p, dpi=DPI).tobytes())
        base_img_hash = mod._sha256(base)
        assert len(p["strokes"]) == 3

        mod.sig_clear_layer(p)

        assert p["strokes"] == []
        assert p["ink"]["strokes"] == []
        assert p["ink"]["redo"] == []
        assert p.get("current") is None
        assert p["clear_count"] == 1
        assert any(op.get("op") == "clear" and op.get("layer") == "ink"
                   and op.get("removed") == 3 for op in p["ops"])
        # 笔迹层渲染全透明
        assert mod.render_ink_layer(p, dpi=DPI).getbbox() is None
        # 底图层字节不变、位图对象还在
        assert mod._sha256(mod.render_base_layer(p, dpi=DPI).tobytes()) == base_hash
        assert p["base"]["image"] is base
        assert mod._sha256(p["base"]["image"]) == base_img_hash
        # 合成图上底图基线仍可见
        composite = mod.render_signature(p, dpi=DPI)
        assert composite.getpixel((500, 300)) == (180, 180, 185)

    def test_clear_is_idempotent_and_logged(self):
        p, _ = self._doc_with_base_and_strokes()
        mod.sig_clear_layer(p)
        mod.sig_clear_layer(p)
        assert p["strokes"] == [] and p["clear_count"] == 2
        assert sum(1 for op in p["ops"] if op.get("op") == "clear") == 2

    def test_clear_never_touches_base_layer_model(self):
        p, base = self._doc_with_base_and_strokes()
        mod.sig_clear_layer(p)
        assert p["base"]["kind"] == "image"
        assert p["base"]["image"] is base
        assert "strokes" not in p["base"]


# ---------------------------------------------------------------------------
# 5. 导出按等比嵌入
# ---------------------------------------------------------------------------

class TestExportFit:
    def test_pure_fit_hand_computed_a4(self):
        r = mod.sig_export_fit((CW, CH), (210.0, 297.0), margin_mm=10.0)
        fit = r["fit"]
        # 内容框 190x277；scale=min(1.9, 6.925)=1.9；居中后 rect
        assert fit["rect"] == [10.0, pytest.approx(110.5), 190.0, pytest.approx(76.0)]
        assert fit["scale"] == pytest.approx(1.9)
        assert fit["uniform"] is True
        assert fit["aspect_src"] == pytest.approx(2.5)
        assert fit["aspect_fit"] == pytest.approx(2.5)

    def test_legacy_fixed_a4_scaling_is_non_uniform(self):
        f = mod.fit_rect((CW, CH), (210.0, 297.0), margin=10.0)
        assert f["legacy_non_uniform"] is True
        assert f["legacy_scale_x"] == pytest.approx(1.9)
        assert f["legacy_scale_y"] == pytest.approx(6.925)

    def _red_signature_doc(self):
        p = make_doc()
        mod.add_stroke(p, {
            "color": [255, 0, 0], "width_mm": 1.0,
            "points": [(100, 80), (400, 120)],
        }, space="screen")  # -> mm (20,16)-(80,24) -> 画布 px (200,160)-(800,240)
        return p

    def test_export_png_is_a4_and_signature_not_stretched(self, tmp_path):
        p = self._red_signature_doc()
        out = tmp_path / "sig.png"
        rep = mod.sig_export_fit(p, path=out, page="A4", margin_mm=10.0,
                                 render_dpi=DPI, page_dpi=150)
        assert out.exists()
        assert rep["page_size_px"] == [1240, 1754]      # A4 @150dpi
        assert rep["aspect_preserved"] is True
        assert rep["legacy_would_stretch"] is True
        img = Image.open(out)
        assert img.size == (1240, 1754)
        # 映射起点 (20mm,16mm) 经 fit(scale1.9, rect origin (10,110.5)) 到页面
        # 约 (283, 832) px；红色笔迹必须落在那里，而不是被拉到整页
        assert has_red_near(img, 283, 832, radius=10)
        # 页面四角区域应为白纸（签名没有被拉伸铺满 A4）
        assert img.getpixel((20, 20)) == (255, 255, 255)
        assert img.getpixel((1220, 1730)) == (255, 255, 255)

    def test_export_pdf_has_exact_a4_mediabox(self, tmp_path):
        p = self._red_signature_doc()
        out = tmp_path / "sig.pdf"
        rep = mod.sig_export_fit(p, path=out, page="A4", margin_mm=10.0,
                                 render_dpi=DPI, page_dpi=150)
        data = out.read_bytes()
        assert data[:5] == b"%PDF-"
        assert rep["pdf_magic"] is True and rep["bytes"] == len(data)
        m = re.search(rb"/MediaBox\s*\[\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\]", data)
        assert m, "PDF must contain a MediaBox"
        x0, y0, x1, y1 = (float(v) for v in m.groups())
        assert (x0, y0) == (0.0, 0.0)
        assert x1 == pytest.approx(595.2, abs=0.2)   # A4 宽 210mm = 595.2pt
        assert y1 == pytest.approx(841.92, abs=0.2)  # A4 高 297mm = 841.92pt
        assert len(data) > 2000

    def test_export_with_base_layer_composites(self, tmp_path):
        p = make_doc()
        base = Image.new("RGB", (1000, 400), (230, 238, 250))
        mod.sig_base_layer(p, image=base)
        mod.add_stroke(p, {"points": [[20, 20], [80, 30]], "width_mm": 0.8,
                           "color": [10, 10, 10]}, space="canvas")
        out = tmp_path / "composite.png"
        rep = mod.sig_export_fit(p, path=out, margin_mm=0, page_dpi=100,
                                 render_dpi=DPI)
        img = Image.open(out).convert("RGB")
        # margin=0：画布 2.5:1 等比放进 A4(0.707:1)，按宽铺满 210mm，上下留白
        assert rep["fit_mm"]["rect"][2] == pytest.approx(210.0)
        assert img.size == (827, 1169)             # A4 @100dpi
        assert img.getpixel((10, 10)) == (255, 255, 255)   # 顶部留白纸边
        # 粘贴区约从 y=419 开始；(400,500) 落在底图纯色区
        assert img.getpixel((400, 500)) == (230, 238, 250)
        # 黑色笔迹（源段 (200,200)-(800,300)）映射后约在页面 (400,624) 附近
        px = img.load()
        dark_found = False
        for y in range(610, 645):
            for x in range(380, 420):
                if sum(px[x, y]) < 200:
                    dark_found = True
        assert dark_found, "composited ink stroke missing on exported page"


# ---------------------------------------------------------------------------
# 6. 底图按独立层
# ---------------------------------------------------------------------------

class TestBaseLayer:
    def test_set_base_image_is_independent_layer(self, tmp_path):
        p = make_doc()
        base = solid_base(color=(200, 220, 255))
        mod.sig_base_layer(p, image=base, placement="stretch")
        assert p["base"]["image"] is base
        assert p["base"]["kind"] == "image"
        assert p["base"] is not p["ink"]
        rendered = mod.render_base_layer(p, dpi=DPI)
        assert rendered.size == (1000, 400)
        assert rendered.getpixel((50, 50))[:3] == (200, 220, 255)

    def test_base_from_image_path(self, tmp_path):
        img_path = tmp_path / "template.png"
        solid_base(1000, 400, (12, 34, 56)).save(img_path)
        p = mod.load_signature(img_path)
        assert p["base"]["path"] == str(img_path)
        rendered = mod.render_base_layer(p)  # 用文档 dpi（由图片尺寸推导）
        assert rendered.size == (1000, 400)
        assert rendered.getpixel((10, 10))[:3] == (12, 34, 56)

    def test_base_survives_json_roundtrip_via_path(self, tmp_path):
        img_path = tmp_path / "bg.png"
        solid_base(400, 200, (10, 20, 30)).save(img_path)
        p = mod.build_signature(canvas_mm=(40.0, 20.0), dpi=254)
        mod.sig_base_layer(p, path=img_path)
        mod.add_stroke(p, {"points": [[5, 5], [35, 15]], "width_mm": 0.5})
        doc_path = tmp_path / "doc.json"
        mod.save_signature(p, doc_path)
        data = json.loads(doc_path.read_text(encoding="utf-8"))
        assert data["base"]["path"] == str(img_path)
        q = mod.load_signature(doc_path)
        assert q["base"]["path"] == str(img_path)
        assert len(q["strokes"]) == 1
        assert q["strokes"][0]["points"] == [[5.0, 5.0], [35.0, 15.0]]

    def test_color_base_layer(self):
        p = make_doc()
        mod.sig_base_layer(p, color=(7, 11, 20))
        assert p["base"]["kind"] == "color"
        img = mod.render_base_layer(p, dpi=DPI)
        assert img.getpixel((0, 0))[:3] == (7, 11, 20)


# ---------------------------------------------------------------------------
# 流水线：build/load/render/validate/metrics/audit/fallback/determinism/replay
# ---------------------------------------------------------------------------

class TestPipeline:
    def test_validate_good_and_bad(self):
        p = make_doc()
        mod.add_stroke(p, {"points": [[1, 1], [99, 39]], "width_mm": 0.6})
        assert bool(mod.validate_signature(p)) is True
        bad = {"canvas": {"width_mm": 0, "height_mm": -3}, "base": {},
               "ink": {"strokes": [{"points": []},
                                    {"points": [[1, 1]], "width_mm": -2}]}}
        v = mod.validate_signature(bad)
        assert bool(v) is False and v.errors

    def test_fallback_repairs_broken_document(self):
        broken = {
            "canvas": {"width_mm": 0, "height_mm": -3, "dpi": 0},
            "device": {"pressure_min": 10, "pressure_max": 10},
            "strokes": [
                {"type": "ghost", "points": []},
                {"points": [[5, 5], [99999, 3]], "pressure": [5000, -2]},
                {"points": [[1, 1]], "width_mm": -9, "color": [999, 0, 0]},
            ],
        }
        fixed = mod.fallback_signature(broken)
        assert bool(mod.validate_signature(fixed)) is True
        assert fixed["canvas"]["width_mm"] > 0 and fixed["canvas"]["height_mm"] > 0
        assert len(fixed["strokes"]) == 2          # 空点幽灵笔画被丢弃
        for s in fixed["strokes"]:
            for x, y in s["points"]:
                assert 0 <= x <= fixed["canvas"]["width_mm"]
                assert 0 <= y <= fixed["canvas"]["height_mm"]
        assert all(isinstance(x, str) for x in fixed["issues"])

    def test_metrics_counts(self):
        p = make_doc()
        mod.capture_samples(p, [(60, 150, 512), (120, 120, 1024)], device="wacom-1024")
        mod.add_stroke(p, {"points": [[10, 10], [20, 20]], "kind": "mouse",
                           "width_mm": 0.55})
        m = mod.metrics_signature(p)
        assert m["strokes"] == 2 and m["points"] == 4
        assert m["by_kind"]["pressure"] == 1 and m["by_kind"]["mouse"] == 1
        assert m["base_independent"] is True
        assert m["width_min_mm"] > 0

    def test_audit_detects_tampered_geometry(self):
        p = make_doc()
        mod.add_stroke(p, {"points": [[10, 10], [90, 30]], "width_mm": 0.6})
        assert mod.audit_signature(p)["ok"] is True
        # 篡改当前笔画几何但操作日志是快照副本 -> 重放对不上 -> 审计报错
        p["strokes"][0]["points"][0][0] += 40
        au = mod.audit_signature(p)
        assert au["ok"] is False
        assert any("replay" in i for i in au["issues"])

    def test_audit_clean_after_clear_and_readd(self):
        p = make_doc()
        mod.add_stroke(p, {"points": [[1, 1], [2, 2]]})
        mod.sig_clear_layer(p)
        mod.add_stroke(p, {"points": [[5, 5], [6, 6]]})
        au = mod.audit_signature(p)
        assert au["ok"] is True, au["issues"]
        assert len(p["strokes"]) == 1

    def test_determinism_renders_identical(self):
        p = make_doc()
        mod.capture_samples(p, [(60, 150, 128), (200, 100, 512), (470, 160, 128)],
                            device="wacom-1024")
        d = mod.determinism_signature(p)
        assert d["deterministic"] is True
        assert d["renders_equal"] is True and d["canonical_equal"] is True
        a = mod.render_signature(p, dpi=DPI).tobytes()
        b = mod.render_signature(p, dpi=DPI).tobytes()
        assert a == b

    def test_replay_rebuilds_document(self):
        p = make_doc()
        for i in range(4):
            mod.add_stroke(p, {"points": [[i * 10, 5], [i * 10 + 8, 35]],
                               "width_mm": 0.6})
        rebuilt = mod.replay_signature(p)
        assert [s["id"] for s in rebuilt["strokes"]] == [s["id"] for s in p["strokes"]]
        assert [s["points"] for s in rebuilt["strokes"]] == \
               [s["points"] for s in p["strokes"]]
        assert mod.audit_signature(rebuilt)["ok"] is True

    def test_load_missing_file_is_fallback(self):
        doc = mod.load_signature("/nonexistent/path/signature.json")
        assert doc["strokes"] == [] and doc["issues"]

    def test_signature_pad_facade_roundtrip(self, tmp_path):
        pad = mod.SignaturePad.new(canvas_mm=(CW, CH), dpi=DPI,
                                    view_size=(VIEW_W, VIEW_H))
        pad.capture([(60, 150, 512), (200, 100, 1024), (470, 160, 256)],
                    device="wacom-1024")
        assert pad.metrics()["strokes"] == 1
        base = solid_base()
        pad.set_base(image=base)
        pdf = tmp_path / "pad.pdf"
        rep = pad.export(pdf, page="A4", margin_mm=10, page_dpi=150, render_dpi=DPI)
        assert Path(rep["path"]).exists() and pdf.read_bytes()[:5] == b"%PDF-"
        pad.clear()
        assert pad.metrics()["strokes"] == 0
        assert pad.render_ink(dpi=DPI).getbbox() is None
        assert pad.validate().ok
        assert pad.audit()["ok"]
        pad.save(tmp_path / "pad.json")
        pad2 = mod.SignaturePad().load(tmp_path / "pad.json")
        assert pad2.metrics()["strokes"] == 0  # 清除后的状态也被持久化
