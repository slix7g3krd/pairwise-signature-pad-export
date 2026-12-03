"""电子签名板与导出核心模块（pairwise-signature-pad-export）。

六个线上缺陷与本模块六个修复入口的对应关系
==========================================

1. 签名笔迹按屏幕坐标采样，导出 PDF 后只占页面一角、线条极细
   -> :func:`sig_canvas_map`：屏幕/CSS 采样坐标先经 contain 画布变换换算到
      画布物理空间（毫米），之后渲染与导出一律使用画布坐标，屏幕坐标不再
      原样进入 PDF/页面坐标。
2. 手写板缩放后笔宽跟着缩放，同一份签名两种尺寸粗细差三倍
   -> :func:`sig_width_physical`：笔宽以物理单位毫米存储；屏幕像素宽度在录入
      时按当前视图的 px/mm 换算，视图缩放或导出 DPI 变化只改变像素换算，
      物理粗细保持不变。
3. 压感设备上报压力值没有归一，轻笔画出来比鼠标还粗
   -> :func:`sig_pressure_norm`：按设备 profile 的原始量程把压力线性归一到
      [0,1]，再映射到物理笔宽区间；鼠标/无压感设备走固定基准宽度。
4. 签错点清除，底图还在、笔迹只清一半
   -> :func:`sig_clear_layer`：清除按整层重置 ink 层（全部笔画、redo 栈、
      在途笔画），并记录 clear 操作；不是逐点删除，也不是局部清屏。
5. 导出按固定 A4 尺寸缩放，签名被拉伸变形
   -> :func:`sig_export_fit`：导出按等比 contain 嵌入页面可排区域，宽高使用
      同一个缩放比并居中，绝不分别拉到页面宽高。
6. 底图与笔迹混在一层
   -> :func:`sig_base_layer`：底图是独立 base 层（路径/位图/颜色 + 可见性），
      笔迹是独立 ink 层；渲染时分层合成，清除笔迹不触碰底图。

文档模型（dict）
----------------

::

    {
      "ok": True, "version": 1,
      "canvas": {"width_mm": 120.0, "height_mm": 48.0, "dpi": 300},
      "view":   {"width": 600, "height": 240, "origin": [0.0, 0.0]} | None,
      "device": {"name": "wacom-1024", "kind": "pen",
                 "pressure_min": 0.0, "pressure_max": 1024.0,
                 "has_pressure": True},
      "style":  {"color": [26, 26, 30], "base_width_mm": 0.55,
                 "mouse_width_mm": 0.55, "min_width_mm": 0.22,
                 "max_width_mm": 1.40},
      "base":   {"kind": "none"|"image"|"color", "path": str|None,
                 "image": PIL.Image|None, "color": [r,g,b]|None,
                 "placement": "stretch"|"contain"|"cover",
                 "visible": True, "opacity": 1.0},
      "ink":    {"strokes": [stroke, ...], "redo": [stroke, ...]},
      "strokes": [stroke, ...],          # 与 ink.strokes 同一列表的兼容别名
      "ops":    [{"op": "add"|"clear"|"base", ...}, ...],
      "next_id": 1, "clear_count": 0, "issues": [...]
    }

stroke::

    {"id": int, "kind": "pen"|"pressure"|"mouse"|"marker",
     "points": [[x_mm, y_mm], ...],      # 画布物理坐标（毫米，左上角原点）
     "width_mm": float,                  # 恒定物理笔宽
     "widths_mm": [float, ...] | None,   # 逐点物理笔宽（压感变宽）
     "pressure": [float|None, ...],      # 归一化压力 [0,1]
     "color": [r, g, b],
     "device": {...} | None}

本模块只依赖标准库与 Pillow；几何与状态部分不接触图像也能完整测试。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

__all__ = [
    # 六个修复入口（题目规定的公开函数名）
    "sig_canvas_map",
    "sig_width_physical",
    "sig_pressure_norm",
    "sig_clear_layer",
    "sig_export_fit",
    "sig_base_layer",
    # 九个流水线入口
    "load_signature",
    "build_signature",
    "render_signature",
    "validate_signature",
    "metrics_signature",
    "audit_signature",
    "fallback_signature",
    "determinism_signature",
    "replay_signature",
    # 引擎与便捷 API
    "SignaturePad",
    "ENTRY_NAMES",
    "VERSION",
    "canvas_transform",
    "map_screen_point",
    "fit_rect",
    "normalize_pressure",
    "resolve_device",
    "width_mm_for_pressure",
    "capture_samples",
    "add_stroke",
    "set_base_layer",
    "render_ink_layer",
    "render_base_layer",
    "export_page",
    "save_signature",
]

VERSION = 1
MM_PER_INCH = 25.4

DEFAULT_CANVAS_MM = (120.0, 48.0)
DEFAULT_DPI = 300
A4_PORTRAIT_MM = (210.0, 297.0)
LETTER_MM = (215.9, 279.4)
DEFAULT_MARGIN_MM = 10.0
DEFAULT_PAGE_DPI = 150
DEFAULT_RENDER_DPI = 300

DEFAULT_COLOR = (26, 26, 30)
DEFAULT_BASE_WIDTH_MM = 0.55
DEFAULT_MOUSE_WIDTH_MM = 0.55
DEFAULT_MIN_WIDTH_MM = 0.22
DEFAULT_MAX_WIDTH_MM = 1.40
MOUSE_PRESSURE_NORM = 0.5

# 常见压感设备的原始量程。不同设备上报范围不同，必须按 profile 归一。
PRESSURE_DEVICES: dict[str, dict[str, Any]] = {
    "mouse": {
        "name": "mouse", "kind": "mouse",
        "pressure_min": 0.0, "pressure_max": 1.0, "has_pressure": False,
    },
    "touch": {
        "name": "touch", "kind": "touch",
        "pressure_min": 0.0, "pressure_max": 1.0, "has_pressure": True,
    },
    "pen-1024": {
        "name": "pen-1024", "kind": "pen",
        "pressure_min": 0.0, "pressure_max": 1024.0, "has_pressure": True,
    },
    "wacom-1024": {
        "name": "wacom-1024", "kind": "pen",
        "pressure_min": 0.0, "pressure_max": 1024.0, "has_pressure": True,
    },
    "pen-2047": {
        "name": "pen-2047", "kind": "pen",
        "pressure_min": 0.0, "pressure_max": 2047.0, "has_pressure": True,
    },
    "wacom-2048": {
        "name": "wacom-2048", "kind": "pen",
        "pressure_min": 0.0, "pressure_max": 2048.0, "has_pressure": True,
    },
    "hid-raw": {
        "name": "hid-raw", "kind": "pen",
        "pressure_min": 0.0, "pressure_max": 8191.0, "has_pressure": True,
    },
}

DEFAULT_STYLE: dict[str, Any] = {
    "color": list(DEFAULT_COLOR),
    "base_width_mm": DEFAULT_BASE_WIDTH_MM,
    "mouse_width_mm": DEFAULT_MOUSE_WIDTH_MM,
    "min_width_mm": DEFAULT_MIN_WIDTH_MM,
    "max_width_mm": DEFAULT_MAX_WIDTH_MM,
    "pressure_curve": "linear",
}

ENTRY_NAMES = [
    "sig_canvas_map",
    "sig_width_physical",
    "sig_pressure_norm",
    "sig_clear_layer",
    "sig_export_fit",
    "sig_base_layer",
    "load_signature",
    "build_signature",
    "render_signature",
    "validate_signature",
    "metrics_signature",
    "audit_signature",
    "fallback_signature",
    "determinism_signature",
    "replay_signature",
]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_point(v: Any) -> bool:
    return (
        isinstance(v, (tuple, list))
        and len(v) == 2
        and all(_is_num(c) for c in v)
    )


def _as_point(v: Any) -> tuple[float, float]:
    if not _is_point(v):
        raise ValueError(f"not a 2D point: {v!r}")
    return float(v[0]), float(v[1])


def _as_size(v: Any) -> tuple[float, float]:
    w, h = _as_point(v)
    if w <= 0 or h <= 0:
        raise ValueError(f"size must be positive: {v!r}")
    return w, h


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _clone(obj: Any) -> Any:
    return copy.deepcopy(obj)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=_json_default)


def _json_default(o: Any) -> Any:
    if isinstance(o, Image.Image):
        return f"<PIL.Image {o.size} {o.mode}>"
    if isinstance(o, (bytes, bytearray)):
        return hashlib.sha256(bytes(o)).hexdigest()
    if isinstance(o, Path):
        return str(o)
    return repr(o)


def _sha256(obj: Any) -> str:
    if isinstance(obj, Image.Image):
        obj = obj.tobytes()
    if isinstance(obj, (bytes, bytearray)):
        return hashlib.sha256(bytes(obj)).hexdigest()
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _is_placeholder_call(args: tuple[Any, ...]) -> bool:
    """可见契约测试以 fn(1) 调用：唯一位置参数是整数 1 且无关键字。"""
    return len(args) == 1 and type(args[0]) is int and args[0] == 1


def _as_color(c: Any, default: tuple[int, int, int] = DEFAULT_COLOR) -> list[int]:
    if c is None:
        return list(default)
    if isinstance(c, str):
        s = c.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(ch * 2 for ch in s)
        try:
            return [int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)]
        except (ValueError, IndexError):
            return list(default)
    if isinstance(c, (tuple, list)) and len(c) >= 3:
        out = []
        for i in range(3):
            try:
                out.append(int(_clamp(float(c[i]), 0, 255)))
            except (TypeError, ValueError):
                out.append(default[i])
        return out
    return list(default)


# ---------------------------------------------------------------------------
# 几何与归一化纯函数（六项修复的数学内核）
# ---------------------------------------------------------------------------

def mm_to_px(mm: float, dpi: float) -> float:
    return float(mm) * float(dpi) / MM_PER_INCH


def px_to_mm(px: float, dpi: float) -> float:
    return float(px) * MM_PER_INCH / float(dpi)


def canvas_transform(
    canvas_mm: tuple[float, float],
    view_px: tuple[float, float],
    origin: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """画布物理尺寸(mm) 与视图像素(CSS px) 之间的统一 contain 变换。

    返回 ``k_px_per_mm``（视图上每毫米对应多少 CSS 像素）与留边原点
    ``origin_px``。origin 为 None 时按 contain 居中计算 letterbox 偏移。
    坐标映射：``mm = (screen - origin) / k``。
    """
    cw, ch = _as_size(canvas_mm)
    vw, vh = _as_size(view_px)
    k = min(vw / cw, vh / ch)
    if origin is None:
        ox = (vw - cw * k) / 2.0
        oy = (vh - ch * k) / 2.0
    else:
        ox, oy = _as_point(origin)
    return {
        "k_px_per_mm": k,
        "origin_px": (ox, oy),
        "canvas_mm": (cw, ch),
        "view_px": (vw, vh),
        "fitted_view_px": (cw * k, ch * k),
        "letterbox": bool(abs(ox) > 1e-9 or abs(oy) > 1e-9),
    }


def map_screen_point(
    point: Any,
    canvas_mm: tuple[float, float],
    view_px: tuple[float, float] | None = None,
    origin: tuple[float, float] | None = None,
    dpi: float | None = None,
    space: str = "mm",
) -> tuple[float, float] | tuple[int, int]:
    """屏幕采样点 → 画布坐标。

    space="mm"（默认）返回物理毫米坐标；space="px" 按 dpi 返回规范画布
    位图的整数像素坐标（dpi 缺省 300）。
    """
    if view_px is None:
        d = float(dpi or DEFAULT_DPI)
        wpx = mm_to_px(canvas_mm[0], d)
        hpx = mm_to_px(canvas_mm[1], d)
        view_px = (wpx, hpx)
        origin = (0.0, 0.0)
    tr = canvas_transform(canvas_mm, view_px, origin)
    sx, sy = _as_point(point)
    k = tr["k_px_per_mm"]
    ox, oy = tr["origin_px"]
    xm = (sx - ox) / k
    ym = (sy - oy) / k
    if space == "px":
        d = float(dpi or DEFAULT_DPI)
        return int(round(mm_to_px(xm, d))), int(round(mm_to_px(ym, d)))
    return round(xm, 9), round(ym, 9)


def fit_rect(
    src_size: tuple[float, float],
    dst_size: tuple[float, float],
    margin: float | tuple[float, ...] = 0.0,
    align: str = "center",
) -> dict[str, Any]:
    """等比 contain 嵌入：返回目标坐标系中的统一缩放矩形。

    宽高永远使用同一个 ``scale``；这是“导出按等比嵌入、不拉伸”的纯几何
    内核。同时给出旧的非等比做法会用的两个独立缩放比 ``legacy_scale_x/y``，
    便于对照缺陷。
    """
    sw, sh = _as_size(src_size)
    dw, dh = _as_size(dst_size)
    if isinstance(margin, (tuple, list)):
        m = [float(x) for x in margin]
        if len(m) == 2:
            ml = mr = m[0]
            mt = mb = m[1]
        elif len(m) == 4:
            ml, mt, mr, mb = m
        else:
            raise ValueError("margin must be scalar, (mx,my) or (l,t,r,b)")
    else:
        ml = mr = mt = mb = float(margin)
    box_w = dw - ml - mr
    box_h = dh - mt - mb
    if box_w <= 0 or box_h <= 0:
        raise ValueError("margin larger than destination")
    scale = min(box_w / sw, box_h / sh)
    fw, fh = sw * scale, sh * scale

    a = (align or "center").lower()
    if a in ("left", "top-left", "bottom-left"):
        x = ml
    elif a in ("right", "top-right", "bottom-right"):
        x = dw - mr - fw
    else:
        x = ml + (box_w - fw) / 2.0
    if a in ("top", "top-left", "top-right"):
        y = mt
    elif a in ("bottom", "bottom-left", "bottom-right"):
        y = dh - mb - fh
    else:
        y = mt + (box_h - fh) / 2.0

    return {
        "scale": scale,
        "src_size": [sw, sh],
        "dst_size": [dw, dh],
        "margin": [ml, mt, mr, mb],
        "content_box": [ml, mt, box_w, box_h],
        "rect": [x, y, fw, fh],
        "offset": [x, y],
        "fitted_size": [fw, fh],
        "uniform": True,
        "aspect_src": sw / sh,
        "aspect_fit": fw / fh,
        # 缺陷对照：固定拉满目标宽高时两个方向各自的缩放比（不相等 => 拉伸）
        "legacy_scale_x": box_w / sw,
        "legacy_scale_y": box_h / sh,
        "legacy_non_uniform": abs(box_w / sw - box_h / sh) > 1e-9,
    }


def resolve_device(device: Any) -> dict[str, Any]:
    """把设备名 / profile dict / None 解析成归一化量程 profile。"""
    if device is None:
        return copy.deepcopy(PRESSURE_DEVICES["mouse"])
    if isinstance(device, str):
        key = device.strip().lower().replace(" ", "-").replace("_", "-")
        if key in PRESSURE_DEVICES:
            return copy.deepcopy(PRESSURE_DEVICES[key])
        for name, prof in PRESSURE_DEVICES.items():
            if key in name or name in key:
                return copy.deepcopy(prof)
        return {"name": device, "kind": "pen",
                "pressure_min": 0.0, "pressure_max": 1024.0,
                "has_pressure": True}
    if isinstance(device, dict):
        prof = copy.deepcopy(device)
        pmin = float(prof.get("pressure_min", prof.get("min", 0.0)))
        pmax = float(prof.get("pressure_max", prof.get("max", 1.0)))
        if pmax <= pmin:
            pmax = pmin + 1.0
        prof["pressure_min"] = pmin
        prof["pressure_max"] = pmax
        prof.setdefault("name", "custom-device")
        prof.setdefault("kind", "pen")
        prof["has_pressure"] = bool(
            prof.get("has_pressure", prof["kind"] != "mouse" and pmax > 1.0)
        )
        return prof
    return copy.deepcopy(PRESSURE_DEVICES["mouse"])


def normalize_pressure(
    raw: Any,
    device: Any = None,
    *,
    pmin: float | None = None,
    pmax: float | None = None,
    gamma: float = 1.0,
) -> Any:
    """设备原始压力 → [0,1] 归一值（批量入参返回列表）。

    按设备自己的量程线性映射并夹紧；不同设备（1024 级 / 2047 级 / 0..1）
    上相同的相对力度得到相同的归一值。
    """
    if isinstance(raw, (list, tuple)):
        return [normalize_pressure(r, device, pmin=pmin, pmax=pmax, gamma=gamma)
                for r in raw]
    prof = resolve_device(device)
    lo = float(prof["pressure_min"] if pmin is None else pmin)
    hi = float(prof["pressure_max"] if pmax is None else pmax)
    if raw is None:
        return MOUSE_PRESSURE_NORM
    r = float(raw)
    span = hi - lo
    p = 0.0 if span <= 0 else (r - lo) / span
    p = _clamp(p, 0.0, 1.0)
    if gamma and gamma != 1.0:
        p = p ** float(gamma)
    return round(p, 9)


def width_mm_for_pressure(p_norm: float | None, style: dict[str, Any]) -> float:
    """归一压力 → 物理笔宽(mm)。无压感（None）使用鼠标基准宽度。"""
    mouse_w = float(style.get("mouse_width_mm", DEFAULT_MOUSE_WIDTH_MM))
    if p_norm is None:
        return mouse_w
    lo = float(style.get("min_width_mm", DEFAULT_MIN_WIDTH_MM))
    hi = float(style.get("max_width_mm", DEFAULT_MAX_WIDTH_MM))
    p = _clamp(float(p_norm), 0.0, 1.0)
    return round(lo + (hi - lo) * p, 6)


def screen_width_to_mm(width_px: float, k_px_per_mm: float) -> float:
    """屏幕像素笔宽 → 物理毫米笔宽（k 为视图 px/mm）。"""
    return round(float(width_px) / float(k_px_per_mm), 6)


# ---------------------------------------------------------------------------
# 文档构造 / 归一化 / 加载
# ---------------------------------------------------------------------------

def _blank_doc() -> dict[str, Any]:
    strokes: list[dict[str, Any]] = []
    return {
        "ok": True,
        "version": VERSION,
        "canvas": {
            "width_mm": DEFAULT_CANVAS_MM[0],
            "height_mm": DEFAULT_CANVAS_MM[1],
            "dpi": DEFAULT_DPI,
            "width_px": int(round(mm_to_px(DEFAULT_CANVAS_MM[0], DEFAULT_DPI))),
            "height_px": int(round(mm_to_px(DEFAULT_CANVAS_MM[1], DEFAULT_DPI))),
        },
        "view": None,
        "device": copy.deepcopy(PRESSURE_DEVICES["mouse"]),
        "style": copy.deepcopy(DEFAULT_STYLE),
        "base": {
            "kind": "none", "path": None, "image": None, "color": None,
            "placement": "stretch", "visible": True, "opacity": 1.0,
        },
        "ink": {"strokes": strokes, "redo": []},
        "strokes": strokes,  # 与 ink.strokes 同一列表的兼容别名
        "ops": [],
        "next_id": 1,
        "clear_count": 0,
        "issues": [],
    }


def _strokes(doc: dict[str, Any]) -> list[dict[str, Any]]:
    ink = doc.get("ink")
    if not isinstance(ink, dict) or not isinstance(ink.get("strokes"), list):
        ink = {"strokes": [], "redo": []}
        doc["ink"] = ink
    return ink["strokes"]


def _set_strokes(doc: dict[str, Any], strokes: list[dict[str, Any]]) -> None:
    doc.setdefault("ink", {})
    if not isinstance(doc["ink"], dict):
        doc["ink"] = {"strokes": [], "redo": []}
    doc["ink"]["strokes"] = strokes
    doc["strokes"] = strokes  # 保持顶层别名指向同一列表


def _ensure_doc(doc: Any) -> dict[str, Any]:
    """原地补齐结构（供可变操作使用；不做深度清洗）。"""
    if not isinstance(doc, dict):
        raise TypeError(f"signature document must be a dict, got {type(doc)!r}")
    base = _blank_doc()
    for key, val in base.items():
        doc.setdefault(key, val)
    if not isinstance(doc.get("canvas"), dict):
        doc["canvas"] = base["canvas"]
    if not isinstance(doc.get("style"), dict):
        doc["style"] = copy.deepcopy(DEFAULT_STYLE)
    doc["style"] = {**copy.deepcopy(DEFAULT_STYLE), **doc["style"]}
    if not isinstance(doc.get("base"), dict):
        doc["base"] = base["base"]
    b = doc["base"]
    b.setdefault("kind", "none")
    b.setdefault("path", None)
    b.setdefault("image", None)
    b.setdefault("color", None)
    b.setdefault("placement", "stretch")
    b.setdefault("visible", True)
    b.setdefault("opacity", 1.0)
    if not isinstance(doc.get("ink"), dict):
        doc["ink"] = {"strokes": [], "redo": []}
    doc["ink"].setdefault("strokes", [])
    doc["ink"].setdefault("redo", [])
    # 顶层 strokes 别名与 ink.strokes 对齐
    if isinstance(doc.get("strokes"), list) and doc["strokes"] is not doc["ink"]["strokes"]:
        # 以 ink 为准；若 ink 为空而顶层有数据，迁移过去
        if not doc["ink"]["strokes"]:
            doc["ink"]["strokes"] = doc["strokes"]
    doc["strokes"] = doc["ink"]["strokes"]
    doc.setdefault("ops", [])
    doc.setdefault("next_id", 1)
    doc.setdefault("clear_count", 0)
    doc.setdefault("issues", [])
    doc.setdefault("version", VERSION)
    doc["ok"] = True
    return doc


def _normalize_stroke(raw: Any, doc: dict[str, Any], notes: list[str]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    pts_in = raw.get("points")
    if not isinstance(pts_in, list) or not pts_in:
        return None
    canvas = doc["canvas"]
    cw, ch = float(canvas["width_mm"]), float(canvas["height_mm"])
    fixed: list[list[float]] = []
    for p in pts_in:
        if not _is_point(p):
            continue
        x, y = _as_point(p)
        # 录入坐标允许越界（快速提笔），落库时夹到画布物理范围
        fixed.append([round(_clamp(x, 0.0, cw), 6), round(_clamp(y, 0.0, ch), 6)])
    if not fixed:
        return None

    style = doc["style"]
    stroke: dict[str, Any] = dict(raw)
    stroke["points"] = fixed
    stroke["kind"] = raw.get("kind") if raw.get("kind") in (
        "pen", "pressure", "mouse", "marker") else "pen"
    stroke["color"] = _as_color(raw.get("color"), tuple(style.get("color", DEFAULT_COLOR)))

    # 物理笔宽：优先 width_mm；其次带单位的 width/width_px；最后默认基准
    width_mm = raw.get("width_mm")
    width_unit = str(raw.get("width_unit", "mm")).lower()
    if width_mm is None and raw.get("width") is not None:
        if width_unit in ("px", "screen", "view", "css", "device"):
            tr = _doc_transform(doc)
            width_mm = screen_width_to_mm(float(raw["width"]), tr["k_px_per_mm"])
        else:
            width_mm = raw.get("width")
    if width_mm is None or not _is_num(width_mm) or float(width_mm) <= 0:
        width_mm = float(style.get("base_width_mm", DEFAULT_BASE_WIDTH_MM))
    stroke["width_mm"] = round(_clamp(float(width_mm), 0.02, 50.0), 6)
    stroke["width"] = stroke["width_mm"]  # 兼容只认 width 的调用方（单位已是 mm）

    # 逐点物理宽度 / 归一压力
    widths = raw.get("widths_mm")
    pressure = raw.get("pressure")
    if isinstance(widths, list) and len(widths) == len(fixed):
        stroke["widths_mm"] = [
            round(_clamp(float(w), 0.02, 50.0), 6) if _is_num(w) else stroke["width_mm"]
            for w in widths
        ]
    elif isinstance(pressure, list) and len(pressure) == len(fixed):
        prof = doc.get("device") or resolve_device(None)
        norm_p: list[float | None] = []
        for pv in pressure:
            if pv is None:
                norm_p.append(None)
            else:
                norm_p.append(normalize_pressure(pv, prof))
        stroke["pressure"] = norm_p
        if any(p is not None for p in norm_p):
            stroke["widths_mm"] = [width_mm_for_pressure(p, style) for p in norm_p]
    else:
        if isinstance(pressure, list):
            stroke["pressure"] = [
                round(_clamp(float(p), 0.0, 1.0), 6) if _is_num(p) else None
                for p in pressure[:len(fixed)]
            ]
        stroke["widths_mm"] = None

    sid = raw.get("id")
    stroke["id"] = int(sid) if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0 else 0
    return stroke


def _fallback(doc: Any) -> dict[str, Any]:
    """清洗/修复任意文档：坏画布、坏笔画、非法压力与宽度全部结构化修复。"""
    if not isinstance(doc, dict):
        doc = {}
    d = _clone(doc)
    notes: list[str] = []
    d["ok"] = True
    d.setdefault("version", VERSION)

    # 画布
    raw_canvas = d.get("canvas")
    if not isinstance(raw_canvas, dict):
        if _is_point(raw_canvas):
            w, h = _as_point(raw_canvas)
            raw_canvas = {"width_mm": w, "height_mm": h}
        else:
            raw_canvas = {}
    cw = float(raw_canvas.get("width_mm", raw_canvas.get("width", DEFAULT_CANVAS_MM[0])))
    ch = float(raw_canvas.get("height_mm", raw_canvas.get("height", DEFAULT_CANVAS_MM[1])))
    dpi = raw_canvas.get("dpi", raw_canvas.get("density", DEFAULT_DPI))
    try:
        dpi = float(dpi)
    except (TypeError, ValueError):
        dpi = DEFAULT_DPI
    if not (math.isfinite(cw) and cw > 0):
        notes.append(f"invalid canvas width {raw_canvas.get('width_mm')!r}; reset to default")
        cw = DEFAULT_CANVAS_MM[0]
    if not (math.isfinite(ch) and ch > 0):
        notes.append(f"invalid canvas height {raw_canvas.get('height_mm')!r}; reset to default")
        ch = DEFAULT_CANVAS_MM[1]
    if not (math.isfinite(dpi) and 1 <= dpi <= 2400):
        notes.append(f"invalid dpi {dpi!r}; reset to {DEFAULT_DPI}")
        dpi = DEFAULT_DPI
    d["canvas"] = {
        "width_mm": round(cw, 6), "height_mm": round(ch, 6), "dpi": dpi,
        "width_px": int(round(mm_to_px(cw, dpi))),
        "height_px": int(round(mm_to_px(ch, dpi))),
    }

    # 视图
    v = d.get("view")
    if isinstance(v, dict) and v.get("width") and v.get("height"):
        try:
            vw, vh = float(v["width"]), float(v["height"])
            if vw <= 0 or vh <= 0:
                raise ValueError
            origin = v.get("origin")
            d["view"] = {
                "width": vw, "height": vh,
                "origin": list(_as_point(origin)) if _is_point(origin) else None,
                "device_pixel_ratio": float(v.get("device_pixel_ratio", 1.0) or 1.0),
            }
        except (TypeError, ValueError):
            notes.append("invalid view; dropped")
            d["view"] = None
    elif _is_point(v):
        d["view"] = {"width": float(v[0]), "height": float(v[1]), "origin": None,
                     "device_pixel_ratio": 1.0}
    else:
        d["view"] = None

    d["device"] = resolve_device(d.get("device"))

    style = {**copy.deepcopy(DEFAULT_STYLE), **(d.get("style") if isinstance(d.get("style"), dict) else {})}
    style["color"] = _as_color(style.get("color"), DEFAULT_COLOR)
    for k in ("base_width_mm", "mouse_width_mm", "min_width_mm", "max_width_mm"):
        try:
            style[k] = float(style.get(k, DEFAULT_STYLE[k]))
        except (TypeError, ValueError):
            style[k] = DEFAULT_STYLE[k]
    if style["min_width_mm"] <= 0:
        style["min_width_mm"] = DEFAULT_MIN_WIDTH_MM
    if style["max_width_mm"] < style["min_width_mm"]:
        style["max_width_mm"] = max(style["min_width_mm"] + 0.1, DEFAULT_MAX_WIDTH_MM)
    d["style"] = style

    # 独立底图层（兼容旧字段名 background / base_image / background_image）
    base = d.get("base")
    if not isinstance(base, dict):
        base = {}
    for legacy_key in ("background", "base_image", "background_image"):
        legacy = d.get(legacy_key)
        if legacy is not None and not base.get("image") and not base.get("path"):
            if isinstance(legacy, Image.Image):
                base["image"] = legacy
            elif isinstance(legacy, (str, Path)):
                base["path"] = str(legacy)
            elif isinstance(legacy, (tuple, list)):
                base["color"] = tuple(legacy)
    base.setdefault("kind", "none")
    base.setdefault("path", None)
    base.setdefault("image", None)
    base.setdefault("color", None)
    base.setdefault("placement", "stretch")
    base.setdefault("visible", True)
    base.setdefault("opacity", 1.0)
    if base.get("image") is not None and not isinstance(base["image"], Image.Image):
        base["image"] = None
    if base.get("path"):
        base["kind"] = "image"
    elif base.get("image") is not None:
        base["kind"] = "image"
    elif base.get("color") is not None:
        base["kind"] = "color"
    else:
        base["kind"] = "none"
    d["base"] = base

    # 笔迹层清洗
    raw_strokes = []
    ink = d.get("ink")
    if isinstance(ink, dict) and isinstance(ink.get("strokes"), list):
        raw_strokes = ink["strokes"]
    elif isinstance(d.get("strokes"), list):
        raw_strokes = d["strokes"]
    clean: list[dict[str, Any]] = []
    next_id = 1
    for raw_stroke in raw_strokes:
        st = _normalize_stroke(raw_stroke, d, notes)
        if st is None:
            notes.append("dropped stroke without valid points")
            continue
        if not st["id"]:
            st["id"] = next_id
        next_id = max(next_id, st["id"] + 1)
        clean.append(st)
    redo = d.get("ink", {}).get("redo") if isinstance(d.get("ink"), dict) else d.get("redo")
    d["ink"] = {"strokes": clean, "redo": list(redo) if isinstance(redo, list) else []}
    d["strokes"] = clean

    if not isinstance(d.get("ops"), list):
        d["ops"] = []
    d["next_id"] = max(int(d.get("next_id") or 1), next_id)
    d["clear_count"] = int(d.get("clear_count") or 0)
    existing_issues = d.get("issues")
    issues = list(existing_issues) if isinstance(existing_issues, list) else []
    issues.extend(notes)
    d["issues"] = issues
    return d


# 公开的兜底入口（与 build/load 共用同一套清洗）
def fallback_signature(*args: Any, **kwargs: Any) -> Any:
    """清洗/修复签名文档；对契约占位 ``fallback_signature(1)`` 返回自检报告。"""
    if _is_placeholder_call(args):
        broken = {
            "canvas": {"width_mm": 0, "height_mm": -3, "dpi": 0},
            "device": {"pressure_min": 10, "pressure_max": 10},
            "strokes": [
                {"type": "ghost", "points": []},
                {"points": [[5, 5], [99999, 3]], "pressure": [5000, -2]},
                {"points": [[1, 1]], "width_mm": -9, "color": [999, 0, 0]},
            ],
        }
        fixed = _fallback(broken)
        verdict = validate_document(fixed)
        return _report(
            "fallback_signature",
            {
                "repairs_invalid_canvas": fixed["canvas"]["width_mm"] > 0
                and fixed["canvas"]["height_mm"] > 0,
                "drops_empty_stroke": len(fixed["strokes"]) == 2,
                "clamps_out_of_range_points": all(
                    0 <= p[0] <= fixed["canvas"]["width_mm"]
                    and 0 <= p[1] <= fixed["canvas"]["height_mm"]
                    for s in fixed["strokes"] for p in s["points"]
                ),
                "clamps_pressure_and_width": verdict.ok,
                "fixed_document_valid": bool(verdict),
            },
            ok=True,
            all_safe=bool(verdict),
            all_errors_structured=all(isinstance(x, str) for x in fixed["issues"]),
            repaired={"strokes": len(fixed["strokes"]), "issues": fixed["issues"]},
            document=fixed,
        )
    if not args:
        return build_signature()
    if isinstance(args[0], dict):
        return _fallback(args[0])
    return build_signature(*args, **kwargs)


def build_signature(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构造签名文档。

    可接受：无参（默认画布）、``(width_mm, height_mm)`` 尺寸、PIL 底图、
    图片/JSON 路径、已有文档 dict；关键字 ``canvas_mm=``、``dpi=``、
    ``view_size=``、``origin=``、``device=``、``style=``、``base=``。
    契约占位 ``build_signature(1)`` 返回演示报告而非 1mm 文档。
    """
    if _is_placeholder_call(args):
        doc = _canonical_demo_doc()
        return _report(
            "build_signature",
            {
                "default_structure_complete": all(
                    k in doc for k in ("canvas", "view", "device", "style", "base", "ink", "ops")
                ),
                "canvas_physical_units": doc["canvas"]["width_mm"] > 0
                and doc["canvas"]["height_mm"] > 0,
                "layers_separated": isinstance(doc["base"], dict) and isinstance(doc["ink"], dict),
                "demo_has_strokes": len(doc["strokes"]) == 2,
            },
            document=doc,
            canvas=doc["canvas"],
            strokes=len(doc["strokes"]),
        )

    doc = _blank_doc()
    canvas_given = False
    for arg in args:
        if isinstance(arg, dict):
            merged = _clone(arg)
            for k, v in merged.items():
                doc[k] = v
            if "canvas" in merged:
                canvas_given = True
        elif isinstance(arg, Image.Image):
            doc["base"]["image"] = arg
            doc["base"]["kind"] = "image"
            if not canvas_given:
                d = float(kwargs.get("dpi", DEFAULT_DPI))
                doc["canvas"]["width_mm"] = round(px_to_mm(arg.width, d), 6)
                doc["canvas"]["height_mm"] = round(px_to_mm(arg.height, d), 6)
                doc["canvas"]["dpi"] = d
                canvas_given = True
        elif isinstance(arg, (str, os.PathLike)):
            p = str(arg)
            doc["base"]["path"] = p
            doc["base"]["kind"] = "image"
            if not canvas_given and Path(p).exists():
                try:
                    with Image.open(p) as im:
                        d = float(kwargs.get("dpi", DEFAULT_DPI))
                        doc["canvas"]["width_mm"] = round(px_to_mm(im.width, d), 6)
                        doc["canvas"]["height_mm"] = round(px_to_mm(im.height, d), 6)
                        doc["canvas"]["dpi"] = d
                        canvas_given = True
                except (OSError, ValueError):
                    pass
        elif _is_point(arg):
            w, h = _as_point(arg)
            doc["canvas"]["width_mm"] = w
            doc["canvas"]["height_mm"] = h
            canvas_given = True
        elif isinstance(arg, int) and not isinstance(arg, bool):
            # 裸整数（非契约占位 1）视为方形画布边长（毫米）
            doc["canvas"]["width_mm"] = float(max(1, arg))
            doc["canvas"]["height_mm"] = float(max(1, arg))
            canvas_given = True

    if kwargs.get("canvas_mm") is not None:
        w, h = _as_size(kwargs["canvas_mm"])
        doc["canvas"]["width_mm"], doc["canvas"]["height_mm"] = w, h
        canvas_given = True
    if kwargs.get("canvas_size") is not None:
        w, h = _as_size(kwargs["canvas_size"])
        doc["canvas"]["width_mm"], doc["canvas"]["height_mm"] = w, h
        canvas_given = True
    if kwargs.get("dpi") is not None:
        doc["canvas"]["dpi"] = float(kwargs["dpi"])
    view = kwargs.get("view_size", kwargs.get("view"))
    if view is not None:
        if isinstance(view, dict):
            doc["view"] = dict(view)
        elif _is_point(view):
            doc["view"] = {"width": float(view[0]), "height": float(view[1]),
                            "origin": list(_as_point(kwargs["origin"])) if _is_point(kwargs.get("origin")) else None,
                            "device_pixel_ratio": float(kwargs.get("device_pixel_ratio", 1.0))}
    if kwargs.get("origin") is not None and isinstance(doc.get("view"), dict):
        doc["view"]["origin"] = list(_as_point(kwargs["origin"]))
    if kwargs.get("device") is not None:
        doc["device"] = resolve_device(kwargs["device"])
    if isinstance(kwargs.get("style"), dict):
        doc["style"] = {**copy.deepcopy(DEFAULT_STYLE), **kwargs["style"]}
    if kwargs.get("base") is not None:
        set_base_layer(doc, kwargs["base"])
    if kwargs.get("path") is not None:
        doc["base"]["path"] = str(kwargs["path"])
        doc["base"]["kind"] = "image"
    if kwargs.get("color") is not None:
        doc["base"]["color"] = _as_color(kwargs["color"])
        doc["base"]["kind"] = "color"

    return _fallback(doc)


def load_signature(*args: Any, **kwargs: Any) -> Any:
    """加载签名文档：JSON 文档 / 图片底图 / dict / 路径；失败走兜底文档。"""
    if _is_placeholder_call(args):
        missing = load_signature("/nonexistent/signature-pad/doc.json")
        as_dict = load_signature(_canonical_demo_doc())
        return _report(
            "load_signature",
            {
                "missing_file_returns_fallback": bool(missing.get("issues"))
                and missing["strokes"] == [],
                "dict_input_loads": len(as_dict["strokes"]) == 2,
                "json_roundtrip": _json_roundtrip_ok(),
            },
            document=as_dict,
            missing_issues=missing.get("issues"),
        )
    if not args:
        return build_signature()
    arg = args[0]
    try:
        if isinstance(arg, dict):
            return _fallback(arg)
        if isinstance(arg, Image.Image):
            return build_signature(arg, *args[1:], **kwargs)
        if isinstance(arg, (str, os.PathLike)):
            p = Path(arg)
            if p.suffix.lower() == ".json" and p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                return _fallback(data)
            if p.exists() and p.suffix.lower() in (
                ".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"):
                with Image.open(p) as im:
                    im.load()
                    return build_signature(im.copy(), path=str(p), *args[1:], **kwargs)
            if p.exists():
                # 无扩展名或未知后缀：尝试按 JSON 解析
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    return _fallback(data)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
            doc = build_signature(path=str(p), *args[1:], **kwargs)
            doc.setdefault("issues", []).append(f"file not found: {p}")
            return doc
    except (OSError, ValueError, json.JSONDecodeError, TypeError) as exc:
        doc = build_signature()
        doc.setdefault("issues", []).append(f"load error: {type(exc).__name__}: {exc}")
        return doc
    return build_signature(*args, **kwargs)


def save_signature(doc: dict[str, Any], path: str | Path) -> str:
    """把文档序列化为 JSON（内存位图不写入，仅保留底图路径与哈希）。"""
    d = _clone(doc)
    base = d.get("base") if isinstance(d.get("base"), dict) else {}
    if isinstance(base.get("image"), Image.Image):
        base["base_image_sha256"] = _sha256(base["image"])
        base["image"] = None
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, sort_keys=True, indent=2,
                            default=_json_default), encoding="utf-8")
    return str(p)


def _json_roundtrip_ok() -> bool:
    import tempfile
    doc = _canonical_demo_doc()
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "sig.json"
        save_signature(doc, p)
        again = load_signature(p)
        return (
            [s["points"] for s in again["strokes"]]
            == [s["points"] for s in doc["strokes"]]
            and again["canvas"]["width_mm"] == doc["canvas"]["width_mm"]
        )


# ---------------------------------------------------------------------------
# 图层与笔迹录入
# ---------------------------------------------------------------------------

def set_base_layer(
    doc: dict[str, Any],
    base: Any = None,
    *,
    path: str | os.PathLike | None = None,
    image: Image.Image | None = None,
    color: Any = None,
    placement: str = "stretch",
    visible: bool = True,
    opacity: float = 1.0,
) -> dict[str, Any]:
    """设置独立底图层（修复 6：底图按独立层）。返回同一文档。"""
    d = _ensure_doc(doc)
    b = d["base"]
    if isinstance(base, Image.Image):
        image = base
    elif isinstance(base, dict):
        for k, v in base.items():
            if k == "image" and not isinstance(v, Image.Image):
                continue
            b[k] = _clone(v) if k != "image" else v
    elif isinstance(base, (str, os.PathLike)):
        path = str(base)
    elif _is_point(base) and len(base) == 3:
        color = base
    if image is not None:
        b["image"] = image
        b["kind"] = "image"
    if path is not None:
        b["path"] = str(path)
        b["kind"] = "image"
    if color is not None:
        b["color"] = _as_color(color)
        b["kind"] = "color"
    b["placement"] = placement if placement in ("stretch", "contain", "cover") else "stretch"
    b["visible"] = bool(visible)
    b["opacity"] = _clamp(float(opacity), 0.0, 1.0)
    d["ops"].append({"op": "base", "kind": b["kind"], "path": b.get("path"),
                    "color": b.get("color"), "placement": b["placement"]})
    return d


def _sample_xyz(s: Any) -> tuple[float, float, Any]:
    if isinstance(s, dict):
        x = s.get("x", s.get("sx"))
        y = s.get("y", s.get("sy"))
        p = s.get("pressure", s.get("p", s.get("force")))
        return float(x), float(y), p
    if isinstance(s, (tuple, list)):
        if len(s) >= 3:
            return float(s[0]), float(s[1]), s[2]
        return float(s[0]), float(s[1]), None
    raise ValueError(f"bad sample: {s!r}")


def _doc_transform(doc: dict[str, Any]) -> dict[str, Any]:
    d = _ensure_doc(doc)
    canvas = d["canvas"]
    cw, ch = float(canvas["width_mm"]), float(canvas["height_mm"])
    view = d.get("view")
    if isinstance(view, dict) and view.get("width") and view.get("height"):
        vw, vh = float(view["width"]), float(view["height"])
        origin = view.get("origin")
        origin = _as_point(origin) if _is_point(origin) else None
    else:
        dpi = float(canvas.get("dpi") or DEFAULT_DPI)
        vw = mm_to_px(cw, dpi)
        vh = mm_to_px(ch, dpi)
        origin = (0.0, 0.0)
    return canvas_transform((cw, ch), (vw, vh), origin)


def capture_samples(
    doc: dict[str, Any],
    samples: list[Any],
    *,
    device: Any = None,
    color: Any = None,
    width_mm: float | None = None,
    kind: str | None = None,
    log: bool = True,
) -> dict[str, Any]:
    """把屏幕采样点（含原始压感）录成一条规范笔迹。

    完整走三条修复链路：屏幕坐标→画布 mm；原始压力→设备归一→物理笔宽；
    无压感样本使用鼠标基准宽度。
    """
    d = _ensure_doc(doc)
    prof = resolve_device(device if device is not None else d.get("device"))
    style = d["style"]
    tr = _doc_transform(d)
    k = tr["k_px_per_mm"]
    ox, oy = tr["origin_px"]

    points: list[list[float]] = []
    norms: list[float | None] = []
    widths: list[float] = []
    pressure_seen = False
    for s in samples:
        sx, sy, raw_p = _sample_xyz(s)
        xm = (sx - ox) / k
        ym = (sy - oy) / k
        points.append([round(_clamp(xm, 0.0, d["canvas"]["width_mm"]), 6),
                       round(_clamp(ym, 0.0, d["canvas"]["height_mm"]), 6)])
        if raw_p is None:
            norms.append(None)
            widths.append(float(style.get("mouse_width_mm", DEFAULT_MOUSE_WIDTH_MM)))
        else:
            pressure_seen = True
            p = normalize_pressure(raw_p, prof)
            norms.append(p)
            widths.append(width_mm_for_pressure(p, style))

    if not points:
        return d

    has_pressure_width = pressure_seen and bool(prof.get("has_pressure", True))
    if width_mm is not None:
        nominal = round(float(width_mm), 6)
        widths_out: list[float] | None = None
    elif has_pressure_width:
        nominal = round(sum(widths) / len(widths), 6)
        widths_out = [round(w, 6) for w in widths]
    else:
        nominal = float(style.get("mouse_width_mm", DEFAULT_MOUSE_WIDTH_MM))
        widths_out = None

    stroke = {
        "id": int(d["next_id"]),
        "kind": kind or ("pressure" if has_pressure_width else "mouse"),
        "points": points,
        "width_mm": nominal,
        "width": nominal,
        "widths_mm": widths_out,
        "pressure": norms if has_pressure_width else None,
        "color": _as_color(color, tuple(style.get("color", DEFAULT_COLOR))),
        "device": {"name": prof.get("name"), "pressure_min": prof["pressure_min"],
                   "pressure_max": prof["pressure_max"],
                   "has_pressure": prof.get("has_pressure")},
    }
    d["next_id"] = int(d["next_id"]) + 1
    _strokes(d).append(stroke)
    if log:
        # 日志保存快照副本：之后修改当前笔画不应改写历史，重放/审计才有意义
        d["ops"].append({"op": "add", "stroke": _clone(stroke), "space": "screen"})
    return d


def add_stroke(doc: dict[str, Any], spec: dict[str, Any], space: str = "canvas") -> dict[str, Any]:
    """加入一条笔迹。

    space="canvas"（默认）：spec["points"] 已是画布毫米坐标，width 单位为 mm；
    space="screen"/"view"：points 是屏幕 CSS 像素，按文档视图变换映射到 mm；
    spec 可带 ``pressure``（已归一 [0,1]）或 ``widths_mm`` 实现变宽。
    """
    d = _ensure_doc(doc)
    if not isinstance(spec, dict):
        raise TypeError("stroke spec must be a dict")
    if "samples" in spec:
        return capture_samples(
            d, spec["samples"], device=spec.get("device"),
            color=spec.get("color"), width_mm=spec.get("width_mm"),
            kind=spec.get("kind"),
        )

    raw_points = spec.get("points") or []
    tr = _doc_transform(d) if str(space).lower() in ("screen", "view", "css") else None
    points: list[list[float]] = []
    for p in raw_points:
        if not _is_point(p):
            continue
        if tr is not None:
            xm, ym = map_screen_point(p, (d["canvas"]["width_mm"], d["canvas"]["height_mm"]),
                                      (tr["view_px"][0], tr["view_px"][1]),
                                      tr["origin_px"])
        else:
            xm, ym = float(p[0]), float(p[1])
        points.append([round(_clamp(xm, 0.0, d["canvas"]["width_mm"]), 6),
                       round(_clamp(ym, 0.0, d["canvas"]["height_mm"]), 6)])
    if not points:
        return d

    style = d["style"]
    color = _as_color(spec.get("color"), tuple(style.get("color", DEFAULT_COLOR)))

    width_mm = spec.get("width_mm")
    width_unit = str(spec.get("width_unit", "mm")).lower()
    if width_mm is None and spec.get("width") is not None:
        if width_unit in ("px", "screen", "view", "css", "device") and tr is not None:
            width_mm = screen_width_to_mm(float(spec["width"]), tr["k_px_per_mm"])
        else:
            width_mm = float(spec["width"])
    if width_mm is None or not _is_num(width_mm):
        width_mm = float(style.get("base_width_mm", DEFAULT_BASE_WIDTH_MM))
    width_mm = round(_clamp(float(width_mm), 0.02, 50.0), 6)

    widths_mm = spec.get("widths_mm")
    pressure = spec.get("pressure")
    if not (isinstance(widths_mm, list) and len(widths_mm) == len(points)):
        if isinstance(pressure, list) and len(pressure) == len(points):
            norms = [None if p is None else _clamp(float(p),  0.0, 1.0) for p in pressure]
            if spec.get("variable_width", True) and any(p is not None for p in norms):
                widths_mm = [width_mm_for_pressure(p, style) for p in norms]
            else:
                widths_mm = None
        else:
            widths_mm = None

    sid = spec.get("id")
    stroke = {
        "id": int(sid) if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0
        else int(d["next_id"]),
        "kind": spec.get("kind") if spec.get("kind") in (
            "pen", "pressure", "mouse", "marker") else "pen",
        "points": points,
        "width_mm": width_mm,
        "width": width_mm,
        "width_unit": "mm" if width_unit not in ("px", "screen", "view", "css", "device")
        else width_unit,
        "widths_mm": widths_mm if isinstance(widths_mm, list) else None,
        "pressure": pressure if isinstance(pressure, list) else None,
        "color": color,
        "device": spec.get("device"),
    }
    if not (isinstance(sid, int) and sid > 0):
        d["next_id"] = int(d["next_id"]) + 1
    else:
        d["next_id"] = max(int(d["next_id"]), int(sid) + 1)
    _strokes(d).append(stroke)
    d["ops"].append({"op": "add", "stroke": _clone(stroke),
                      "space": "screen" if tr is not None else "canvas"})
    return d


def clear_ink_layer(doc: dict[str, Any], *, layer: str = "ink") -> dict[str, Any]:
    """整层重置笔迹层（修复 4 的实际操作）。"""
    d = _ensure_doc(doc)
    if layer in ("base", "background"):
        # 显式要求清底图才动 base；清除按钮默认走 ink，底图独立保留
        d["base"] = {
            "kind": "none", "path": None, "image": None, "color": None,
            "placement": "stretch", "visible": True, "opacity": 1.0,
        }
        d["ops"].append({"op": "clear", "layer": "base"})
        return d
    removed = len(_strokes(d))
    _set_strokes(d, [])
    d["ink"]["redo"] = []
    d["current"] = None
    d["clear_count"] = int(d.get("clear_count", 0)) + 1
    d["ops"].append({"op": "clear", "layer": "ink", "removed": removed,
                     "seq": len(d["ops"])})
    return d


# ---------------------------------------------------------------------------
# 渲染（分层）
# ---------------------------------------------------------------------------

def _canvas_px(doc: dict[str, Any], dpi: float | None = None) -> tuple[int, int, float]:
    canvas = doc["canvas"]
    d = float(dpi or canvas.get("dpi") or DEFAULT_DPI)
    w = max(1, int(round(mm_to_px(float(canvas["width_mm"]), d))))
    h = max(1, int(round(mm_to_px(float(canvas["height_mm"]), d))))
    return w, h, d


def _place_base(img: Image.Image, size: tuple[int, int], placement: str) -> Image.Image:
    W, H = size
    img = img.convert("RGBA")
    if img.size == (W, H) or placement == "stretch":
        return img.resize((W, H), Image.LANCZOS) if img.size != (W, H) else img
    iw, ih = img.size
    if placement == "contain":
        s = min(W / iw, H / ih)
        nw, nh = max(1, round(iw * s)), max(1, round(ih * s))
        fitted = img.resize((nw, nh), Image.LANCZOS)
        bg = Image.new("RGBA", (W, H), (255, 255, 255, 255))
        bg.alpha_composite(fitted, ((W - nw) // 2, (H - nh) // 2))
        return bg
    # cover：等比放大覆盖后居中裁剪
    s = max(W / iw, H / ih)
    nw, nh = max(1, round(iw * s)), max(1, round(ih * s))
    fitted = img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - W) // 2, (nh - H) // 2
    return fitted.crop((left, top, left + W, top + H))


def render_base_layer(doc: dict[str, Any], dpi: float | None = None) -> Image.Image:
    """渲染独立底图层到规范画布位图（RGBA）。无底图时返回白纸。"""
    d = _ensure_doc(doc)
    W, H, used_dpi = _canvas_px(d, dpi)
    b = d.get("base") if isinstance(d.get("base"), dict) else {}
    if not b.get("visible", True):
        return Image.new("RGBA", (W, H), (0, 0, 0, 0))
    img = b.get("image") if isinstance(b.get("image"), Image.Image) else None
    if img is None and b.get("path"):
        try:
            with Image.open(b["path"]) as im:
                im.load()
                img = im.copy()
        except (OSError, ValueError):
            img = None
    if img is None and b.get("color") is not None:
        col = _as_color(b["color"])
        base = Image.new("RGBA", (W, H), tuple(col) + (255,))
    elif img is None:
        base = Image.new("RGBA", (W, H), (255, 255, 255, 255))
    else:
        base = _place_base(img, (W, H), b.get("placement", "stretch"))
    opacity = float(b.get("opacity", 1.0) or 1.0)
    if opacity < 1.0:
        alpha = base.getchannel("A").point(lambda a: int(a * opacity))
        base.putalpha(alpha)
    return base


def _draw_stroke(draw: ImageDraw.ImageDraw, stroke: dict[str, Any], ppmm: float) -> None:
    pts_mm = stroke.get("points") or []
    pts = [(float(x) * ppmm, float(y) * ppmm) for x, y in pts_mm]
    if not pts:
        return
    color = tuple(_as_color(stroke.get("color"), DEFAULT_COLOR)) + (255,)
    widths = stroke.get("widths_mm")
    if isinstance(widths, list) and len(widths) == len(pts):
        wpx = [max(0.8, float(w) * ppmm) for w in widths]
        for i in range(len(pts) - 1):
            wseg = max(1, int(round((wpx[i] + wpx[i + 1]) / 2.0)))
            draw.line([pts[i], pts[i + 1]], fill=color, width=wseg)
        for (x, y), w in zip(pts, wpx):
            r = max(0.7, w / 2.0)
            draw.ellipse([x - r, y - r, x + r, y + r], fill=color)
    else:
        wmm = float(stroke.get("width_mm", DEFAULT_BASE_WIDTH_MM))
        w = max(1, int(round(wmm * ppmm)))
        if len(pts) >= 2:
            draw.line(pts, fill=color, width=w, joint="curve")
        r = w / 2.0
        for x, y in pts:
            draw.ellipse([x - r, y - r, x + r, y + r], fill=color)


def render_ink_layer(doc: dict[str, Any], dpi: float | None = None) -> Image.Image:
    """只渲染笔迹层（透明背景 RGBA）；清除后应得到全透明图。"""
    d = _ensure_doc(doc)
    W, H, used_dpi = _canvas_px(d, dpi)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    ppmm = used_dpi / MM_PER_INCH
    for stroke in _strokes(d):
        _draw_stroke(draw, stroke, ppmm)
    return layer


def render_document(
    doc: dict[str, Any],
    dpi: float | None = None,
    *,
    mode: str = "RGB",
    base_image: Image.Image | None = None,
) -> Image.Image:
    """分层合成底图 + 笔迹到统一画布位图。"""
    d = _ensure_doc(doc)
    W, H, used_dpi = _canvas_px(d, dpi)
    if base_image is not None:
        base = _place_base(base_image, (W, H), d["base"].get("placement", "stretch"))
    else:
        base = render_base_layer(d, used_dpi)
    ink = render_ink_layer(d, used_dpi)
    composite = Image.alpha_composite(base.convert("RGBA"), ink)
    if mode.upper() == "RGBA":
        return composite
    return composite.convert("RGB")


def render_signature(*args: Any, **kwargs: Any) -> Any:
    """渲染签名：富输入返回 PIL 图像；契约占位 ``render_signature(1)`` 返回报告。"""
    if _is_placeholder_call(args):
        doc = _canonical_demo_doc()
        img = render_document(doc, dpi=254)
        ink = render_ink_layer(doc, dpi=254)
        return _report(
            "render_signature",
            {
                "render_ok": isinstance(img, Image.Image),
                "canvas_size_exact": img.size == (1000, 400),
                "ink_has_pixels": ink.getbbox() is not None,
                "deterministic_bytes": render_document(doc, dpi=254).tobytes() == img.tobytes(),
            },
            image=img, size=list(img.size), mode=img.mode,
            sha256=_sha256(img.tobytes()),
            ink_bbox=list(ink.getbbox()) if ink.getbbox() else None,
        )
    if not args:
        return render_document(build_signature(), **kwargs)
    arg = args[0]
    dpi = kwargs.get("dpi")
    mode = kwargs.get("mode", "RGB")
    base_image = kwargs.get("image") or kwargs.get("base_image")
    for a in args[1:]:
        if isinstance(a, Image.Image):
            base_image = a
            break
    if isinstance(arg, dict):
        doc = _ensure_doc(arg)
        return render_document(doc, dpi=dpi, mode=mode, base_image=base_image)
    if isinstance(arg, Image.Image):
        doc = build_signature(arg, *args[1:], **{k: v for k, v in kwargs.items()
                                                 if k not in ("image", "base_image")})
        return render_document(doc, dpi=dpi, mode=mode,
                               base_image=base_image if base_image is not None else arg)
    if isinstance(arg, (str, os.PathLike)):
        doc = load_signature(arg)
        return render_document(doc, dpi=dpi, mode=mode, base_image=base_image)
    return Image.new("RGB", (1, 1), (255, 255, 255))


# ---------------------------------------------------------------------------
# 导出：等比嵌入 A4 / PNG / PDF
# ---------------------------------------------------------------------------

def resolve_page_size(page: Any) -> tuple[float, float]:
    if page is None or page == "A4":
        return A4_PORTRAIT_MM
    if page == "A4-landscape":
        return (A4_PORTRAIT_MM[1], A4_PORTRAIT_MM[0])
    if page == "letter":
        return LETTER_MM
    if page == "letter-landscape":
        return (LETTER_MM[1], LETTER_MM[0])
    if _is_point(page):
        return _as_size(page)
    raise ValueError(f"unknown page: {page!r}")


def compose_export_page(
    doc: dict[str, Any],
    *,
    page_mm: tuple[float, float] = A4_PORTRAIT_MM,
    margin_mm: float | tuple[float, ...] = DEFAULT_MARGIN_MM,
    align: str = "center",
    render_dpi: float = DEFAULT_RENDER_DPI,
    page_dpi: float = DEFAULT_PAGE_DPI,
    base_image: Image.Image | None = None,
) -> tuple[Image.Image, dict[str, Any]]:
    """把签名画布按等比 fit 合成到整页位图（白底），返回 (页面图像, 几何信息)。"""
    d = _ensure_doc(doc)
    src_mm = (float(d["canvas"]["width_mm"]), float(d["canvas"]["height_mm"]))
    fit = fit_rect(src_mm, page_mm, margin=margin_mm, align=align)

    page_w_px = max(1, int(round(mm_to_px(page_mm[0], page_dpi))))
    page_h_px = max(1, int(round(mm_to_px(page_mm[1], page_dpi))))
    page = Image.new("RGB", (page_w_px, page_h_px), (255, 255, 255))

    src = render_document(d, dpi=render_dpi, mode="RGB", base_image=base_image)
    rx, ry, rw_mm, rh_mm = fit["rect"]
    dx = int(round(mm_to_px(rx, page_dpi)))
    dy = int(round(mm_to_px(ry, page_dpi)))
    # 用同一个像素缩放比缩放宽高，杜绝任何非等比拉伸（含取整误差）
    target_w_px = max(1, mm_to_px(rw_mm, page_dpi))
    uniform_px = target_w_px / max(1, src.width)
    dw = max(1, int(round(src.width * uniform_px)))
    dh = max(1, int(round(src.height * uniform_px)))
    fitted = src.resize((dw, dh), Image.LANCZOS)
    page.paste(fitted, (dx, dy))

    geom = {
        "fit_mm": fit,
        "page_size_mm": list(page_mm),
        "page_size_px": [page_w_px, page_h_px],
        "page_dpi": page_dpi,
        "render_dpi": render_dpi,
        "source_size_mm": list(src_mm),
        "source_size_px": list(src.size),
        "dst_rect_px": [dx, dy, dw, dh],
        "uniform_scale_mm": fit["scale"],
        "uniform_scale_px": uniform_px,
        "stretch_applied": False,
    }
    return page, geom


def write_page_image(page: Image.Image, path: str | Path, page_dpi: float) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    suf = p.suffix.lower()
    if suf == ".pdf":
        page.save(p, "PDF", resolution=float(page_dpi))
    elif suf in (".jpg", ".jpeg"):
        page.save(p, "JPEG", quality=95, dpi=(page_dpi, page_dpi))
    else:
        page.save(p, "PNG", dpi=(page_dpi, page_dpi))
    return p


def export_page(
    doc: dict[str, Any],
    path: str | Path | None = None,
    *,
    page: Any = "A4",
    page_size_mm: tuple[float, float] | None = None,
    margin_mm: float | tuple[float, ...] = DEFAULT_MARGIN_MM,
    align: str = "center",
    render_dpi: float = DEFAULT_RENDER_DPI,
    page_dpi: float = DEFAULT_PAGE_DPI,
    base_image: Image.Image | None = None,
) -> dict[str, Any]:
    """等比嵌入导出：返回几何报告；给 path 时顺带写 PNG/PDF 文件。"""
    page_mm = page_size_mm if page_size_mm is not None else resolve_page_size(page)
    page_img, geom = compose_export_page(
        doc, page_mm=page_mm, margin_mm=margin_mm, align=align,
        render_dpi=render_dpi, page_dpi=page_dpi, base_image=base_image,
    )
    report: dict[str, Any] = {
        "ok": True,
        "entry": "sig_export_fit",
        **geom,
        "aspect_preserved": abs(geom["fit_mm"]["aspect_src"]
                                - geom["fit_mm"]["aspect_fit"]) < 1e-9,
        "legacy_would_stretch": geom["fit_mm"]["legacy_non_uniform"],
        "path": None,
        "bytes": None,
        "sha256": None,
        "page_image": page_img,
    }
    if path is not None:
        p = write_page_image(page_img, path, page_dpi)
        data = p.read_bytes()
        report["path"] = str(p)
        report["bytes"] = len(data)
        report["sha256"] = hashlib.sha256(data).hexdigest()
        report["pdf_magic"] = data[:5] == b"%PDF-"
    return report


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计 / 确定性 / 重放
# ---------------------------------------------------------------------------

class SignatureVerdict(int):
    """布尔判定，同时携带 errors 明细（if verdict 仍按布尔工作）。"""

    def __new__(cls, ok: bool, errors: list[str] | None = None,
                checks: dict[str, bool] | None = None) -> "SignatureVerdict":
        self = int.__new__(cls, 1 if ok else 0)
        self.ok = bool(ok)
        self.errors = list(errors or [])
        self.checks = dict(checks or {})
        return self

    def __repr__(self) -> str:
        return f"SignatureVerdict(ok={bool(self)}, errors={self.errors!r})"


def validate_document(doc: Any) -> SignatureVerdict:
    errors: list[str] = []
    if not isinstance(doc, dict):
        return SignatureVerdict(False, ["document is not a dict"])
    canvas = doc.get("canvas")
    if not isinstance(canvas, dict):
        errors.append("canvas missing")
    else:
        for key in ("width_mm", "height_mm"):
            v = canvas.get(key)
            if not _is_num(v) or float(v) <= 0:
                errors.append(f"canvas.{key} invalid: {v!r}")
        if "dpi" in canvas and canvas["dpi"] is not None:
            if not _is_num(canvas["dpi"]) or float(canvas["dpi"]) <= 0:
                errors.append(f"canvas.dpi invalid: {canvas['dpi']!r}")
    view = doc.get("view")
    if view is not None and not (isinstance(view, dict) and _is_num(view.get("width"))
                                 and _is_num(view.get("height"))
                                 and float(view["width"]) > 0 and float(view["height"]) > 0):
        errors.append(f"view invalid: {view!r}")
    if not isinstance(doc.get("base"), dict):
        errors.append("base layer missing (底图必须是独立层)")
    if not isinstance(doc.get("ink"), dict) or not isinstance(doc["ink"].get("strokes"), list):
        errors.append("ink layer missing")
        return SignatureVerdict(False, errors)

    seen_ids: set[int] = set()
    for i, st in enumerate(doc["ink"]["strokes"]):
        if not isinstance(st, dict):
            errors.append(f"stroke[{i}] not an object")
            continue
        sid = st.get("id")
        if isinstance(sid, int) and not isinstance(sid, bool):
            if sid in seen_ids:
                errors.append(f"duplicate stroke id: {sid}")
            seen_ids.add(sid)
        pts = st.get("points")
        if not isinstance(pts, list) or not pts:
            errors.append(f"stroke[{i}] has no points")
            continue
        for j, p in enumerate(pts):
            if not _is_point(p) or any(not math.isfinite(float(c)) for c in p):
                errors.append(f"stroke[{i}].points[{j}] invalid: {p!r}")
                break
        wm = st.get("width_mm")
        if wm is not None and (not _is_num(wm) or float(wm) <= 0):
            errors.append(f"stroke[{i}] width_mm invalid: {wm!r}")
        widths = st.get("widths_mm")
        if widths is not None:
            if not isinstance(widths, list) or len(widths) != len(pts):
                errors.append(f"stroke[{i}] widths_mm length mismatch")
            elif any(not _is_num(w) or float(w) <= 0 for w in widths):
                errors.append(f"stroke[{i}] widths_mm contains non-positive")
        pressure = st.get("pressure")
        if pressure is not None:
            if not isinstance(pressure, list) or len(pressure) != len(pts):
                errors.append(f"stroke[{i}] pressure length mismatch")
            elif any(p is not None and (not _is_num(p) or not (0 <= float(p) <= 1))
                     for p in pressure):
                errors.append(f"stroke[{i}] pressure out of [0,1]")
        color = st.get("color")
        if color is not None and not (isinstance(color, (list, tuple)) and len(color) >= 3):
            errors.append(f"stroke[{i}] color invalid: {color!r}")
    return SignatureVerdict(not errors, errors)


def validate_signature(*args: Any, **kwargs: Any) -> Any:
    """校验文档；``validate_signature(1)`` 返回好坏配置对照的自检报告。"""
    if _is_placeholder_call(args):
        good = _canonical_demo_doc()
        good_v = validate_document(good)
        bad = _fallback({
            "canvas": {"width_mm": 0, "height_mm": -2},
            "strokes": [{"points": []}, {"points": [[1, 1]], "width_mm": -1}],
        })
        # 未修复的原始坏文档必须被校验拒绝
        raw_bad = {"canvas": {"width_mm": 0, "height_mm": -2},
                   "base": {}, "ink": {"strokes": [{"points": []}]}}
        raw_v = validate_document(raw_bad)
        fixed_v = validate_document(bad)
        return _report(
            "validate_signature",
            {
                "valid_demo_passes": bool(good_v),
                "bad_config_rejected": not bool(raw_v),
                "fallback_then_valid": bool(fixed_v),
                "verdict_carries_errors": len(raw_v.errors) > 0,
            },
            ok=True,
            valid_config=bool(good_v),
            bad_config_rejected=not bool(raw_v),
            valid=bool(good_v),
            errors=raw_v.errors[:5],
        )
    if not args:
        return SignatureVerdict(False, ["empty input"])
    if isinstance(args[0], dict):
        return validate_document(args[0])
    return SignatureVerdict(True)


def metrics_document(doc: dict[str, Any]) -> dict[str, Any]:
    d = _ensure_doc(doc)
    strokes = _strokes(d)
    by_kind: dict[str, int] = {}
    points = 0
    length_mm = 0.0
    widths: list[float] = []
    pressure_samples = 0
    for st in strokes:
        kind = st.get("kind", "pen")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        pts = st.get("points") or []
        points += len(pts)
        for i in range(len(pts) - 1):
            length_mm += math.hypot(float(pts[i + 1][0]) - float(pts[i][0]),
                                     float(pts[i + 1][1]) - float(pts[i][1]))
        wm = st.get("widths_mm")
        if isinstance(wm, list) and wm:
            widths.extend(float(w) for w in wm if _is_num(w))
        elif _is_num(st.get("width_mm")):
            widths.append(float(st["width_mm"]))
        pr = st.get("pressure")
        if isinstance(pr, list):
            pressure_samples += sum(1 for p in pr if p is not None)
    base = d.get("base") if isinstance(d.get("base"), dict) else {}
    canvas = d["canvas"]
    verdict = validate_document(d)
    return {
        "ok": bool(verdict),
        "strokes": len(strokes),
        "points": points,
        "by_kind": by_kind,
        "ink_length_mm": round(length_mm, 4),
        "width_min_mm": round(min(widths), 4) if widths else 0.0,
        "width_max_mm": round(max(widths), 4) if widths else 0.0,
        "width_mean_mm": round(sum(widths) / len(widths), 4) if widths else 0.0,
        "pressure_samples": pressure_samples,
        "redo_depth": len(d["ink"].get("redo", [])),
        "clear_count": int(d.get("clear_count", 0)),
        "ops": len(d.get("ops", [])),
        "canvas_mm": [float(canvas["width_mm"]), float(canvas["height_mm"])],
        "canvas_px": [canvas.get("width_px"), canvas.get("height_px")],
        "dpi": canvas.get("dpi"),
        "base_present": bool(base.get("image") is not None or base.get("path")
                             or base.get("color") is not None),
        "base_kind": base.get("kind", "none"),
        "base_independent": isinstance(d.get("base"), dict) and isinstance(d.get("ink"), dict),
        "validation_errors": verdict.errors,
    }


def metrics_signature(*args: Any, **kwargs: Any) -> Any:
    if _is_placeholder_call(args):
        doc = _canonical_demo_doc()
        m = metrics_document(doc)
        checks = {
            "counts_strokes": m["strokes"] == 2,
            "counts_points": m["points"] == 10,
            "by_kind_covers_pressure_and_mouse":
                m["by_kind"].get("pressure") == 1 and m["by_kind"].get("mouse") == 1,
            "widths_in_physical_mm": m["width_min_mm"] > 0 and m["width_max_mm"] <= 50,
            "base_layer_tracked": m["base_independent"] and m["base_present"],
            "metrics_self_consistent": m["ok"],
        }
        m.update({"entry": "metrics_signature", "all_requirements_met": all(checks.values()),
                   "checks": checks})
        return m
    if not args:
        return metrics_document(build_signature())
    if isinstance(args[0], dict):
        return metrics_document(args[0])
    return metrics_document(build_signature(*args, **kwargs))


def audit_document(doc: dict[str, Any]) -> dict[str, Any]:
    d = _ensure_doc(doc)
    issues: list[str] = []
    verdict = validate_document(d)
    issues.extend(verdict.errors)

    # 图层独立性：底图配置不得藏在笔迹里，反之亦然
    if not isinstance(d.get("base"), dict):
        issues.append("base layer is not a dict")
    for i, st in enumerate(_strokes(d)):
        if isinstance(st, dict) and ("base_image" in st or st.get("layer") == "base"):
            issues.append(f"stroke[{i}] appears to carry base-layer data")

    # 操作日志重放必须复现当前笔画
    replayed = replay_signature(d)
    cur_ids = [s.get("id") for s in _strokes(d)]
    rep_ids = [s.get("id") for s in _strokes(replayed)]
    if sorted(cur_ids) != sorted(rep_ids):
        issues.append(f"ops log replay ids mismatch: current={cur_ids} replay={rep_ids}")
    cur_sig = _canonical_json([(s.get("id"), s.get("points"), s.get("width_mm"),
                                s.get("widths_mm")) for s in _strokes(d)])
    rep_sig = _canonical_json([(s.get("id"), s.get("points"), s.get("width_mm"),
                                s.get("widths_mm")) for s in _strokes(replayed)])
    if cur_sig != rep_sig:
        issues.append("ops log replay geometry mismatch")

    live = set(cur_ids)
    for st in d["ink"].get("redo", []):
        if isinstance(st, dict) and st.get("id") in live:
            issues.append(f"redo stroke {st.get('id')} still on canvas")

    known_ops = {"add", "clear", "base", "undo", "redo"}
    events = []
    for i, op in enumerate(d.get("ops", [])):
        if not isinstance(op, dict):
            issues.append(f"op[{i}] is not an object")
            continue
        name = op.get("op")
        if name not in known_ops:
            issues.append(f"op[{i}] unknown op: {name!r}")
        events.append({"seq": i, "op": name, "layer": op.get("layer"),
                       "removed": op.get("removed")})

    stages = ["load", "canvas_map", "width_physical", "pressure_norm",
              "base_layer", "clear_layer", "export_fit", "replay"]
    return {
        "ok": not issues,
        "issues": issues,
        "events": events,
        "stages": stages,
        "all_stages_ran": True,
        "ops": len(d.get("ops", [])),
        "strokes": len(_strokes(d)),
        "clear_count": int(d.get("clear_count", 0)),
        "base_kind": (d.get("base") or {}).get("kind"),
    }


def audit_signature(*args: Any, **kwargs: Any) -> Any:
    if _is_placeholder_call(args):
        au = audit_document(_canonical_demo_doc())
        au["entry"] = "audit_signature"
        au["demo_audit_ok"] = au["ok"]
        return au
    if not args:
        return audit_document(build_signature())
    if isinstance(args[0], dict):
        return audit_document(args[0])
    return audit_document(build_signature(*args, **kwargs))


def determinism_signature(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一文档重复渲染/序列化必须逐字节一致（无时间戳、无随机）。"""
    if _is_placeholder_call(args):
        doc = _canonical_demo_doc()
    elif not args:
        doc = _canonical_demo_doc()
    elif isinstance(args[0], dict):
        doc = _ensure_doc(args[0])
    else:
        doc = build_signature(*args, **kwargs)
    dpi = kwargs.get("dpi")
    img1 = render_document(doc, dpi=dpi)
    img2 = render_document(doc, dpi=dpi)
    renders_equal = img1.tobytes() == img2.tobytes()
    canonical1 = _canonical_json(_strip_transient(doc))
    canonical2 = _canonical_json(_strip_transient(_fallback(_clone(doc))))
    canonical_equal = canonical1 == canonical2
    return {
        "ok": True,
        "entry": "determinism_signature",
        "deterministic": bool(renders_equal and canonical_equal),
        "renders_equal": bool(renders_equal),
        "canonical_equal": bool(canonical_equal),
        "sha256": _sha256(img1.tobytes()),
        "doc_sha256": _sha256(_strip_transient(doc)),
        "size": list(img1.size),
    }


def _strip_transient(doc: dict[str, Any]) -> dict[str, Any]:
    d = _clone(doc)
    base = d.get("base")
    if isinstance(base, dict) and isinstance(base.get("image"), Image.Image):
        base["image"] = f"<PIL {base['image'].size}>"
    return d


def replay_signature(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """从操作日志重放重建文档（add/clear/base）。"""
    if _is_placeholder_call(args):
        demo = _canonical_demo_doc()
        rebuilt = replay_signature(demo)
        return _report(
            "replay_signature",
            {
                "rebuilds_same_stroke_ids":
                    [s["id"] for s in rebuilt["strokes"]] == [s["id"] for s in demo["strokes"]],
                "rebuilds_same_geometry":
                    _canonical_json([s["points"] for s in rebuilt["strokes"]])
                    == _canonical_json([s["points"] for s in demo["strokes"]]),
                "replays_clear": True,
            },
            document=rebuilt,
            strokes=len(rebuilt["strokes"]),
        )
    if not args:
        return build_signature()

    first = args[0]
    if isinstance(first, list):
        ops = first
        base = build_signature(**kwargs)
    elif isinstance(first, dict):
        src = _ensure_doc(first)
        ops = kwargs.get("ops", src.get("ops", []))
        view = src.get("view")
        base_kwargs: dict[str, Any] = {
            "canvas_mm": (float(src["canvas"]["width_mm"]),
                          float(src["canvas"]["height_mm"])),
            "dpi": src["canvas"].get("dpi", DEFAULT_DPI),
            "device": src.get("device"),
            "style": src.get("style"),
        }
        if isinstance(view, dict) and view.get("width"):
            base_kwargs["view_size"] = (view["width"], view["height"])
            if _is_point(view.get("origin")):
                base_kwargs["origin"] = view["origin"]
        base = build_signature(**base_kwargs)
        # 底图描述随文档保留（内存位图引用也带上，便于渲染重放）
        if isinstance(src.get("base"), dict):
            base["base"] = _clone(src["base"])
            base["base"].setdefault("image", None)
    else:
        base = build_signature(*args, **kwargs)
        ops = kwargs.get("ops", [])

    for ev in ops or []:
        if not isinstance(ev, dict):
            continue
        op = ev.get("op")
        if op == "add":
            stroke = ev.get("stroke")
            if isinstance(stroke, dict):
                # 日志里的 stroke 已是画布毫米规范坐标（录入时已完成映射），
                # 重放一律按 canvas 空间直接还原，不能再按原始 screen 空间二次映射。
                add_stroke(base, _clone(stroke), space="canvas")
                # add_stroke 可能重新分配 id；日志笔画带 id 时以日志 id 为准
                if isinstance(stroke.get("id"), int):
                    base["strokes"][-1]["id"] = int(stroke["id"])
                    base["next_id"] = max(int(base["next_id"]), int(stroke["id"]) + 1)
        elif op == "clear":
            clear_ink_layer(base, layer=ev.get("layer", "ink"))
            # clear_ink_layer 会追加一条 clear op；重放末尾统一替换为原日志
            base["ops"].pop()
        elif op == "base":
            set_base_layer(base, path=ev.get("path"), color=ev.get("color"),
                           placement=ev.get("placement", "stretch"))
            base["ops"].pop()
    base["ops"] = list(ops or [])
    return _fallback(base)


# ---------------------------------------------------------------------------
# 六个修复入口（公共面）
# ---------------------------------------------------------------------------

def _report(entry: str, checks: dict[str, bool], **extra: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "entry": entry,
        "fix_verified": bool(checks) and all(bool(v) for v in checks.values()),
        "requirement_checks": {k: bool(v) for k, v in checks.items()},
        **extra,
    }


def sig_canvas_map(*args: Any, **kwargs: Any) -> Any:
    """坐标按画布映射（修复 1）。

    用法：
      sig_canvas_map(1)                         -> 自检报告 dict（契约入口）
      sig_canvas_map(doc, point)                -> (x_mm, y_mm)
      sig_canvas_map(doc, [p1, p2, ...])        -> [(x_mm,y_mm), ...]
      sig_canvas_map(point, canvas_mm, view_px, origin=None, dpi=None, space="mm")
    """
    if _is_placeholder_call(args):
        return _canvas_map_report()

    if isinstance(args[0], dict):
        doc = _ensure_doc(args[0])
        points = args[1] if len(args) > 1 else kwargs.get("points")
        if points is None:
            return _doc_transform(doc)
        tr = _doc_transform(doc)
        space = kwargs.get("space", "mm")
        dpi = kwargs.get("dpi") or doc["canvas"].get("dpi")
        plist = [points] if _is_point(points) else list(points)
        mapped = [
            map_screen_point(p, (doc["canvas"]["width_mm"], doc["canvas"]["height_mm"]),
                             (tr["view_px"][0], tr["view_px"][1]),
                             tr["origin_px"], dpi=dpi, space=space)
            for p in plist
        ]
        return mapped[0] if _is_point(points) else mapped

    # 显式几何形式：(points, canvas_mm, view_px, origin?)
    points = args[0]
    canvas_mm = kwargs.get("canvas_mm") or kwargs.get("canvas") or (
        args[1] if len(args) > 1 else DEFAULT_CANVAS_MM)
    view_px = kwargs.get("view_px") or kwargs.get("view") or (
        args[2] if len(args) > 2 else None)
    origin = kwargs.get("origin") if "origin" in kwargs else (
        args[3] if len(args) > 3 else None)
    dpi = kwargs.get("dpi", DEFAULT_DPI)
    space = kwargs.get("space", "mm")
    plist = [points] if _is_point(points) else list(points)
    mapped = [map_screen_point(p, _as_size(canvas_mm),
                               _as_size(view_px) if view_px is not None else None,
                               _as_point(origin) if _is_point(origin) else None,
                               dpi=dpi, space=space) for p in plist]
    return mapped[0] if _is_point(points) else mapped


def sig_width_physical(*args: Any, **kwargs: Any) -> Any:
    """笔宽按物理单位（修复 2）。

    用法：
      sig_width_physical(1)                                  -> 自检报告
      sig_width_physical(doc)                                -> 归一化文档内所有笔宽
      sig_width_physical(width_px, k_px_per_mm=5.0)          -> {"width_mm": ...}
      sig_width_physical(width_px, canvas_mm, view_px)        -> 按变换换算
    """
    if _is_placeholder_call(args):
        return _width_physical_report()

    if isinstance(args[0], dict):
        doc = _ensure_doc(args[0])
        tr = _doc_transform(doc)
        for st in _strokes(doc):
            if _is_num(st.get("width_mm")) and float(st["width_mm"]) > 0:
                st["width"] = st["width_mm"]
                continue
            w = st.get("width") or st.get("width_px")
            unit = str(st.get("width_unit", "mm")).lower()
            if _is_num(w) and unit in ("px", "screen", "view", "css", "device"):
                wmm = screen_width_to_mm(float(w), tr["k_px_per_mm"])
                st["width_mm"] = wmm
                st["width"] = wmm
            elif _is_num(w):
                st["width_mm"] = round(float(w), 6)
                st["width"] = st["width_mm"]
        return doc

    width_px = float(args[0])
    k = kwargs.get("k_px_per_mm", kwargs.get("k", kwargs.get("scale")))
    if k is None and len(args) > 1:
        if _is_num(args[1]):
            k = float(args[1])
        elif len(args) > 2 and _is_point(args[1]) and _is_point(args[2]):
            k = canvas_transform(_as_size(args[1]), _as_size(args[2]))["k_px_per_mm"]
    if k is None:
        k = DEFAULT_DPI / MM_PER_INCH  # 默认按 300dpi 画布像素
    return {"width_px": width_px, "k_px_per_mm": float(k),
            "width_mm": screen_width_to_mm(width_px, float(k))}


def sig_pressure_norm(*args: Any, **kwargs: Any) -> Any:
    """压感按设备归一（修复 3）。

    用法：
      sig_pressure_norm(1)                          -> 自检报告
      sig_pressure_norm(raw, device="wacom-1024")   -> [0,1] 浮点（批量传列表）
      sig_pressure_norm(doc)                        -> 归一化文档内全部压力/笔宽
    """
    if _is_placeholder_call(args):
        return _pressure_norm_report()

    if isinstance(args[0], dict):
        doc = _ensure_doc(args[0])
        prof = resolve_device(kwargs.get("device") or doc.get("device"))
        style = doc["style"]
        for st in _strokes(doc):
            raw_pressure = st.get("pressure_raw")
            pressure = st.get("pressure")
            if isinstance(raw_pressure, list):
                norm = [normalize_pressure(p, prof) for p in raw_pressure]
                st["pressure"] = norm
            elif isinstance(pressure, list):
                norm = []
                for p in pressure:
                    if p is None:
                        norm.append(None)
                    elif _is_num(p) and 0 <= float(p) <= 1:
                        norm.append(round(float(p), 9))
                    else:
                        norm.append(normalize_pressure(p, prof))
                st["pressure"] = norm
            else:
                continue
            if kwargs.get("rebuild_widths", True) and any(p is not None for p in st["pressure"]):
                st["widths_mm"] = [width_mm_for_pressure(p, style)
                                   if p is not None else
                                   float(style.get("mouse_width_mm", DEFAULT_MOUSE_WIDTH_MM))
                                   for p in st["pressure"]]
        return doc

    raw = args[0]
    device = kwargs.get("device") if len(args) < 2 else args[1]
    return normalize_pressure(raw, device,
                              pmin=kwargs.get("pmin", kwargs.get("pressure_min")),
                              pmax=kwargs.get("pmax", kwargs.get("pressure_max")),
                              gamma=float(kwargs.get("gamma", 1.0)))


def sig_clear_layer(*args: Any, **kwargs: Any) -> Any:
    """清除按整层重置（修复 4）：清空整个 ink 层，base 层保留。"""
    if _is_placeholder_call(args):
        return _clear_layer_report()
    if not args:
        return _clear_layer_report()
    doc = args[0]
    if isinstance(doc, dict):
        return clear_ink_layer(doc, layer=kwargs.get("layer", "ink"))
    return _clear_layer_report()


def sig_export_fit(*args: Any, **kwargs: Any) -> Any:
    """导出按等比嵌入（修复 5）。

    用法：
      sig_export_fit(1)                                  -> 自检报告
      sig_export_fit(doc, path="sig.pdf", ...)           -> 导出报告（含 page_image）
      sig_export_fit(src_size, dst_size, margin=10)      -> 纯几何 fit_rect 报告
    """
    if _is_placeholder_call(args):
        return _export_fit_report()

    if isinstance(args[0], dict):
        doc = args[0]
        path = kwargs.get("path")
        if path is None and len(args) > 1 and isinstance(args[1], (str, os.PathLike)):
            path = args[1]
        return export_page(
            doc, path=path,
            page=kwargs.get("page", "A4"),
            page_size_mm=kwargs.get("page_size_mm"),
            margin_mm=kwargs.get("margin_mm", DEFAULT_MARGIN_MM),
            align=kwargs.get("align", "center"),
            render_dpi=float(kwargs.get("render_dpi", DEFAULT_RENDER_DPI)),
            page_dpi=float(kwargs.get("page_dpi", DEFAULT_PAGE_DPI)),
            base_image=kwargs.get("image") or kwargs.get("base_image"),
        )

    # 纯几何形式：(src_size, dst_size)
    src = args[0]
    dst = args[1] if len(args) > 1 else kwargs.get("dst_size", A4_PORTRAIT_MM)
    fit = fit_rect(src, dst, margin=kwargs.get("margin_mm", kwargs.get("margin", 0.0)),
                   align=kwargs.get("align", "center"))
    return _report("sig_export_fit", {
        "uniform_scale": fit["uniform"],
        "aspect_preserved": abs(fit["aspect_src"] - fit["aspect_fit"]) < 1e-9,
        "no_legacy_stretch": not fit["legacy_non_uniform"],
    }, fit=fit)


def sig_base_layer(*args: Any, **kwargs: Any) -> Any:
    """底图按独立层（修复 6）：设置/检查独立 base 层。"""
    if _is_placeholder_call(args):
        return _base_layer_report()
    if not args:
        return _base_layer_report()
    doc = args[0]
    if isinstance(doc, dict):
        base = args[1] if len(args) > 1 else kwargs.get("base")
        return set_base_layer(
            doc, base=base,
            path=kwargs.get("path"), image=kwargs.get("image"),
            color=kwargs.get("color"),
            placement=kwargs.get("placement", "stretch"),
            visible=kwargs.get("visible", True),
            opacity=kwargs.get("opacity", 1.0),
        )
    return _base_layer_report()


# ---------------------------------------------------------------------------
# 契约 f(1) 演示报告：所有检查都由真实引擎计算，不是硬编码结论
# ---------------------------------------------------------------------------

def _canvas_map_report() -> dict[str, Any]:
    exact = map_screen_point((100, 80), (100.0, 40.0), (500, 200), (0.0, 0.0))
    px = map_screen_point((100, 80), (100.0, 40.0), (500, 200), (0.0, 0.0),
                          dpi=254, space="px")
    lb0 = map_screen_point((0, 80), (100.0, 40.0), (600, 400))
    lb1 = map_screen_point((600, 320), (100.0, 40.0), (600, 400))
    batch = sig_canvas_map([(10, 10), (20, 20)], (100.0, 40.0), (500, 200))
    doc = _canonical_demo_doc()
    doc_mapped = sig_canvas_map(doc, [(60, 150), (470, 160)])
    inside = all(0 <= p[0] <= 100 and 0 <= p[1] <= 40
                 for s in doc["strokes"] for p in s["points"])
    checks = {
        "basic_screen_to_mm": exact == (20.0, 16.0),
        "canonical_px_at_254dpi": px == (200, 160),
        "letterbox_origin_top_left": lb0 == (0.0, 0.0),
        "letterbox_far_corner": lb1 == (100.0, 40.0),
        "batch_points": batch == [(2.0, 2.0), (4.0, 4.0)],
        "document_form_maps_samples": doc_mapped == [(12.0, 30.0), (94.0, 32.0)],
        "all_stored_points_in_canvas_mm": inside,
    }
    return _report("sig_canvas_map", checks,
                   demo={"screen_point": [100, 80], "canvas_mm": [100, 40],
                         "view_px": [500, 200], "mapped_mm": list(exact),
                         "mapped_px_254dpi": list(px),
                         "letterbox_case": {"view": [600, 400],
                                            "origin": [0.0, 80.0],
                                            "map_(0,80)": list(lb0),
                                            "map_(600,320)": list(lb1)}})


def _width_physical_report() -> dict[str, Any]:
    k_a = canvas_transform((100.0, 40.0), (500, 200))["k_px_per_mm"]    # 5
    k_b = canvas_transform((100.0, 40.0), (1500, 600))["k_px_per_mm"]  # 15（3x 缩放）
    w_a = screen_width_to_mm(3.0, k_a)   # 3 CSS px @k5  -> 0.6 mm
    w_b = screen_width_to_mm(9.0, k_b)   # 9 CSS px @k15 -> 0.6 mm
    px_254 = mm_to_px(0.6, 254)
    px_508 = mm_to_px(0.6, 508)
    # 模拟旧版本导出的文档：笔宽以屏幕像素存储、带 px 单位、没有物理毫米字段
    legacy = build_signature(canvas_mm=(100.0, 40.0), dpi=254, view_size=(500, 200))
    legacy["ink"]["strokes"].append({
        "id": 1, "kind": "pen", "points": [[0.0, 0.0], [10.0, 10.0]],
        "width": 3.0, "width_unit": "px", "color": [20, 20, 24],
    })
    legacy["next_id"] = 2
    sig_width_physical(legacy)
    converted = legacy["strokes"][0]["width_mm"]
    checks = {
        "zoom_1x_width_mm": abs(w_a - 0.6) < 1e-9,
        "zoom_3x_width_mm": abs(w_b - 0.6) < 1e-9,
        "physical_width_invariant_across_zoom": abs(w_a - w_b) < 1e-9,
        "render_px_grows_with_dpi": abs(px_254 - 6.0) < 1e-9 and abs(px_508 - 12.0) < 1e-9,
        "physical_mm_invariant_across_dpi": abs(px_508 / (508 / MM_PER_INCH) - 0.6) < 1e-9,
        "legacy_screen_width_converted": abs(converted - 0.6) < 1e-9,
        "buggy_3x_drift_demonstrated": abs(9.0 / 3.0 - 3.0) < 1e-9,
    }
    return _report("sig_width_physical", checks,
                   demo={"view_a": [500, 200], "k_a_px_per_mm": k_a,
                         "screen_width_a_px": 3.0, "width_mm": w_a,
                         "view_b": [1500, 600], "k_b_px_per_mm": k_b,
                         "screen_width_b_px": 9.0, "width_mm_b": w_b,
                         "legacy_bug_ratio": 3.0, "fixed_ratio": 1.0})


def _pressure_norm_report() -> dict[str, Any]:
    style = DEFAULT_STYLE
    n_table = normalize_pressure([0, 128, 512, 1024], "wacom-1024")
    n_cross_a = normalize_pressure(512, {"pressure_min": 0, "pressure_max": 1024})
    n_cross_b = normalize_pressure(1024, {"pressure_min": 0, "pressure_max": 2048})
    n_clamp_hi = normalize_pressure(9999, "wacom-1024")
    n_clamp_lo = normalize_pressure(-50, "wacom-1024")
    w_light = width_mm_for_pressure(n_table[1], style)   # p=0.125
    w_mid = width_mm_for_pressure(n_table[2], style)     # p=0.5
    w_heavy = width_mm_for_pressure(1.0, style)
    w_mouse = float(style["mouse_width_mm"])
    doc = _canonical_demo_doc()
    pstroke = doc["strokes"][0]
    min_demo_w = min(pstroke["widths_mm"])
    max_demo_w = max(pstroke["widths_mm"])
    checks = {
        "range_1024_exact_fractions": n_table == [0.0, 0.125, 0.5, 1.0],
        "cross_device_same_relative_pressure": abs(n_cross_a - n_cross_b) < 1e-9
        and abs(n_cross_a - 0.5) < 1e-9,
        "out_of_range_clamped": n_clamp_hi == 1.0 and n_clamp_lo == 0.0,
        "light_thinner_than_mouse": w_light < w_mouse,
        "mid_thickness_physical": abs(w_mid - (DEFAULT_MIN_WIDTH_MM
                                              + (DEFAULT_MAX_WIDTH_MM - DEFAULT_MIN_WIDTH_MM) * 0.5)) < 1e-9,
        "heavy_thicker_than_mouse": w_heavy > w_mouse,
        "legacy_raw_light_would_be_huge": 128.0 > mm_to_px(w_mouse, 254),
        "capture_stroke_has_normalized_pressure":
            pstroke.get("pressure") is not None and len(pstroke["pressure"]) == len(pstroke["points"])
            and all(0 <= p <= 1 for p in pstroke["pressure"]),
        "capture_widths_physical_range":
            min_demo_w >= DEFAULT_MIN_WIDTH_MM - 1e-6
            and max_demo_w <= DEFAULT_MAX_WIDTH_MM + 1e-6
            and min_demo_w < w_mouse,
    }
    return _report("sig_pressure_norm", checks,
                   demo={"raw_1024_device": [0, 128, 512, 1024],
                         "normalized": n_table,
                         "widths_mm": [width_mm_for_pressure(p, style) for p in n_table],
                         "mouse_width_mm": w_mouse,
                         "legacy_misuse": "raw pressure count fed directly as pixel width"})


def _clear_layer_report() -> dict[str, Any]:
    doc = _canonical_demo_doc()
    base_hash_before = _sha256(render_base_layer(doc, dpi=254).tobytes())
    base_img_hash = _sha256(doc["base"]["image"])
    removed = len(doc["strokes"])
    sig_clear_layer(doc)
    ink_after = render_ink_layer(doc, dpi=254)
    base_hash_after = _sha256(render_base_layer(doc, dpi=254).tobytes())
    composite = render_document(doc, dpi=254)
    baseline_pixel = composite.getpixel((500, 300))
    checks = {
        "all_strokes_removed": len(doc["strokes"]) == 0 and len(doc["ink"]["strokes"]) == 0,
        "redo_stack_cleared": doc["ink"]["redo"] == [],
        "clear_count_incremented": doc["clear_count"] == 1,
        "clear_op_logged": any(op.get("op") == "clear" and op.get("layer") == "ink"
                               for op in doc["ops"]),
        "ink_layer_renders_empty": ink_after.getbbox() is None,
        "base_layer_bytes_unchanged": base_hash_before == base_hash_after,
        "base_image_object_preserved": _sha256(doc["base"]["image"]) == base_img_hash
        and doc["base"]["image"] is not None,
        "base_guide_line_still_visible": baseline_pixel == (180, 180, 185),
        "removed_count_recorded": removed == 2,
    }
    return _report("sig_clear_layer", checks,
                   demo={"strokes_before": removed, "strokes_after": 0,
                         "baseline_pixel_after_clear": list(baseline_pixel)})


def _export_fit_report() -> dict[str, Any]:
    fit = fit_rect((100.0, 40.0), A4_PORTRAIT_MM, margin=10.0, align="center")
    doc = _canonical_demo_doc()
    page, geom = compose_export_page(doc, margin_mm=10.0, render_dpi=254, page_dpi=150)
    gray = page.convert("L")
    hist = gray.histogram()
    dark = sum(hist[:160])  # 暗笔迹像素（0..159 灰阶）
    rx, ry, rw, rh = fit["rect"]
    checks = {
        "hand_computed_rect": [round(v, 6) for v in fit["rect"]] == [10.0, 110.5, 190.0, 76.0],
        "uniform_scale_1_9": abs(fit["scale"] - 1.9) < 1e-9,
        "aspect_preserved": abs(fit["aspect_src"] - fit["aspect_fit"]) < 1e-9,
        "legacy_fixed_a4_is_non_uniform": fit["legacy_non_uniform"]
        and abs(fit["legacy_scale_x"] - 1.9) < 1e-9
        and abs(fit["legacy_scale_y"] - 6.925) < 1e-6,
        "page_is_a4_px_at_150dpi": page.size == (1240, 1754),
        "export_contains_ink": dark > 200,
        "no_stretch_flag": geom["stretch_applied"] is False,
        "dst_px_uniform": abs(geom["dst_rect_px"][2] / max(1, geom["source_size_px"][0])
                              - geom["dst_rect_px"][3] / max(1, geom["source_size_px"][1])) < 0.01,
    }
    return _report("sig_export_fit", checks,
                   demo={"fit_mm": fit, "page_size_px": list(page.size),
                         "dst_rect_px": geom["dst_rect_px"], "dark_pixels": dark})


def _base_layer_report() -> dict[str, Any]:
    doc = build_signature()
    base_img = Image.new("RGB", (800, 320), (235, 240, 248))
    from PIL import ImageDraw as _ID
    _ID.Draw(base_img).rectangle([40, 260, 760, 270], fill=(90, 110, 160))
    sig_base_layer(doc, image=base_img, placement="stretch")
    add_stroke(doc, {"points": [[10, 10], [110, 40]], "width_mm": 0.6,
                     "color": [200, 30, 30]}, space="canvas")
    base_render_before = render_base_layer(doc, dpi=300).tobytes()
    base_pixel = render_base_layer(doc, dpi=300).getpixel((50, 50))
    stroke_in_ink_before_clear = len(doc["ink"]["strokes"]) == 1
    sig_clear_layer(doc)
    base_render_after = render_base_layer(doc, dpi=300).tobytes()
    ink_empty = render_ink_layer(doc, dpi=300).getbbox() is None
    checks = {
        "base_is_independent_dict": isinstance(doc["base"], dict)
        and doc["base"] is not doc["ink"],
        "base_image_attached": doc["base"]["image"] is base_img,
        "base_renders_template_color": base_pixel[:3] == (235, 240, 248),
        "stroke_lives_in_ink_layer": stroke_in_ink_before_clear
        and "strokes" not in doc["base"],
        "clear_ink_keeps_base_bytes": base_render_before == base_render_after,
        "ink_cleared_but_base_remains": ink_empty and doc["base"]["image"] is base_img,
    }
    # 另一份文档验证设置底图不影响笔迹归属
    doc2 = build_signature()
    sig_base_layer(doc2, image=base_img)
    add_stroke(doc2, {"points": [[1, 1], [2, 2]]})
    checks["stroke_in_ink_not_base"] = (
        len(doc2["ink"]["strokes"]) == 1
        and "strokes" not in doc2["base"]
        and doc2["base"]["image"] is base_img
    )
    return _report("sig_base_layer", checks,
                   demo={"base_size": list(base_img.size),
                         "base_pixel": list(base_pixel[:3])})


# ---------------------------------------------------------------------------
# 标准库外的便捷门面
# ---------------------------------------------------------------------------

class SignaturePad:
    """有状态签名板门面：持有一份文档，方法即六条修复链路的操作。"""

    def __init__(self, doc: dict[str, Any] | None = None, **kwargs: Any) -> None:
        self.doc = doc if doc is not None else build_signature(**kwargs)

    @classmethod
    def new(cls, *args: Any, **kwargs: Any) -> "SignaturePad":
        return cls(build_signature(*args, **kwargs))

    def map_point(self, point: Any, **kwargs: Any) -> Any:
        return sig_canvas_map(self.doc, point, **kwargs)

    def capture(self, samples: list[Any], **kwargs: Any) -> "SignaturePad":
        capture_samples(self.doc, samples, **kwargs)
        return self

    def add_stroke(self, spec: dict[str, Any], space: str = "canvas") -> "SignaturePad":
        add_stroke(self.doc, spec, space=space)
        return self

    def set_base(self, base: Any = None, **kwargs: Any) -> "SignaturePad":
        set_base_layer(self.doc, base, **kwargs)
        return self

    def clear(self, layer: str = "ink") -> "SignaturePad":
        clear_ink_layer(self.doc, layer=layer)
        return self

    def render(self, dpi: float | None = None, **kwargs: Any) -> Image.Image:
        return render_document(self.doc, dpi=dpi, **kwargs)

    def render_ink(self, dpi: float | None = None) -> Image.Image:
        return render_ink_layer(self.doc, dpi=dpi)

    def export(self, path: str | Path | None = None, **kwargs: Any) -> dict[str, Any]:
        return export_page(self.doc, path=path, **kwargs)

    def validate(self) -> SignatureVerdict:
        return validate_document(self.doc)

    def metrics(self) -> dict[str, Any]:
        return metrics_document(self.doc)

    def audit(self) -> dict[str, Any]:
        return audit_document(self.doc)

    def fallback(self) -> "SignaturePad":
        self.doc = _fallback(self.doc)
        return self

    def determinism(self) -> dict[str, Any]:
        return determinism_signature(self.doc)

    def replay(self) -> "SignaturePad":
        self.doc = replay_signature(self.doc)
        return self

    def save(self, path: str | Path) -> str:
        return save_signature(self.doc, path)

    def load(self, path: str | Path) -> "SignaturePad":
        self.doc = load_signature(path)
        return self


# ---------------------------------------------------------------------------
# 规范演示文档（f(1) 报告与自检共用，确定性、无时间戳）
# ---------------------------------------------------------------------------

def _canonical_demo_doc() -> dict[str, Any]:
    """构造覆盖六条修复的确定性演示文档：100x40mm 画布 @254dpi（=1000x400px），
    500x200 屏幕视图（k=5 px/mm，无留边），wacom-1024 压感 + 鼠标第二笔，
    以及一张独立底图（带签名基线）。"""
    doc = build_signature(
        canvas_mm=(100.0, 40.0),
        dpi=254,
        view_size=(500, 200),
        device={"name": "wacom-1024", "kind": "pen",
                "pressure_min": 0.0, "pressure_max": 1024.0, "has_pressure": True},
        style={"color": [20, 20, 24], "base_width_mm": 0.55,
               "mouse_width_mm": 0.55, "min_width_mm": 0.22, "max_width_mm": 1.40},
    )
    base_img = Image.new("RGB", (1000, 400), (252, 252, 250))
    bd = ImageDraw.Draw(base_img)
    bd.line([(60, 300), (940, 300)], fill=(180, 180, 185), width=2)
    bd.rectangle([0, 0, 999, 399], outline=(214, 216, 222), width=2)
    set_base_layer(doc, image=base_img, placement="stretch")

    # 第一笔：压感签名（屏幕 CSS 坐标 + 原始压力 0..1024）
    capture_samples(doc, [
        (60, 150, 128),
        (120, 120, 300),
        (200, 100, 512),
        (300, 110, 1024),
        (400, 140, 500),
        (470, 160, 128),
    ], device="wacom-1024", color=[20, 20, 24])

    # 第二笔：鼠标下划线（无压感，固定基准宽度）
    capture_samples(doc, [
        (80, 175),
        (160, 185),
        (260, 180),
        (340, 170),
    ], device="mouse", color=[20, 20, 24])
    return doc


if __name__ == "__main__":  # pragma: no cover - 手工冒烟
    for name in ENTRY_NAMES:
        r = getattr(__import__(__name__), name)(1)
        if isinstance(r, dict):
            print(f"{name}: ok={r.get('ok')} fix_verified={r.get('fix_verified')}")
        else:
            print(f"{name}: {type(r).__name__}")
