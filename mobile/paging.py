"""移动端列表分页内核。

对应题面的六条规则：

* ``pgl_inflight_dedupe``   —— 请求按在途去重：同键在途时第二次触发只合并，不新发；
* ``pgl_anchor_keep``       —— 插入按锚点保持：记录插入前后锚点位置，返回滚动补偿量；
* ``pgl_end_state``         —— 末页按状态收敛：``has_more=False`` 一律收敛为 ``end``；
* ``pgl_category_gen``      —— 结果按分类代次：旧代次 / 旧分类的结果直接丢弃；
* ``pgl_retry_placeholder`` —— 失败按重试占位：保留已加载条目，底部给可点击重试；
* ``pgl_visible_prefetch``  —— 加载按可见预取：仅在可见区接近底部时触发下一页。

上层编排入口 ``load_paging`` 把六条规则串成一次完整的「发起 → 落地」往返；
其余入口提供渲染、校验、指标、审计、降级、确定性与回放能力。

所有入口都是纯函数：不修改传入状态，返回新的状态或结果字典，
并且对 ``None``、标量、列表、字典等输入都保持可调用。
"""

from __future__ import annotations

import hashlib
import json

# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------

_STATE_DEFAULTS = {
    "category": None,           # 当前选中的分类
    "generation": 0,            # 分类代次，每次切换 +1
    "items": [],                # 已展示条目
    "seen_keys": [],            # 已展示条目的身份键
    "inflight": {},             # 在途请求：request_key -> 请求描述
    "page": None,               # 下一次要请求的页码
    "cursor": None,             # 服务端游标
    "has_more": True,           # 是否还有下一页
    "loading": False,           # 是否正在加载
    "status": "idle",           # idle | loading | end | error | stale
    "error": None,              # 最近一次失败原因
    "retry": None,              # 失败时的底部重试占位
    "anchor": None,             # 滚动锚点条目键
    "scroll_delta": 0.0,        # 锚点补偿：需要回滚的滚动距离
    "pages_loaded": 0,
    "retries": 0,
    "dropped_duplicates": 0,    # 被去重丢弃的条目数
    "dropped_stale": 0,         # 被代次丢弃的结果数
    "prefetched": False,
    "last_batch": None,         # 最近一次请求的处理结果
}

_ITEM_KEY_FIELDS = ("id", "key", "item_id", "sku", "url")


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _is_state(value) -> bool:
    return isinstance(value, dict) and any(
        name in value
        for name in ("items", "category", "inflight", "generation", "has_more", "status")
    )


def _copy_items(items):
    return [dict(item) if isinstance(item, dict) else item for item in items or []]


def _normalize_state(value) -> dict:
    """把任意输入归一化为完整状态字典（深一层副本）。"""
    state = dict(_STATE_DEFAULTS)
    state["items"] = []
    state["seen_keys"] = []
    state["inflight"] = {}

    if isinstance(value, dict):
        for key, val in value.items():
            if key == "items":
                state["items"] = _copy_items(val)
            elif key == "seen_keys":
                state["seen_keys"] = list(val or [])
            elif key == "inflight":
                state["inflight"] = {
                    k: dict(v) if isinstance(v, dict) else v
                    for k, v in (val or {}).items()
                }
            else:
                state[key] = val
    elif value is not None:
        state["value"] = value  # 标量输入：原值可回读

    if state["items"] and not state["seen_keys"]:
        state["seen_keys"] = [_item_key(item) for item in state["items"]]
    return state


def _item_key(item) -> str:
    if isinstance(item, dict):
        for field in _ITEM_KEY_FIELDS:
            if item.get(field) is not None:
                return str(item[field])
        return _canonical(item)
    return "<none>" if item is None else str(item)


def _as_items(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _split(first, positional, kwargs, names=None):
    """解包 ``(state, *args, **kwargs)``，兼容 ``fn(1)`` 这类标量调用。"""
    args = list(positional)
    kw = dict(kwargs)
    if _is_state(first):
        state = first
    else:
        state = kw.pop("state", None)
        if first is not None:
            args.insert(0, first)
    if names:
        for index, name in enumerate(names):
            if index < len(args) and name not in kw:
                kw[name] = args[index]
    return _normalize_state(state), args, kw


# ---------------------------------------------------------------------------
# 规则一：请求按在途去重
# ---------------------------------------------------------------------------


def pgl_inflight_dedupe(state=None, *args, **kwargs):
    """登记 / 释放一个在途请求。

    返回 ``started=True`` 表示真正发起了请求；``started=False, deduped=True``
    表示同键请求已在途，本次只合并，不重复发起。``release=True`` 释放请求。
    """
    st, args, kw = _split(state, args, kwargs, names=["request_key"])
    key = kw.pop("request_key", None)
    if key is None and args:
        key = args[0]
    if key is None:
        key = "{}:{}".format(st.get("category") or "*", st.get("page") or 1)
    key = str(key)
    release = bool(kw.pop("release", False))

    inflight = dict(st["inflight"])
    if release:
        existed = inflight.pop(key, None) is not None
        return {
            "request_key": key,
            "started": False,
            "deduped": False,
            "released": existed,
            "inflight": sorted(inflight),
            "state": st,
        }

    if key in inflight:
        st["dropped_duplicates"] = int(st.get("dropped_duplicates", 0)) + 1
        return {
            "request_key": key,
            "started": False,
            "deduped": True,
            "released": False,
            "inflight": sorted(inflight),
            "state": st,
        }

    inflight[key] = {"request_key": key, "page": st.get("page"), "state": "pending"}
    return {
        "request_key": key,
        "started": True,
        "deduped": False,
        "released": False,
        "inflight": sorted(inflight),
        "state": st,
    }


# ---------------------------------------------------------------------------
# 规则二：插入按锚点保持
# ---------------------------------------------------------------------------


def pgl_anchor_keep(state=None, *args, **kwargs):
    """计算锚点补偿距离。

    两种输入方式：

    * ``before_top`` / ``after_top``：同一锚点条目插入前后的屏幕位置，
      ``delta = after_top - before_top``；
    * ``anchor_index_before`` / ``anchor_index_after`` / ``item_height``：
      插入前后锚点条目的序号，``delta = (before - after) * item_height``。

    ``delta`` 是应追加到滚动偏移上的补偿量，使锚点条目视觉上停在原位。
    """
    st, args, kw = _split(state, args, kwargs, names=["anchor"])
    anchor = kw.pop("anchor", None)
    if anchor is None:
        anchor = st.get("anchor")
    if anchor is None:
        anchor = st.get("cursor")

    before = kw.pop("before_top", None)
    after = kw.pop("after_top", None)
    idx_before = kw.pop("anchor_index_before", None)
    idx_after = kw.pop("anchor_index_after", None)
    height = float(kw.pop("item_height", 0) or 0)
    prepend = int(kw.pop("prepend_count", 0) or 0)

    if before is not None and after is not None:
        delta = float(after) - float(before)
        method = "screen_positions"
    elif idx_before is not None and idx_after is not None:
        delta = (float(idx_before) - float(idx_after)) * (height or 1.0)
        method = "anchor_index"
    elif prepend and height:
        # 在可视区上方插入了 prepend 个条目：内容整体下移。
        delta = prepend * height
        method = "prepend_height"
    else:
        delta = 0.0
        method = "no_change"

    st["anchor"] = anchor
    st["scroll_delta"] = delta
    return {
        "anchor": anchor,
        "delta": delta,
        "method": method,
        "action": "scroll_by" if delta else "none",
        "state": st,
    }


# ---------------------------------------------------------------------------
# 规则三：末页按状态收敛
# ---------------------------------------------------------------------------


def pgl_end_state(state=None, *args, **kwargs):
    """把加载状态收敛为唯一展示态。

    ``has_more=False`` 一定得到 ``status="end"``、``loading=False``；
    失败优先于末页；``stale`` 结果不改变当前展示态。
    """
    st, args, kw = _split(state, args, kwargs, names=["has_more"])
    has_more = kw.pop("has_more", None)
    loading = bool(kw.pop("loading", st.get("loading", False)))
    error = kw.pop("error", st.get("error"))
    stale = bool(kw.pop("stale", st.get("stale", False)))

    if has_more is None:
        if "value" in st:
            has_more = bool(st["value"])
        else:
            has_more = bool(st.get("has_more", True))

    if error:
        status = "error"
    elif stale:
        status = "stale"
    elif not has_more:
        status = "end"
    elif loading:
        status = "loading"
    else:
        status = "idle"

    if status != "loading":
        loading = False

    st["has_more"] = bool(has_more)
    st["loading"] = loading
    st["status"] = status
    return {
        "status": status,
        "has_more": bool(has_more),
        "loading": loading,
        "show_loading": status == "loading",
        "show_end": status == "end",
        "show_retry": status == "error",
        "state": st,
    }


# ---------------------------------------------------------------------------
# 规则四：结果按分类代次
# ---------------------------------------------------------------------------


def pgl_category_gen(state=None, *args, **kwargs):
    """切换分类或校验结果代次。

    * ``mode="select"``（默认）：把 ``category`` 设为当前分类；分类变化时
      代次 +1 并清空列表，返回 ``switched=True``。
    * ``mode="check"``：只校验 ``result_category`` / ``result_generation``
      能否被当前状态接纳，返回 ``accepted``，不切换分类。

    旧代次或旧分类的结果被标记为 stale，由调用方丢弃。
    """
    st, args, kw = _split(state, args, kwargs,
                          names=["category", "result_generation"])
    category = kw.pop("category", None)
    mode = kw.pop("mode", "select")
    result_category = kw.pop("result_category", category)
    result_gen = kw.pop("result_generation", None)
    current_gen = int(st.get("generation", 0) or 0)
    current_category = st.get("category")

    switched = False
    if mode == "select":
        switched = category is not None and category != current_category
        if switched:
            current_gen += 1
            st["category"] = category
            st["generation"] = current_gen
            st["items"] = []
            st["seen_keys"] = []
            st["inflight"] = {}
            st["page"] = None
            st["cursor"] = None
            st["has_more"] = True
            st["pages_loaded"] = 0
            st["status"] = "idle"
            st["error"] = None
            st["retry"] = None
            st["stale"] = False
        elif current_category is None and category is not None:
            st["category"] = category

    result_gen = current_gen if result_gen is None else int(result_gen)
    category_ok = result_category is None or result_category == st.get("category")
    generation_ok = result_gen == int(st.get("generation", 0) or 0)
    accepted = category_ok and generation_ok

    if mode == "check" and not accepted:
        st["dropped_stale"] = int(st.get("dropped_stale", 0)) + 1
    st["stale"] = not accepted

    return {
        "accepted": accepted,
        "generation": int(st.get("generation", 0) or 0),
        "result_generation": result_gen,
        "category": st.get("category"),
        "result_category": result_category,
        "switched": switched,
        "reason": "fresh" if accepted else (
            "category_mismatch" if not category_ok else "stale_generation"
        ),
        "state": st,
    }


# ---------------------------------------------------------------------------
# 规则五：失败按重试占位
# ---------------------------------------------------------------------------


def pgl_retry_placeholder(state=None, *args, **kwargs):
    """生成底部重试占位：不丢已有条目，点击后重发当前页。"""
    st, args, kw = _split(state, args, kwargs, names=["page", "error"])
    page = kw.pop("page", st.get("page"))
    error = kw.pop("error", st.get("error"))
    retryable = bool(kw.pop("retryable", True))
    retries = int(kw.pop("retries", st.get("retries", 0) or 0))

    placeholder = {
        "kind": "retry",
        "page": page,
        "message": "加载失败，点击重试",
        "action": "retry" if retryable else "none",
        "retryable": retryable,
        "error": error,
    }
    st["status"] = "error"
    st["loading"] = False
    st["error"] = error
    st["retry"] = placeholder
    return {
        **placeholder,
        "placeholder": True,
        "backoff_ms": min(30000, 1000 * (2 ** retries)),
        "state": st,
    }


# ---------------------------------------------------------------------------
# 规则六：加载按可见预取
# ---------------------------------------------------------------------------


def pgl_visible_prefetch(state=None, *args, **kwargs):
    """仅在可见区距内容底部不足 ``threshold`` 时触发预取。"""
    st, args, kw = _split(state, args, kwargs,
                          names=["offset", "viewport", "content"])
    offset = kw.pop("offset", st.get("scroll_offset"))
    viewport = kw.pop("viewport", st.get("viewport_height"))
    content = kw.pop("content", st.get("content_height"))
    threshold = float(kw.pop("threshold", 400) or 0)
    items_remaining = kw.pop("items_remaining", None)

    if offset is None and content is None and "value" in st:
        offset = st["value"]
    if offset is None:
        offset = 0
    offset = float(offset)

    if items_remaining is not None:
        should = float(items_remaining) <= threshold
        remaining = float(items_remaining)
        reason = "items_near_end" if should else "items_far_from_end"
    elif viewport is not None and content is not None:
        remaining = max(0.0, float(content) - offset - float(viewport))
        should = remaining <= threshold
        reason = "near_bottom" if should else "not_near_bottom"
    else:
        remaining = None
        should = False
        reason = "insufficient_metrics"

    has_more = bool(st.get("has_more", True))
    prefetch = bool(should and has_more)
    st["prefetched"] = prefetch
    return {
        "prefetch": prefetch,
        "remaining": remaining,
        "threshold": threshold,
        "offset": offset,
        "has_more": has_more,
        "reason": reason if has_more else "no_more",
        "state": st,
    }


# ---------------------------------------------------------------------------
# 编排：一次「发起 → 落地」往返
# ---------------------------------------------------------------------------


def load_paging(state=None, *args, **kwargs):
    """驱动分页加载。

    两种调用方式：

    1. ``load_paging(state, request_key="A:2", page=2, begin=True)``
       发起请求：登记在途、置 loading；若同键已在途，``deduped=True`` 不重发。
    2. ``load_paging(state, request_key="A:2", page=2, items=[...],
       has_more=True)`` 响应落地：代次校验 → 条目去重 → 插入并补偿锚点 →
       收敛末页 / 写入重试占位。
    """
    st = _normalize_state(state)
    args = list(args)
    kw = dict(kwargs)

    page = kw.pop("page", None)
    if page is None and args:
        page = args[0]
    if page is None:
        page = st.get("page")
    if page is None:
        page = 1

    select_category = bool(kw.pop("select_category", False))
    result_category = kw.pop("category", kw.pop("result_category", None))
    result_gen = kw.pop("result_generation", None)
    request_key = kw.pop("request_key", None)
    if request_key is None:
        request_key = "{}:{}".format(
            result_category if result_category is not None else "*", page
        )
    request_key = str(request_key)

    begin = bool(kw.pop("begin", False))
    items = _as_items(kw.pop("items", kw.pop("data", None)))
    has_more = kw.pop("has_more", None)
    cursor = kw.pop("cursor", None)
    error = kw.pop("error", None)
    anchor = kw.pop("anchor", None)
    before_top = kw.pop("before_top", None)
    after_top = kw.pop("after_top", None)
    item_height = float(kw.pop("item_height", 0) or 0)
    prepend = bool(kw.pop("prepend", False))
    force = bool(kw.pop("force", False))

    # 切换分类：代次 +1，旧数据与在途请求作废。
    if select_category:
        switched = result_category is not None and result_category != st.get("category")
        if switched:
            st["generation"] = int(st.get("generation", 0) or 0) + 1
            st["items"] = []
            st["seen_keys"] = []
            st["inflight"] = {}
            st["page"] = None
            st["cursor"] = None
            st["has_more"] = True
            st["pages_loaded"] = 0
            st["error"] = None
            st["retry"] = None
        if result_category is not None:
            st["category"] = result_category
        st["status"] = "idle"
        st["loading"] = False
        result_gen = None
    elif st.get("category") is None and result_category is not None:
        # 首次请求：直接认领分类，代次保持 0。
        st["category"] = result_category

    current_gen = int(st.get("generation", 0) or 0)
    result_gen = current_gen if result_gen is None else int(result_gen)

    # 代次 / 分类校验：旧结果不得插入新分类。
    stale = (
        result_gen != current_gen
        or (
            result_category is not None
            and st.get("category") is not None
            and result_category != st.get("category")
        )
    )
    if stale:
        # 旧结果落地时同时释放其请求，避免在途记录永久残留。
        st["inflight"].pop(request_key, None)
        st["loading"] = False
        st["dropped_stale"] = int(st.get("dropped_stale", 0)) + 1
        st["last_batch"] = {
            "page": page,
            "request_key": request_key,
            "accepted": 0,
            "duplicates": 0,
            "reason": "stale",
        }
        if st.get("status") == "loading":
            st["status"] = "end" if not st.get("has_more", True) else "idle"
        return st

    # 发起请求：同键在途则合并，不重复发起；末页不再发请求。
    inflight = dict(st["inflight"])
    if begin:
        if not st.get("has_more", True):
            st["loading"] = False
            st["status"] = "end"
            st["last_batch"] = {
                "page": page,
                "request_key": request_key,
                "accepted": 0,
                "duplicates": 0,
                "reason": "end",
            }
            return st
        if request_key in inflight and not force:
            st["dropped_duplicates"] = int(st.get("dropped_duplicates", 0)) + 1
            st["last_batch"] = {
                "page": page,
                "request_key": request_key,
                "accepted": 0,
                "duplicates": 0,
                "reason": "inflight",
            }
            return st
        inflight[request_key] = {"request_key": request_key, "page": page, "state": "pending"}
        st["inflight"] = inflight
        st["page"] = page
        st["loading"] = True
        st["status"] = "loading"
        st["last_batch"] = {
            "page": page,
            "request_key": request_key,
            "accepted": 0,
            "duplicates": 0,
            "reason": "started",
        }
        return st

    # 响应落地：释放对应的在途请求。
    inflight.pop(request_key, None)
    st["inflight"] = inflight
    st["loading"] = False
    st["page"] = page

    # 失败：保留列表，写入可重试占位。
    if error:
        retries = int(st.get("retries", 0) or 0) + 1
        st["retries"] = retries
        st["status"] = "error"
        st["error"] = error
        st["retry"] = pgl_retry_placeholder(
            st, page=page, error=error, retries=retries - 1
        )
        st["retry"].pop("state", None)
        st["last_batch"] = {
            "page": page,
            "request_key": request_key,
            "accepted": 0,
            "duplicates": 0,
            "reason": "error",
        }
        return st

    st["error"] = None
    st["retry"] = None

    # 条目去重：已经展示过的身份键不再插入。
    seen = {str(key) for key in st["seen_keys"]}
    new_items = []
    duplicates = 0
    for item in items:
        key = _item_key(item)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        new_items.append(dict(item) if isinstance(item, dict) else item)

    added_keys = [_item_key(item) for item in new_items]
    st["seen_keys"] = list(st["seen_keys"]) + added_keys
    st["dropped_duplicates"] = int(st.get("dropped_duplicates", 0)) + duplicates

    # 锚点保持：计算插入引起的滚动位移。
    if anchor is None:
        anchor = st.get("anchor")
    if anchor is None:
        anchor = added_keys[0] if added_keys else st.get("anchor")
    if before_top is not None and after_top is not None:
        delta = float(after_top) - float(before_top)
        anchor_method = "screen_positions"
    elif prepend and item_height:
        delta = len(new_items) * item_height
        anchor_method = "prepend_height"
    elif prepend:
        delta = float(len(new_items))
        anchor_method = "prepend_count"
    else:
        delta = 0.0
        anchor_method = "append_bottom"

    if prepend:
        st["items"] = new_items + st["items"]
    else:
        st["items"] = list(st["items"]) + new_items
    st["anchor"] = anchor
    st["scroll_delta"] = delta

    # 末页收敛：has_more=False 时绝不保留 loading。
    if has_more is None:
        has_more = bool(st.get("has_more", True))
    st["has_more"] = bool(has_more)
    st["status"] = "end" if not has_more else "idle"
    st["loading"] = False
    st["cursor"] = cursor if cursor is not None else st.get("cursor")
    st["pages_loaded"] = int(st.get("pages_loaded", 0) or 0) + 1
    st["retries"] = 0

    st["last_batch"] = {
        "page": page,
        "request_key": request_key,
        "accepted": len(new_items),
        "duplicates": duplicates,
        "reason": "appended" if new_items else "empty",
        "anchor_method": anchor_method,
        "scroll_delta": delta,
    }
    return st


# ---------------------------------------------------------------------------
# 其余入口
# ---------------------------------------------------------------------------


def build_paging(config=None, *args, **kwargs):
    """按配置构造分页状态。"""
    if isinstance(config, dict):
        opts = dict(config)
    else:
        opts = dict(kwargs)
        if config is not None:
            opts.setdefault("page_size", config)
        if args:
            opts.setdefault("page_size", args[0])

    state = _normalize_state(opts.pop("state", None))
    for name in list(opts.keys()):
        if name in _STATE_DEFAULTS:
            state[name] = opts.pop(name)
    state["items"] = _copy_items(state["items"])
    if not state["seen_keys"] and state["items"]:
        state["seen_keys"] = [_item_key(item) for item in state["items"]]
    state["page_size"] = int(opts.pop("page_size", state.get("page_size", 20) or 20))
    state["config"] = opts
    state["has_more"] = bool(state.get("has_more", True))
    state["status"] = "end" if not state["has_more"] else "idle"
    state["loading"] = False
    state["inflight"] = dict(state.get("inflight") or {})
    return state


def render_paging(state=None, *args, **kwargs):
    """渲染条目与底部占位（loading / end / retry / idle）。"""
    st = _normalize_state(state)

    items = []
    for index, item in enumerate(st["items"]):
        row = dict(item) if isinstance(item, dict) else {"value": item}
        row.setdefault("_index", index)
        items.append(row)

    if st.get("status") == "error" or st.get("error"):
        footer = {
            "kind": "retry",
            "message": "加载失败，点击重试",
            "action": "retry",
            "retryable": True,
            "page": st.get("page"),
        }
    elif not st.get("has_more", True) or st.get("status") == "end":
        footer = {"kind": "end", "message": "没有更多了", "loading": False}
    elif st.get("status") == "loading" or st.get("loading"):
        footer = {"kind": "loading", "message": "加载中", "loading": True}
    else:
        footer = {"kind": "idle", "message": "", "loading": False}

    return {
        "items": items,
        "count": len(items),
        "footer": footer,
        "anchor": st.get("anchor"),
        "scroll_delta": float(st.get("scroll_delta", 0) or 0),
        "generation": int(st.get("generation", 0) or 0),
        "category": st.get("category"),
        "has_more": bool(st.get("has_more", True)),
    }


def validate_paging(state=None, *args, **kwargs):
    """校验分页状态应满足的不变量。"""
    st = _normalize_state(state)
    violations = []

    keys = [str(key) for key in st["seen_keys"]]
    if len(keys) != len(set(keys)):
        violations.append("duplicate_seen_keys")
    actual = [_item_key(item) for item in st["items"]]
    if len(actual) != len(set(actual)):
        violations.append("duplicate_items")
    if st.get("status") == "end" and st.get("loading"):
        violations.append("end_with_loading")
    if st.get("status") == "end" and st.get("has_more"):
        violations.append("end_with_has_more")
    if st.get("status") == "error" and not st.get("retry"):
        violations.append("error_without_retry")
    if st.get("status") == "error" and not st.get("items") and st.get("pages_loaded"):
        violations.append("error_lost_items")

    return {
        "ok": not violations,
        "violations": violations,
        "counts": {
            "items": len(st["items"]),
            "unique_items": len(set(actual)),
            "pages_loaded": int(st.get("pages_loaded", 0) or 0),
            "dropped_duplicates": int(st.get("dropped_duplicates", 0) or 0),
            "dropped_stale": int(st.get("dropped_stale", 0) or 0),
        },
        "state": st,
    }


def metrics_paging(state=None, *args, **kwargs):
    """汇总分页运行指标。"""
    st = _normalize_state(state)
    return {
        "items": len(st["items"]),
        "pages_loaded": int(st.get("pages_loaded", 0) or 0),
        "dropped_duplicates": int(st.get("dropped_duplicates", 0) or 0),
        "dropped_stale": int(st.get("dropped_stale", 0) or 0),
        "inflight": len(st.get("inflight") or {}),
        "has_more": bool(st.get("has_more", True)),
        "status": st.get("status", "idle"),
        "generation": int(st.get("generation", 0) or 0),
        "category": st.get("category"),
        "prefetched": bool(st.get("prefetched", False)),
        "anchor": st.get("anchor"),
        "scroll_delta": float(st.get("scroll_delta", 0) or 0),
        "retries": int(st.get("retries", 0) or 0),
    }


def audit_paging(state=None, *args, **kwargs):
    """生成可复现的审计记录与摘要。"""
    st = _normalize_state(state)
    check = validate_paging(st)
    digest = hashlib.sha256(_canonical({
        "items": st["items"],
        "seen_keys": st["seen_keys"],
        "status": st.get("status"),
        "generation": st.get("generation"),
        "category": st.get("category"),
        "dropped_duplicates": st.get("dropped_duplicates"),
        "dropped_stale": st.get("dropped_stale"),
    }).encode("utf-8")).hexdigest()
    return {
        "ok": check["ok"],
        "violations": check["violations"],
        "digest": digest,
        "event": "paging.audit",
        "metrics": metrics_paging(st),
        "footer": render_paging(st)["footer"],
    }


def fallback_paging(state=None, *args, **kwargs):
    """失败降级：保留已有条目，追加重试占位，给出退避建议。"""
    st = _normalize_state(state)
    error = kwargs.get("error", st.get("error"))
    retries = int(kwargs.get("retries", st.get("retries", 0)) or 0)
    max_retries = int(kwargs.get("max_retries", 3))
    exhausted = retries >= max_retries

    placeholder = pgl_retry_placeholder(st, page=st.get("page"), error=error)
    return {
        "strategy": "retry_placeholder",
        "attempt": retries + 1,
        "max_retries": max_retries,
        "exhausted": exhausted,
        "backoff_ms": min(30000, 1000 * (2 ** retries)),
        "keep_existing_items": True,
        "clear_items": False,
        "placeholder": {k: v for k, v in placeholder.items() if k != "state"},
        "error": error,
        "state": st,
    }


def determinism_paging(state=None, *args, **kwargs):
    """对给定状态生成稳定摘要，用于回放一致性检查。"""
    st = _normalize_state(state)
    seed = kwargs.get("seed", st.get("seed"))
    digest = hashlib.sha256(_canonical({
        "items": st["items"],
        "seen_keys": st["seen_keys"],
        "status": st.get("status"),
        "generation": st.get("generation"),
        "seed": seed,
    }).encode("utf-8")).hexdigest()
    return {
        "deterministic": True,
        "digest": digest,
        "seed": seed,
        "items": len(st["items"]),
        "generation": int(st.get("generation", 0) or 0),
    }


def replay_paging(events=None, *args, **kwargs):
    """按事件序列回放分页过程，返回最终状态与指标。"""
    if isinstance(events, dict):
        events = [events]
    elif events is None:
        events = list(args) if args else []
    elif not isinstance(events, (list, tuple)):
        events = [events]

    state = _normalize_state(kwargs.pop("state", None))
    applied = 0
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            event = {"items": [event]}
        payload = dict(event)
        payload.setdefault("page", index + 1)
        state = load_paging(state, **payload)
        applied += 1

    return {
        "events_applied": applied,
        "state": state,
        "metrics": metrics_paging(state),
        "digest": determinism_paging(state)["digest"],
        "ok": validate_paging(state)["ok"],
        "footer": render_paging(state)["footer"],
    }
