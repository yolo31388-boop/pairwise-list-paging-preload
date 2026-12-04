# pairwise-list-paging-preload

## 领域

应用开发

## 主题

列表分页加载与去重

## 说明

请求按在途去重、插入按锚点保持、结果按分类代次。

## 目录

- `mobile/__init__.py`
- `mobile/paging.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_paging.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
