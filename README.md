# pairwise-list-paging-preload

## 领域

应用开发

## 主题

列表分页加载与去重

## 说明

请求按在途去重、插入按锚点保持、末页按状态收敛、结果按分类代次、失败按重试占位、加载按可见预取。

## 目录

- `mobile/__init__.py`
- `mobile/paging.py`：15 个入口，已全部实现
- `tests/test_paging.py`：15 个参数化契约用例
- `tests/test_behavior.py`：六个症状的行为级回归用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：25 个用例全部通过。

