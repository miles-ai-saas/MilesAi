"""智能体输出序列化：KB 路由判定、子智能体/A2A 对端列表映射与详情装配。

``agent_out`` 是详情与列表的唯一出口，字段漏填或对端路由取错（A2A 宿主 vs 自建）
在前端表现为"绑定了但不显示"，比较隐蔽。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schemas.tag import TagRefOut
from miles_core.models.agent import Agent, AgentStatus, AgentType
from miles_portal.tenant.agents.schemas.agent import A2aPeerRefOut, SubAgentRefOut
from miles_portal.tenant.agents.services.agent import serialization as mod
from miles_portal.tenant.agents.services.agent.serialization import (
    _a2a_peers_out_from_rows,
    _sub_agents_out,
    agent_out,
    should_use_tools_with_kb,
)

TENANT = uuid4()


def make_agent(**kw) -> Agent:
    """纯属性替身：避免把非 ORM 对象塞进 relationship 触发 SQLAlchemy 事件。"""
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "agent",
        "agent_type": AgentType.CUSTOM,
        "status": AgentStatus.ENABLED,
        "config": {},
        "system_prompt": None,
        "prompt_template_id": None,
        "model_config_id": None,
        "published_flow_id": None,
        "category_id": None,
        "description": None,
        "knowledge_bases": [],
        "sub_agent_bindings": [],
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    return SimpleNamespace(**{**defaults, **kw})  # type: ignore[return-value]


# ── RAG / tool 路由 ────────────────────────────────────────────


@pytest.mark.parametrize("flag", ["enable_tool_calling", "enable_generative_tools"])
def test_should_use_tools_with_kb_true_when_any_tool_flag_on(flag: str) -> None:
    agent = make_agent(config={flag: True}, model_config_id=uuid4())

    assert should_use_tools_with_kb(agent, ["kb-1"]) is True


@pytest.mark.parametrize(
    ("kb_ids", "model_config_id", "config"),
    [
        ([], uuid4(), {"enable_tool_calling": True}),
        (["kb-1"], None, {"enable_tool_calling": True}),
        (["kb-1"], uuid4(), {}),
        (["kb-1"], uuid4(), {"enable_tool_calling": False}),
        (["kb-1"], uuid4(), None),
        (["kb-1"], uuid4(), ["not", "a", "dict"]),
    ],
)
def test_should_use_tools_with_kb_false_when_any_precondition_missing(kb_ids, model_config_id, config) -> None:
    agent = make_agent(config=config, model_config_id=model_config_id)

    assert should_use_tools_with_kb(agent, kb_ids) is False


# ── 子智能体 / A2A 对端映射 ─────────────────────────────────────


def test_sub_agents_out_sorted_and_skips_missing_child() -> None:
    first, second = uuid4(), uuid4()
    agent = make_agent(
        sub_agent_bindings=[
            SimpleNamespace(sort_order=1, role_hint="writer", child_agent=None),
            SimpleNamespace(
                sort_order=2,
                role_hint=None,
                child_agent=SimpleNamespace(id=second, name="乙", status=AgentStatus.DISABLED, description=None),
            ),
            SimpleNamespace(
                sort_order=0,
                role_hint="retrieval",
                child_agent=SimpleNamespace(id=first, name="甲", status=AgentStatus.ENABLED, description="描述"),
            ),
        ]
    )

    refs = _sub_agents_out(agent)

    assert [r.id for r in refs] == [first, second]
    assert refs[0] == SubAgentRefOut(id=first, name="甲", role_hint="retrieval", status=AgentStatus.ENABLED, description="描述")


def test_sub_agents_out_empty_without_bindings() -> None:
    assert _sub_agents_out(make_agent()) == []


def test_a2a_peers_out_maps_fields_and_skips_missing_peer() -> None:
    peer_id = uuid4()
    refs = [
        SimpleNamespace(
            role_hint="核对",
            trigger_keywords=["a", 1],
            enabled=False,
            peer=SimpleNamespace(
                id=peer_id,
                name="对端",
                status=AgentStatus.ENABLED,
                card_display_name="卡片",
                agent_card_url="http://x",
            ),
        ),
        SimpleNamespace(role_hint=None, trigger_keywords=[], enabled=True, peer=None),
        SimpleNamespace(
            role_hint=None,
            trigger_keywords="不是列表",
            enabled=True,
            peer=SimpleNamespace(
                id=uuid4(),
                name="对端2",
                status=AgentStatus.DISABLED,
                card_display_name=None,
                agent_card_url=None,
            ),
        ),
    ]

    out = _a2a_peers_out_from_rows(refs)

    assert len(out) == 2
    assert out[0] == A2aPeerRefOut(
        id=peer_id,
        name="对端",
        role_hint="核对",
        trigger_keywords=["a", "1"],
        enabled=False,
        status="enabled",
        card_display_name="卡片",
        agent_card_url="http://x",
    )
    # 非列表的 keywords 退化为空列表，而不是把字符串逐字符展开
    assert out[1].trigger_keywords == []


# ── agent_out ─────────────────────────────────────────────────


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(mod, "list_host_peer_bindings", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "list_all_agent_a2a_peer_refs", AsyncMock(return_value=[]))
    return SimpleNamespace(db=AsyncMock())


@pytest.mark.asyncio
async def test_agent_out_uses_host_bindings_for_a2a(svc, monkeypatch) -> None:
    host = AsyncMock(return_value=[])
    peer = AsyncMock(return_value=[])
    monkeypatch.setattr(mod, "list_host_peer_bindings", host)
    monkeypatch.setattr(mod, "list_all_agent_a2a_peer_refs", peer)
    agent = make_agent(agent_type=AgentType.A2A)

    await agent_out(svc, agent)

    host.assert_awaited_once_with(svc.db, agent.id)
    peer.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_out_uses_peer_refs_for_custom(svc, monkeypatch) -> None:
    host = AsyncMock(return_value=[])
    peer = AsyncMock(return_value=[])
    monkeypatch.setattr(mod, "list_host_peer_bindings", host)
    monkeypatch.setattr(mod, "list_all_agent_a2a_peer_refs", peer)
    agent = make_agent(agent_type=AgentType.CUSTOM)

    await agent_out(svc, agent)

    peer.assert_awaited_once_with(svc.db, agent.id)
    host.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_out_fills_relations_and_defaults(svc) -> None:
    category_id = uuid4()
    kb = SimpleNamespace(id=uuid4())
    tag = TagRefOut(id=uuid4(), name="重要", slug="important")
    agent = make_agent(category_id=category_id, knowledge_bases=[kb], config=None)

    out = await agent_out(svc, agent, category_names={category_id: "客服"}, tag_refs=[tag])

    assert out.category_name == "客服"
    assert out.tags == [tag]
    assert out.kb_ids == [kb.id]
    assert out.sub_agents == []
    assert out.a2a_peers == []
    assert out.config == {}
    assert out.created_at == agent.created_at


@pytest.mark.asyncio
async def test_agent_out_leaves_category_name_none(svc) -> None:
    # 无分类 → None；有分类但映射缺失 → 也是 None（不抛 KeyError）
    none_cat = make_agent(category_id=None)
    assert (await agent_out(svc, none_cat, category_names={uuid4(): "x"})).category_name is None

    orphan = make_agent(category_id=uuid4())
    assert (await agent_out(svc, orphan, category_names={})).category_name is None
