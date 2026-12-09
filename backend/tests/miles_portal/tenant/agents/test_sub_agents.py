"""子智能体绑定：planner 配置、入参归一、类型互斥、全量替换与解绑。

绑定写错不会报错，只会让「多一层委派」「子智能体不可用」「A2A 宿主混装子智能体」
这类问题沉到对话期才暴露，故逐条锁死。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.agent import Agent, AgentStatus, AgentSubAgentBinding, AgentType
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.services import sub_agents as mod
from miles_portal.tenant.agents.services.sub_agents import (
    MAX_SUB_AGENTS,
    apply_planner_config,
    list_sub_agent_bindings,
    normalize_bindings,
    unlink_sub_agent_bindings,
    validate_agent_type_constraints,
    validate_and_sync_sub_agents,
)

TENANT = uuid4()


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Rows:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_agent(**kw) -> Agent:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "agent",
        "agent_type": AgentType.CUSTOM,
        "status": AgentStatus.ENABLED,
        "config": {},
    }
    return Agent(**{**defaults, **kw})


# ── planner 配置 ───────────────────────────────────────────────


def test_apply_planner_config_enables_deepagents_defaults() -> None:
    cfg = apply_planner_config({"skill_ids": ["s1"]}, has_sub_agents=True)

    assert cfg["runtime_mode"] == "autonomous"
    assert cfg["planner"] == "deepagents"
    assert cfg["max_plan_iterations"] == 12
    assert cfg["max_subagent_calls"] == 20
    assert cfg["subagent_parallel"] is False
    assert cfg["skill_ids"] == ["s1"]


def test_apply_planner_config_keeps_explicit_values() -> None:
    cfg = apply_planner_config(
        {"max_plan_iterations": 3, "max_subagent_calls": 4, "subagent_parallel": True},
        has_sub_agents=True,
    )

    assert cfg["max_plan_iterations"] == 3
    assert cfg["max_subagent_calls"] == 4
    assert cfg["subagent_parallel"] is True


def test_apply_planner_config_strips_planner_keys_without_sub_agents() -> None:
    cfg = apply_planner_config(
        {
            "planner": "deepagents",
            "max_plan_iterations": 12,
            "max_subagent_calls": 20,
            "subagent_parallel": True,
            "runtime_mode": "autonomous",
            "keep": 1,
        },
        has_sub_agents=False,
    )

    assert cfg == {"runtime_mode": "autonomous", "keep": 1}


def test_apply_planner_config_does_not_mutate_input() -> None:
    original = {"planner": "deepagents"}

    apply_planner_config(original, has_sub_agents=False)

    assert original == {"planner": "deepagents"}


def test_apply_planner_config_handles_none() -> None:
    assert apply_planner_config(None, has_sub_agents=False) == {}
    assert apply_planner_config(None, has_sub_agents=True)["planner"] == "deepagents"


# ── 入参归一 ───────────────────────────────────────────────────


def test_normalize_bindings_accepts_dicts_ids_and_dedupes() -> None:
    a, b, c = uuid4(), uuid4(), uuid4()

    out = normalize_bindings(
        [
            {"child_agent_id": str(a), "role_hint": "retrieval"},
            {"child_agent_id": b},
            {"child_agent_id": str(a), "role_hint": "summary"},  # 重复，保留首次
            {"child_agent_id": c, "role_hint": "ocr"},
        ]
    )

    assert out == [(a, "retrieval", 0), (b, None, 1), (c, "ocr", 3)]


def test_normalize_bindings_skips_empty_child_id() -> None:
    a = uuid4()

    out = normalize_bindings([{"child_agent_id": None}, {"role_hint": "x"}, {"child_agent_id": a}])

    assert out == [(a, None, 2)]


def test_normalize_bindings_accepts_bare_uuid_items() -> None:
    a = uuid4()

    assert normalize_bindings([a]) == [(a, None, 0)]


def test_normalize_bindings_maps_unknown_hint_to_custom() -> None:
    a, b = uuid4(), uuid4()

    out = normalize_bindings([{"child_agent_id": a, "role_hint": "未知角色"}, {"child_agent_id": b, "role_hint": "  "}])

    assert out == [(a, "custom", 0), (b, None, 1)]


def test_normalize_bindings_truncates_hint_to_64() -> None:
    a = uuid4()

    [(_, hint, _)] = normalize_bindings([{"child_agent_id": a, "role_hint": "x" * 100}])

    assert hint == "custom"  # 超长即未知角色


def test_normalize_bindings_rejects_more_than_max() -> None:
    raw = [{"child_agent_id": uuid4()} for _ in range(MAX_SUB_AGENTS + 1)]

    with pytest.raises(BadRequestError, match=f"最多绑定 {MAX_SUB_AGENTS} 个"):
        normalize_bindings(raw)


def test_normalize_bindings_allows_exactly_max() -> None:
    raw = [{"child_agent_id": uuid4()} for _ in range(MAX_SUB_AGENTS)]

    assert len(normalize_bindings(raw)) == MAX_SUB_AGENTS


def test_normalize_bindings_handles_none_and_empty() -> None:
    assert normalize_bindings(None) == []
    assert normalize_bindings([]) == []


# ── 类型互斥 ───────────────────────────────────────────────────


def test_agent_type_constraints_ignore_custom_agents() -> None:
    # CUSTOM 类型不做任何限制
    validate_agent_type_constraints(
        agent_type=AgentType.CUSTOM,
        kb_ids=["kb"],
        published_flow_id=uuid4(),
        sub_agents=["s"],
        a2a_peers=None,
        model_config_id=None,
        is_create=True,
    )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"sub_agents": ["s"]}, "不支持绑定平台内子智能体"),
        ({"kb_ids": ["kb"]}, "不支持绑定知识库"),
        ({"published_flow_id": uuid4()}, "不支持绑定可视化流程"),
        ({"is_create": True, "a2a_peers": ["p"]}, "须选择编排模型"),
        ({"is_create": True, "model_config_id": uuid4()}, "须至少绑定 1 个"),
    ],
)
def test_agent_type_constraints_reject_a2a_combinations(kwargs: dict, match: str) -> None:
    with pytest.raises(BadRequestError, match=match):
        validate_agent_type_constraints(agent_type=AgentType.A2A, **kwargs)


def test_agent_type_constraints_allows_valid_a2a_create() -> None:
    validate_agent_type_constraints(
        agent_type=AgentType.A2A,
        a2a_peers=["peer"],
        model_config_id=uuid4(),
        is_create=True,
    )


def test_agent_type_constraints_allows_a2a_update_without_peers() -> None:
    validate_agent_type_constraints(agent_type=AgentType.A2A, is_create=False)


# ── 全量替换 ───────────────────────────────────────────────────


def _db(*, agents: dict | None = None, child_has_children=None) -> AsyncMock:
    agents = agents or {}
    db = AsyncMock()
    db.add = MagicMock()

    async def _get(model, oid, *a, **k):  # noqa: ANN001, ANN202
        return agents.get(oid)

    db.get = AsyncMock(side_effect=_get)
    db.scalar = AsyncMock(return_value=child_has_children)
    db.execute = AsyncMock(return_value=_Rows([]))
    return db


@pytest.mark.asyncio
async def test_sync_rejects_a2a_parent() -> None:
    parent = make_agent(agent_type=AgentType.A2A)

    with pytest.raises(BadRequestError, match="A2A 互联智能体不支持平台内子智能体绑定"):
        await validate_and_sync_sub_agents(_db(), make_ctx(), parent, [(uuid4(), None, 0)])


@pytest.mark.asyncio
async def test_sync_with_empty_bindings_clears_all() -> None:
    parent = make_agent()
    db = _db()

    await validate_and_sync_sub_agents(db, make_ctx(), parent, [])

    db.execute.assert_awaited_once()
    assert "DELETE FROM agt_sub_agent_bindings" in str(db.execute.await_args.args[0])
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_sync_allows_clearing_for_a2a_parent() -> None:
    # custom→a2a 改类型时需在同一请求里解绑，清空必须放行
    parent = make_agent(agent_type=AgentType.A2A)
    db = _db()

    await validate_and_sync_sub_agents(db, make_ctx(), parent, [])

    db.execute.assert_awaited_once()
    assert "DELETE FROM agt_sub_agent_bindings" in str(db.execute.await_args.args[0])


@pytest.mark.asyncio
async def test_sync_rejects_self_reference() -> None:
    parent = make_agent()

    with pytest.raises(BadRequestError, match="不能将智能体绑定为自身的子智能体"):
        await validate_and_sync_sub_agents(_db(), make_ctx(), parent, [(parent.id, None, 0)])


@pytest.mark.asyncio
async def test_sync_rejects_cycle() -> None:
    parent = make_agent()

    with patch.object(mod, "_would_create_cycle", AsyncMock(return_value=True)), pytest.raises(BadRequestError, match="循环依赖"):
        await validate_and_sync_sub_agents(_db(), make_ctx(), parent, [(uuid4(), None, 0)])


@pytest.mark.asyncio
async def test_sync_rejects_missing_child() -> None:
    parent = make_agent()

    with pytest.raises(NotFoundError):
        await validate_and_sync_sub_agents(_db(), make_ctx(), parent, [(uuid4(), None, 0)])


@pytest.mark.asyncio
async def test_sync_rejects_child_from_other_tenant() -> None:
    parent = make_agent()
    child = make_agent(tenant_id=uuid4())

    with pytest.raises(NotFoundError):
        await validate_and_sync_sub_agents(_db(agents={child.id: child}), make_ctx(), parent, [(child.id, None, 0)])


@pytest.mark.asyncio
async def test_sync_rejects_a2a_child() -> None:
    parent = make_agent()
    child = make_agent(agent_type=AgentType.A2A, name="外部")

    with pytest.raises(BadRequestError, match="为 A2A 互联智能体"):
        await validate_and_sync_sub_agents(_db(agents={child.id: child}), make_ctx(), parent, [(child.id, None, 0)])


@pytest.mark.asyncio
async def test_sync_rejects_disabled_child() -> None:
    parent = make_agent()
    child = make_agent(status=AgentStatus.DISABLED, name="停用者")

    with pytest.raises(BadRequestError, match="未启用"):
        await validate_and_sync_sub_agents(_db(agents={child.id: child}), make_ctx(), parent, [(child.id, None, 0)])


@pytest.mark.asyncio
async def test_sync_rejects_second_level_nesting() -> None:
    parent = make_agent()
    child = make_agent(name="已委派者")

    with pytest.raises(BadRequestError, match="仅支持一层委派"):
        await validate_and_sync_sub_agents(_db(agents={child.id: child}, child_has_children=uuid4()), make_ctx(), parent, [(child.id, None, 0)])


@pytest.mark.asyncio
async def test_sync_replaces_bindings_in_order() -> None:
    parent = make_agent()
    a, b = make_agent(), make_agent()
    db = _db(agents={a.id: a, b.id: b})

    await validate_and_sync_sub_agents(db, make_ctx(), parent, [(a.id, "retrieval", 0), (b.id, None, 2)])

    assert "DELETE FROM agt_sub_agent_bindings" in str(db.execute.await_args.args[0])
    rows = [c.args[0] for c in db.add.call_args_list]
    assert [(r.child_agent_id, r.role_hint, r.sort_order) for r in rows] == [(a.id, "retrieval", 0), (b.id, None, 2)]
    assert all(r.parent_agent_id == parent.id for r in rows)


# ── 查询与解绑 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_bindings_orders_by_sort_order_and_preloads_child() -> None:
    parent_id = uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows([AgentSubAgentBinding(parent_agent_id=parent_id, child_agent_id=uuid4())]))

    rows = await list_sub_agent_bindings(db, parent_id)

    assert len(rows) == 1
    stmt = db.execute.await_args.args[0]
    sql = " ".join(str(stmt).split())
    assert "agt_sub_agent_bindings.parent_agent_id = " in sql
    assert "ORDER BY agt_sub_agent_bindings.sort_order ASC" in sql


@pytest.mark.asyncio
async def test_unlink_without_conditions_is_noop() -> None:
    db = AsyncMock()

    await unlink_sub_agent_bindings(db)

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlink_filters_by_parent_and_or_child() -> None:
    parent_id, child_id = uuid4(), uuid4()

    for kwargs, expected in (
        ({"parent_agent_id": parent_id}, ["parent_agent_id"]),
        ({"child_agent_id": child_id}, ["child_agent_id"]),
        ({"parent_agent_id": parent_id, "child_agent_id": child_id}, ["parent_agent_id", "child_agent_id"]),
    ):
        db = AsyncMock()
        await unlink_sub_agent_bindings(db, **kwargs)
        sql = str(db.execute.await_args.args[0])
        assert "DELETE FROM agt_sub_agent_bindings" in sql
        for col in expected:
            assert col in sql
