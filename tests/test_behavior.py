"""题面六个症状的行为级回归测试。"""

from mobile.paging import (
    audit_paging,
    build_paging,
    determinism_paging,
    load_paging,
    metrics_paging,
    pgl_anchor_keep,
    pgl_category_gen,
    pgl_end_state,
    pgl_inflight_dedupe,
    pgl_retry_placeholder,
    pgl_visible_prefetch,
    render_paging,
    replay_paging,
    validate_paging,
)


def test_inflight_same_key_is_deduped():
    state = load_paging(None, category="A", request_key="A:1", page=1, begin=True)
    again = load_paging(state, category="A", request_key="A:1", page=1, begin=True)

    assert again["last_batch"]["reason"] == "inflight"
    assert list(again["inflight"]) == ["A:1"]
    assert again["dropped_duplicates"] == 1
    check = pgl_inflight_dedupe(again)
    assert check["deduped"] is True and check["started"] is False


def test_inflight_different_keys_both_start():
    state = load_paging(None, category="A", request_key="A:1", page=1, begin=True)
    state = load_paging(state, category="A", request_key="A:2", page=2, begin=True)
    assert sorted(state["inflight"]) == ["A:1", "A:2"]


def test_duplicate_items_across_pages_are_not_inserted_twice():
    state = load_paging(None, category="A", page=1, items=[{"id": 1}, {"id": 2}])
    state = load_paging(state, category="A", page=2, items=[{"id": 2}, {"id": 3}])

    assert [item["id"] for item in state["items"]] == [1, 2, 3]
    assert state["dropped_duplicates"] == 1
    assert validate_paging(state)["ok"]


def test_anchor_scroll_delta_compensates_prepend():
    kept = pgl_anchor_keep(
        None, before_top=100, after_top=340, anchor="item-7"
    )
    assert kept["delta"] == 240

    state = load_paging(
        None, category="A", page=2, items=[{"id": 9}, {"id": 8}],
        prepend=True, item_height=120, anchor="item-7",
    )
    assert state["scroll_delta"] == 240
    assert state["last_batch"]["anchor_method"] == "prepend_height"


def test_last_page_converges_to_end_without_loading():
    state = load_paging(
        None, category="A", page=1, items=[{"id": 1}], has_more=False
    )
    assert state["status"] == "end"
    assert state["loading"] is False

    footer = render_paging(state)["footer"]
    assert footer["kind"] == "end" and footer["loading"] is False

    # 末页后再触发加载，也不会进入 loading。
    refire = load_paging(state, category="A", request_key="A:2", page=2, begin=True)
    assert refire["status"] == "end" and refire["loading"] is False
    assert pgl_end_state(state, has_more=False)["show_loading"] is False


def test_old_category_page_is_dropped_after_switch():
    state = build_paging({"category": "A", "generation": 1})
    state = load_paging(state, request_key="A:2", page=2, begin=True)
    switched = load_paging(state, category="B", select_category=True)
    late = load_paging(
        switched, request_key="A:2", page=2, items=[{"id": 99}],
        has_more=True, result_generation=1,
    )

    assert late["items"] == []
    assert late["category"] == "B"
    assert late["generation"] == 2
    assert late["dropped_stale"] == 1

    checked = pgl_category_gen(
        switched, mode="check", result_category="A", result_generation=1
    )
    assert checked["accepted"] is False
    assert checked["reason"] == "category_mismatch"


def test_failure_keeps_items_and_shows_retry():
    state = load_paging(None, category="A", page=1, items=[{"id": 1}])
    failed = load_paging(state, category="A", page=2, error="timeout")

    assert len(failed["items"]) == 1
    assert failed["status"] == "error"
    assert failed["retry"]["action"] == "retry"
    assert failed["retry"]["page"] == 2
    footer = render_paging(failed)["footer"]
    assert footer["kind"] == "retry" and footer["retryable"] is True
    assert validate_paging(failed)["ok"]
    assert pgl_retry_placeholder(None, page=2, error="timeout")["placeholder"] is True

    # 重试成功后占位消失。
    recovered = load_paging(failed, category="A", page=2, items=[{"id": 2}])
    assert recovered["retry"] is None and recovered["error"] is None


def test_visible_prefetch_only_near_bottom():
    assert pgl_visible_prefetch(None, offset=0, viewport=800, content=5000)["prefetch"] is False
    assert pgl_visible_prefetch(None, offset=4200, viewport=800, content=5000)["prefetch"] is True
    assert pgl_visible_prefetch(None, offset=0, viewport=800, content=5000)["remaining"] == 4200


def test_prefetch_respects_no_more_pages():
    state = load_paging(None, category="A", page=1, items=[{"id": 1}], has_more=False)
    out = pgl_visible_prefetch(state, offset=4200, viewport=800, content=5000)
    assert out["prefetch"] is False and out["reason"] == "no_more"


def test_replay_matches_metrics_and_digest_is_stable():
    event = {"category": "A", "page": 1, "items": [{"id": 1}, {"id": 2}]}
    replay = replay_paging([event, {"page": 2, "items": [{"id": 3}], "has_more": False}])

    assert replay["events_applied"] == 2
    assert replay["metrics"]["items"] == 3
    assert replay["footer"]["kind"] == "end"
    assert replay["ok"]
    assert determinism_paging(replay["state"])["digest"] == replay["digest"]
    assert audit_paging(replay["state"])["ok"]
    assert metrics_paging(replay["state"])["pages_loaded"] == 2
