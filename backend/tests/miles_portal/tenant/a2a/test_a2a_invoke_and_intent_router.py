"""A2A 出站执行与意图路由的边界。

``execute_a2a_calls`` 的计划项来自 LLM JSON（或可被 Hook 改写的 step），字段可能缺失
或类型不符；``route_a2a_peers_by_intent`` 则要在模型输出各种「不按格式」的情况下
仍然只把**目录内**的 peer 放行。两者都不能把脏数据升级成整轮对话 500。
"""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_core.models.a2a.models import A2aPlanTrigger
from miles_portal.tenant.a2a.intent_router import intent_router_enabled, route_a2a_peers_by_intent
from miles_portal.tenant.a2a.invoke import execute as execute_mod
from miles_portal.tenant.a2a.invoke.execute import execute_a2a_calls


class _Peer:
    def __init__(self, peer_id=None, name="ext", card_display_name=None):
        self.id = peer_id or uuid4()
        self.name = name
        self.card_display_name = card_display_name


class _Ref:
    def __init__(self, peer_id, *, peer=True, role_hint=None):
        self.peer_id = peer_id
        self.peer = _Peer(peer_id, name=f"peer-{str(peer_id)[:4]}") if peer else None
        self.role_hint = role_hint


# ------------------------------------------------------- execute_a2a_calls


@pytest.mark.asyncio
async def test_execute_collects_blocks_and_steps(monkeypatch):
    peer_id = uuid4()
    ref = _Ref(peer_id, role_hint="客服")
    calls = []

    async def _invoke(peer, task):
        calls.append((peer, task))
        return "外部回答" * 200

    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", _invoke)
    steps: list[dict] = []

    blocks = await execute_a2a_calls([ref], [{"peer_id": str(peer_id), "task": "查订单"}], steps=steps)

    assert calls == [(ref.peer, "查订单")]
    assert blocks[0].startswith("【外部 A2A · ")
    assert len(steps) == 1
    step = steps[0]
    assert step["type"] == "a2a_peer"
    assert step["trigger"] == A2aPlanTrigger.PLAN.value
    assert step["role_hint"] == "客服"
    assert len(step["output_preview"]) == 500, "预览截断到 500 字"


@pytest.mark.asyncio
async def test_execute_uses_explicit_trigger(monkeypatch):
    peer_id = uuid4()

    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", AsyncMock(return_value="ok"))
    steps: list[dict] = []

    await execute_a2a_calls([_Ref(peer_id)], [{"peer_id": str(peer_id), "task": "t", "trigger": "rules"}], steps=steps)

    assert steps[0]["trigger"] == "rules"


@pytest.mark.asyncio
async def test_execute_prefers_card_display_name(monkeypatch):
    peer_id = uuid4()
    ref = _Ref(peer_id)
    ref.peer.card_display_name = "订单助手"

    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", AsyncMock(return_value="ok"))
    steps: list[dict] = []

    blocks = await execute_a2a_calls([ref], [{"peer_id": str(peer_id), "task": "t"}], steps=steps)

    assert steps[0]["peer_name"] == "订单助手"
    assert "订单助手" in blocks[0]


@pytest.mark.asyncio
async def test_execute_skips_unknown_peer_id(monkeypatch):
    spy = AsyncMock(return_value="x")
    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", spy)
    steps: list[dict] = []

    blocks = await execute_a2a_calls([_Ref(uuid4())], [{"peer_id": "not-registered", "task": "t"}], steps=steps)

    assert blocks == []
    spy.assert_not_awaited()
    assert steps == [{"type": "a2a_skip", "reason": "非法 peer_id", "peer_id": "not-registered"}]


@pytest.mark.asyncio
async def test_execute_skips_missing_peer_id():
    steps: list[dict] = []
    blocks = await execute_a2a_calls([_Ref(uuid4())], [{"task": "t"}], steps=steps)

    assert blocks == []
    assert steps[0]["type"] == "a2a_skip"


@pytest.mark.asyncio
async def test_execute_skips_refs_without_loaded_peer():
    """``peer`` 未预加载（或租户已删 peer）时不能对 None 调协议层。"""
    peer_id = uuid4()
    steps: list[dict] = []

    blocks = await execute_a2a_calls([_Ref(peer_id, peer=False)], [{"peer_id": str(peer_id), "task": "t"}], steps=steps)

    assert blocks == []
    assert steps[0]["reason"] == "非法 peer_id"


@pytest.mark.asyncio
async def test_execute_skips_empty_or_missing_task(monkeypatch):
    """``task`` 为 ``None`` 时不能 ``str(None)`` 成字面量 "None" 发出去。"""
    peer_id = uuid4()
    spy = AsyncMock(return_value="x")
    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", spy)
    steps: list[dict] = []

    blocks = await execute_a2a_calls(
        [_Ref(peer_id)],
        [{"peer_id": str(peer_id), "task": None}, {"peer_id": str(peer_id), "task": "   "}],
        steps=steps,
    )

    assert blocks == []
    spy.assert_not_awaited()
    assert [s["reason"] for s in steps] == ["缺少 task", "缺少 task"]


@pytest.mark.asyncio
async def test_execute_error_on_one_peer_does_not_stop_next(monkeypatch):
    bad_id, good_id = uuid4(), uuid4()

    async def _invoke(peer, task):
        if str(peer.id) == str(bad_id):
            raise RuntimeError("对端 502" * 200)
        return "ok"

    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", _invoke)
    steps: list[dict] = []

    blocks = await execute_a2a_calls(
        [_Ref(bad_id), _Ref(good_id)],
        [{"peer_id": str(bad_id), "task": "a"}, {"peer_id": str(good_id), "task": "b"}],
        steps=steps,
    )

    assert blocks == ["【外部 A2A · peer-" + str(good_id)[:4] + "】\nok"]
    assert steps[0]["type"] == "a2a_error"
    assert len(steps[0]["error"]) == 300, "错误信息截断到 300 字"
    assert steps[1]["type"] == "a2a_peer"


@pytest.mark.asyncio
async def test_execute_coerces_non_string_answer(monkeypatch):
    """协议层返回非文本（实现变更/降级分支）时不能因切片而抛 TypeError。"""
    peer_id = uuid4()

    monkeypatch.setattr(execute_mod, "invoke_a2a_peer", AsyncMock(return_value={"text": "dict 回答"}))
    steps: list[dict] = []

    blocks = await execute_a2a_calls([_Ref(peer_id)], [{"peer_id": str(peer_id), "task": "t"}], steps=steps)

    assert "dict 回答" in blocks[0]
    assert steps[0]["type"] == "a2a_peer"


# --------------------------------------------------------- intent_router_enabled


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"a2a_intent_router": {"enabled": True}}, True),
        ({"a2a_intent_router": {"enabled": False}}, False),
        ({"a2a_intent_router": {}}, False),
        ({"a2a_intent_router": "yes"}, False),  # 脏值：字符串不是开关
        ({}, False),
        (None, False),
    ],
)
def test_intent_router_enabled_reads_config_flag(config, expected):
    agent = type("A", (), {"config": config})()
    assert intent_router_enabled(agent) is expected


# --------------------------------------------------- route_a2a_peers_by_intent


class _Parent:
    def __init__(self, *, model_config=True):
        self.id = uuid4()
        self.model_config = {"model": "gpt"} if model_config else None


#: 直接按**函数自身的 globals** 打补丁。某些收集顺序下该模块会被导入两次
#: （``sys.modules`` 里那个对象与本文件持有的不是同一个），按模块对象 ``setattr``
#: 会打在被执行路径之外，补丁静默失效。
_INTENT_GLOBALS = route_a2a_peers_by_intent.__globals__


def _patch_llm(monkeypatch, answer: object, *, model_error: Exception | None = None):
    calls = {}

    async def _resolve(db, model_config, tenant_id):
        if model_error:
            raise model_error
        calls["resolve"] = (db, model_config, tenant_id)
        return "resolved-model"

    async def _invoke(model, messages, *, temperature, usage_sink):
        calls["invoke"] = {"model": model, "messages": messages, "temperature": temperature, "sink": usage_sink}
        return answer

    monkeypatch.setitem(_INTENT_GLOBALS, "resolve_model_for_invoke", _resolve)
    monkeypatch.setitem(_INTENT_GLOBALS, "ainvoke_chat", _invoke)
    return calls


class _DB:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_intent_without_model_config_short_circuits(monkeypatch):
    calls = _patch_llm(monkeypatch, "should not run")

    items, meta = await route_a2a_peers_by_intent(
        _Parent(model_config=False),
        [_Ref(uuid4())],
        "问题",
        peer_catalog_fn=lambda refs: "catalog",
        parse_plan_fn=lambda raw: [{"peer_id": "x", "task": "y"}],
    )

    assert items == []
    assert meta["empty_reason"] == "no_model"
    assert "invoke" not in calls, "无模型时不得调用 LLM"
    assert meta["latency_ms"] >= 0


@pytest.mark.asyncio
async def test_intent_without_candidates_short_circuits(monkeypatch):
    calls = _patch_llm(monkeypatch, "x")
    ref_no_peer = _Ref(uuid4(), peer=False)

    items, meta = await route_a2a_peers_by_intent(
        _Parent(),
        [ref_no_peer],
        "问题",
        peer_catalog_fn=lambda refs: "catalog",
        parse_plan_fn=lambda raw: [],
    )

    assert items == []
    assert meta["empty_reason"] == "no_candidates"
    assert "invoke" not in calls


@pytest.mark.asyncio
async def test_intent_respects_exclude_peer_ids(monkeypatch):
    calls = _patch_llm(monkeypatch, '{"a2a_steps":[]}')
    used_id, excluded_id = uuid4(), uuid4()

    items, meta = await route_a2a_peers_by_intent(
        _Parent(),
        [_Ref(used_id), _Ref(excluded_id)],
        "问题",
        exclude_peer_ids={str(excluded_id)},
        peer_catalog_fn=lambda refs: f"catalog:{len(refs)}",
        parse_plan_fn=lambda raw: [],
    )

    assert items == []
    assert meta["empty_reason"] == "empty_plan"
    assert "catalog:1" in calls["invoke"]["messages"][0]["content"], "被排除的 peer 不得进入目录"


@pytest.mark.asyncio
async def test_intent_happy_path_and_usage(monkeypatch):
    peer_id = str(uuid4())
    db = _DB()
    calls = _patch_llm(monkeypatch, f'{{"a2a_steps":[{{"peer_id":"{peer_id}","task":"查订单"}}]}}')
    parent = _Parent()
    tenant_id = uuid4()

    items, meta = await route_a2a_peers_by_intent(
        parent,
        [_Ref(peer_id)],
        "我的订单到哪了",
        db=db,
        tenant_id=tenant_id,
        peer_catalog_fn=lambda refs: "目录正文",
        parse_plan_fn=intent_mod_parse,
    )

    assert items == [{"peer_id": peer_id, "task": "查订单"}]
    assert meta["engine"] == "intent_llm"
    assert meta["selected_peer_ids"] == [peer_id]
    assert meta["empty_reason"] is None
    assert calls["invoke"]["temperature"] == 0.1
    assert "目录正文" in calls["invoke"]["messages"][0]["content"]
    assert "我的订单到哪了" in calls["invoke"]["messages"][0]["content"]
    assert db.commits == 1, "调用 LLM 前须先提交，避免生成期间占住事务"


@pytest.mark.asyncio
async def test_intent_without_db_skips_commit(monkeypatch):
    calls = _patch_llm(monkeypatch, '{"a2a_steps":[]}')

    await route_a2a_peers_by_intent(
        _Parent(),
        [_Ref(uuid4())],
        "问题",
        db=None,
        peer_catalog_fn=lambda refs: "c",
        parse_plan_fn=lambda raw: [],
    )

    assert "invoke" in calls


@pytest.mark.asyncio
async def test_intent_drops_peer_ids_outside_catalog(monkeypatch):
    allowed = str(uuid4())
    _patch_llm(
        monkeypatch,
        f'{{"a2a_steps":[{{"peer_id":"{allowed}","task":"合法"}},{{"peer_id":"made-up","task":"编造"}}]}}',
    )

    items, meta = await route_a2a_peers_by_intent(
        _Parent(),
        [_Ref(allowed)],
        "问题",
        peer_catalog_fn=lambda refs: "c",
        parse_plan_fn=intent_mod_parse,
    )

    assert [i["peer_id"] for i in items] == [allowed]
    assert meta["selected_peer_ids"] == [allowed]


@pytest.mark.asyncio
async def test_intent_all_ids_invalid_marks_reason(monkeypatch):
    _patch_llm(monkeypatch, '{"a2a_steps":[{"peer_id":"made-up","task":"编造"}]}')

    items, meta = await route_a2a_peers_by_intent(
        _Parent(),
        [_Ref(uuid4())],
        "问题",
        peer_catalog_fn=lambda refs: "c",
        parse_plan_fn=intent_mod_parse,
    )

    assert items == []
    assert meta["empty_reason"] == "invalid_peer_ids"
    assert meta["selected_peer_ids"] == []


@pytest.mark.asyncio
async def test_intent_non_list_plan_is_empty(monkeypatch):
    """注入的解析器可能返回 None / dict —— 不能直接迭代。"""
    _patch_llm(monkeypatch, "raw")

    for parsed in (None, {"a2a_steps": []}):
        items, meta = await route_a2a_peers_by_intent(
            _Parent(),
            [_Ref(uuid4())],
            "问题",
            peer_catalog_fn=lambda refs: "c",
            parse_plan_fn=lambda raw, p=parsed: p,
        )
        assert items == []
        assert meta["empty_reason"] == "empty_plan"


@pytest.mark.asyncio
async def test_intent_ignores_non_dict_plan_items(monkeypatch):
    peer_id = str(uuid4())
    _patch_llm(monkeypatch, "raw")

    items, meta = await route_a2a_peers_by_intent(
        _Parent(),
        [_Ref(peer_id)],
        "问题",
        peer_catalog_fn=lambda refs: "c",
        parse_plan_fn=lambda raw: ["oops", {"peer_id": peer_id, "task": "t"}],
    )

    assert items == [{"peer_id": peer_id, "task": "t"}]
    assert meta["selected_peer_ids"] == [peer_id]


@pytest.mark.asyncio
async def test_intent_model_resolution_error_propagates(monkeypatch):
    """模型配置错误应向上抛（由调用方决定降级），不得静默返回空计划。"""
    _patch_llm(monkeypatch, "x", model_error=RuntimeError("模型未配置"))

    with pytest.raises(RuntimeError, match="模型未配置"):
        await route_a2a_peers_by_intent(
            _Parent(),
            [_Ref(uuid4())],
            "问题",
            peer_catalog_fn=lambda refs: "c",
            parse_plan_fn=lambda raw: [],
        )


def intent_mod_parse(raw):
    """与 ``_parse_a2a_plan`` 行为一致的最小解析器（避免与本用例互相依赖）。"""
    import json

    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return [s for s in data.get("a2a_steps", []) if isinstance(s, dict)]
