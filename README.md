# pairwise-invoice-ocr-extract

## 领域

应用开发

## 主题

发票 OCR 结构化抽取

## 说明

金额按语义、入账按唯一键、明细按行切分。

## 目录

- `ai/__init__.py`
- `ai/invoiceocr.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_invoiceocr.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
