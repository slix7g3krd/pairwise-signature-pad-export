# pairwise-signature-pad-export

## 领域

应用开发

## 主题

电子签名与导出

## 说明

坐标按画布映射、笔宽按物理单位、导出按等比嵌入。

## 目录

- `web/__init__.py`
- `web/signature.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_signature.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
