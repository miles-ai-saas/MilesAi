"""A2A 规划层（``a2a/invoke/plan.py``）：模型输出解析与规划分支。

``_parse_a2a_plan`` 的输入是**模型自由文本**：非字符串、非对象 JSON、非对象数组项
都出现过。解析必须把这些降级成「空计划」，而不是抛 ``AttributeError`` 让整轮对话 500。
"""

import pytest

from miles_portal.tenant.a2a import invoke as invoke_mod
from miles_portal.tenant.a2a.invoke.plan import _parse_a2a_plan, _peer_catalog, plan_a2a_peers

INVOKE = "miles_portal.tenant.a2a.invoke"


class _Peer:
    def __init__(self, peer_id=None, name="ext", card_display_name=None):
        self.id = peer_id or __import__("uuid").uuid4()
        self.name = name
        self.card_display_name = card_display_name


class _Ref:
    def __init__(self, peer_id=None, *, peer=True, role_hint=None, keywords=None):
        self.peer_id = peer_id or __import__("uuid").uuid4()
        self.peer = _Peer(self.peer_id, name=f"peer-{str(self.peer_id)[:4]}") if peer else None
        self.role_hint = role_hint
        self.trigger_keywords = keywords or []
        self.enabled = True


# --------------------------------------------------------------- _parse_a2a_plan


@pytest.mark.parametrize("raw", [None, b"{}", 123, ["a2a_steps"], {"a2a_steps": []}])
def test_parse_rejects_non_string(raw):
    """模型可能直接回对象 / 空值；``raw.strip()`` 会当场炸。"""
    assert _parse_a2a_plan(raw) == []


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "模型拒绝回答",
        "{不是 JSON}",
        "[]",  # 合法 JSON 但不是对象
        '"text"',
        '{"a2a_steps": "oops"}',  # steps 不是数组
        '{"a2a_steps": null}',
    ],
)
def test_parse_degrades_to_empty(raw):
    assert _parse_a2a_plan(raw) == []


def test_parse_accepts_plain_json():
    assert _parse_a2a_plan('{"a2a_steps":[{"peer_id":"p1","task":"查订单"}]}') == [{"peer_id": "p1", "task": "查订单"}]


def test_parse_accepts_fenced_json():
    raw = '先说明一下：\n```json\n{"a2a_steps":[{"peer_id":"p1","task":"t"}]}\n```\n完。'
    assert _parse_a2a_plan(raw) == [{"peer_id": "p1", "task": "t"}]


def test_parse_accepts_steps_key_and_query_fallback():
    raw = '{"steps":[{"peer_id":"p1","query":"用 query 当任务"}]}'
    assert _parse_a2a_plan(raw) == [{"peer_id": "p1", "task": "用 query 当任务"}]


def test_parse_skips_incomplete_and_non_dict_items():
    raw = '{"a2a_steps":["纯字符串",{"task":"缺 peer"},{"peer_id":"缺 task"},{"peer_id":"ok","task":"有效"}]}'
    assert _parse_a2a_plan(raw) == [{"peer_id": "ok", "task": "有效"}]


def test_parse_coerces_peer_id_to_str():
    assert _parse_a2a_plan('{"a2a_steps":[{"peer_id":123,"task":"t"}]}') == [{"peer_id": "123", "task": "t"}]


def test_parse_caps_at_five_steps():
    raw = '{"a2a_steps":[' + ",".join(f'{{"peer_id":"p{i}","task":"t"}}' for i in range(9)) + "]}"
    assert len(_parse_a2a_plan(raw)) == 5


# ----------------------------------------------------------------- _peer_catalog


def test_peer_catalog_lists_metadata_and_skips_unloaded_peer():
    with_peer = _Ref(role_hint="客服", keywords=["订单", "物流"])
    without_peer = _Ref(peer=False)

    catalog = _peer_catalog([with_peer, without_peer])

    assert catalog.count("- peer_id=") == 1
    assert "（客服）" in catalog
    assert "规则关键词=订单,物流" in catalog
    assert "Card名=-" in catalog, "无 Card 名时用占位符"


def test_peer_catalog_without_role_hint_or_keywords():
    ref = _Ref()
    catalog = _peer_catalog([ref])

    assert "（" not in catalog
    assert "规则关键词" not in catalog


# ---------------------------------------------------------------- plan_a2a_peers


class _DB:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


def _agent(*, model_config=True):
    return type("A", (), {"id": __import__("uuid").uuid4(), "model_config": {"m": 1} if model_config else None})()


def _patch_llm(monkeypatch, answer):
    """``plan_a2a_peers`` 在函数内 ``from ... import invoke as invoke_mod`` 取依赖，
    故补丁打在**包属性**上（与 ``chat.py`` 同一门面约定）。"""
    calls = {}

    async def _resolve(db, model_config, tenant_id):
        calls["resolve"] = (db, model_config, tenant_id)
        return "model"

    async def _invoke(model, messages, *, temperature, usage_sink):
        calls["invoke"] = {"temperature": temperature, "content": messages[0]["content"]}
        return answer

    monkeypatch.setattr(f"{INVOKE}.resolve_model_for_invoke", _resolve)
    monkeypatch.setattr(f"{INVOKE}.ainvoke_chat", _invoke)
    return calls


@pytest.mark.asyncio
async def test_plan_without_model_config_returns_empty(monkeypatch):
    calls = _patch_llm(monkeypatch, "{}")

    assert await plan_a2a_peers(_agent(model_config=False), [_Ref()], "q") == []
    assert "invoke" not in calls


@pytest.mark.asyncio
async def test_plan_without_candidates_returns_empty(monkeypatch):
    calls = _patch_llm(monkeypatch, "{}")
    peer_id = __import__("uuid").uuid4()

    assert await plan_a2a_peers(_agent(), [_Ref(peer_id)], "q", exclude_peer_ids={str(peer_id)}) == []
    assert "invoke" not in calls


@pytest.mark.asyncio
async def test_plan_happy_path_filters_to_candidates(monkeypatch):
    peer_id = str(__import__("uuid").uuid4())
    db = _DB()
    calls = _patch_llm(monkeypatch, f'{{"a2a_steps":[{{"peer_id":"{peer_id}","task":"查订单"}},{{"peer_id":"fake","task":"编造"}}]}}')

    items = await plan_a2a_peers(_agent(), [_Ref(peer_id)], "我的订单", db=db, tenant_id=None)

    assert items == [{"peer_id": peer_id, "task": "查订单"}]
    assert db.commits == 1, "调用 LLM 前先提交，避免生成期间占住事务"
    assert calls["invoke"]["temperature"] == 0.2
    assert "我的订单" in calls["invoke"]["content"]


@pytest.mark.asyncio
async def test_plan_without_db_skips_commit(monkeypatch):
    calls = _patch_llm(monkeypatch, '{"a2a_steps":[]}')

    assert await plan_a2a_peers(_agent(), [_Ref()], "q", db=None) == []
    assert "invoke" in calls


@pytest.mark.asyncio
async def test_resolve_appends_plan_step_when_planned(monkeypatch):
    """不经意图路由时，规划结果记一条 ``a2a_plan`` step（前端据此展示规划过程）。"""
    peer_id = str(__import__("uuid").uuid4())
    expected = [{"peer_id": peer_id, "task": "查订单"}]
    agent = _agent()
    agent.config = {"a2a_invoke_policy": "rules_then_plan", "max_a2a_calls_per_turn": 2}

    async def _plan(*_a, **_k):
        return expected

    # ``resolve_a2a_plan_items`` 在函数内 ``from ... import invoke as invoke_mod`` 取依赖
    monkeypatch.setattr(f"{INVOKE}.plan_a2a_peers", _plan)
    monkeypatch.setattr(f"{INVOKE}.intent_router_enabled", lambda _a: False)

    items, pre = await invoke_mod.resolve_a2a_plan_items(agent, [_Ref(peer_id)], "查订单")

    assert items == [{**expected[0], "trigger": "plan"}]
    assert pre == [{"type": "a2a_plan", "steps": expected}]


@pytest.mark.asyncio
async def test_resolve_rules_only_never_calls_planner(monkeypatch):
    """``rules_only`` 是"只认关键词"的硬约束，不得再去问模型。"""
    peer_id = str(__import__("uuid").uuid4())
    agent = _agent()
    agent.config = {"a2a_invoke_policy": "rules_only", "max_a2a_calls_per_turn": 2}
    called = []

    async def _plan(*_a, **_k):  # pragma: no cover - 不应被调用
        called.append(True)
        return []

    monkeypatch.setattr(f"{INVOKE}.plan_a2a_peers", _plan)

    items, pre = await invoke_mod.resolve_a2a_plan_items(agent, [_Ref(peer_id, keywords=["订单"])], "查订单")

    assert called == []
    assert items == [{"peer_id": peer_id, "task": "查订单", "trigger": "rule"}]
    assert pre == [{"type": "a2a_rules", "matched": [peer_id]}]


@pytest.mark.asyncio
async def test_resolve_skips_planner_when_rules_already_saturate(monkeypatch):
    """规则命中数已达 ``max_a2a_calls_per_turn`` 时不必再规划（省一次 LLM 调用）。"""
    first, second = str(__import__("uuid").uuid4()), str(__import__("uuid").uuid4())
    agent = _agent()
    agent.config = {"a2a_invoke_policy": "rules_then_plan", "max_a2a_calls_per_turn": 1}
    called = []

    async def _plan(*_a, **_k):  # pragma: no cover - 不应被调用
        called.append(True)
        return []

    monkeypatch.setattr(f"{INVOKE}.plan_a2a_peers", _plan)
    refs = [_Ref(first, keywords=["订单"]), _Ref(second, keywords=["订单"])]

    items, pre = await invoke_mod.resolve_a2a_plan_items(agent, refs, "查订单")

    assert called == []
    assert len(items) == 1, "达到上限即截断"
    assert pre[0]["type"] == "a2a_rules"


@pytest.mark.asyncio
async def test_resolve_intent_branch_marks_trigger_and_truncates(monkeypatch):
    refs = [_Ref(), _Ref(), _Ref()]
    agent = _agent()
    agent.config = {"a2a_invoke_policy": "rules_then_plan", "max_a2a_calls_per_turn": 2}
    planned = [{"peer_id": str(r.peer_id), "task": "t"} for r in refs]

    async def _route(_agent, _refs, _query, **_kw):
        return planned, {"engine": "intent_llm", "selected_peer_ids": [p["peer_id"] for p in planned]}

    monkeypatch.setattr(f"{INVOKE}.intent_router_enabled", lambda _a: True)
    monkeypatch.setattr(f"{INVOKE}.route_a2a_peers_by_intent", _route)

    items, pre = await invoke_mod.resolve_a2a_plan_items(agent, refs, "问题")

    assert len(items) == 2, "planned 超出上限即 break"
    assert {i["trigger"] for i in items} == {"intent"}
    assert pre[0]["type"] == "a2a_intent_router"
    assert pre[0]["engine"] == "intent_llm"
