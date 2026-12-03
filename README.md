# pairwise-signature-pad-export

## 领域

应用开发

## 主题

电子签名与导出

## 说明

坐标按画布映射、笔宽按物理单位、压感按设备归一、清除按整层重置、导出按等比嵌入、底图按独立层。

## 目录

- `web/__init__.py`
- `web/signature.py`：签名板核心模块，15 个公开入口全部实现（六个修复入口 + 九个流水线入口），另有 `SignaturePad` 门面与几何/渲染引擎
- `tests/test_signature.py`：仓库自带的 15 个契约用例（`fn(1)` 不返回 None）
- `tests/test_signature_domain.py`：六个修复的端到端领域测试（手工核算场景 + PIL 像素断言，59 个用例）
- `conftest.py`：把仓库根目录加入 `sys.path`
- `requirements.txt`：Pillow（渲染/PNG/PDF）与 pytest

## 运行

```bash
pip install -r requirements.txt
python -m pytest -q
```

当前结果：74 个用例全部通过（15 契约 + 59 领域）。

另有一份不依赖 pytest 的行为自检脚本（农场约定放在仓库外）：

```bash
python3 /home/zhangfeng/feedback/signature_selfcheck/behavior_check.py
```

64 项手工核算检查全部通过。

## 六个修复的实现位置

| 线上问题 | 入口 | 语义 |
| --- | --- | --- |
| 屏幕坐标采样，导出后缩在一角、线条极细 | `sig_canvas_map` | 屏幕 CSS 像素经 contain 变换映射到画布物理毫米；`space="px"` 可换算到规范位图 |
| 缩放后笔宽跟着缩放，两种尺寸差三倍 | `sig_width_physical` | 笔宽以毫米存储；屏幕像素宽度按视图 `px/mm` 换算；渲染时再按目标 DPI 转像素 |
| 压感值未归一，轻笔比鼠标粗 | `sig_pressure_norm` | 按设备量程（1024/2047/0..1）归一到 `[0,1]`，再映射到 `min_width_mm..max_width_mm`；无压感走 `mouse_width_mm` |
| 清除只清一半、底图还在 | `sig_clear_layer` | 一次性清空 `ink` 层全部笔画与 redo 栈并记录 clear 操作；`base` 层不动 |
| 固定 A4 缩放导致拉伸 | `sig_export_fit` / `fit_rect` | `scale=min(dst/src)` 宽高同比例 contain 居中；可写 PNG 与 PDF（PDF MediaBox 即 A4 尺寸） |
| 底图与笔迹混层 | `sig_base_layer` | `doc["base"]` 独立层（位图/路径/颜色），`doc["ink"]` 笔迹层；`render_base_layer` 与 `render_ink_layer` 分开渲染后合成 |

## 文档模型

文档是普通 dict：`canvas`（毫米 + dpi）、`view`（CSS 像素尺寸与 letterbox origin）、
`device`（压感量程 profile）、`style`（物理笔宽区间）、`base`（独立底图层）、
`ink.strokes`（规范毫米坐标与毫米笔宽）、`ops`（可重放操作日志）。

快速示例：

```python
import web.signature as sig
from PIL import Image

doc = sig.build_signature(canvas_mm=(100, 40), dpi=254, view_size=(500, 200),
                          device="wacom-1024")
sig.capture_samples(doc, [(60, 150, 128), (200, 100, 512), (470, 160, 1024)],
                    device="wacom-1024")
sig.sig_base_layer(doc, image=Image.new("RGB", (1000, 400), (255, 255, 255)))
sig.sig_export_fit(doc, path="signature.pdf", page="A4", margin_mm=10)
sig.sig_clear_layer(doc)          # 笔迹整层重置，底图保留
```

每个公开入口以 `fn(1)` 调用时返回带 `ok` / `fix_verified` / `requirement_checks`
的自检报告 dict；传入真实文档或几何参数时执行对应操作并返回文档、坐标、图像或
导出报告。
