"""智能体执行架构视图：主路径判定、决策步骤与资源聚合。

``_resolve_primary_path`` 必须与 ``AgentService.chat`` 的路由优先级一致，否则架构图
会「显示的是 RAG、实际跑的是流程」。这类漂移不会报错，只会误导排障，故逐条锁定。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import ForbiddenError, NotFoundError
from miles_core.models.agent import Agent, AgentStatus, AgentType
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.services import architecture as mod
from miles_portal.tenant.agents.services.architecture import (
    AgentArchitectureService,
    _build_decision_steps,
    _flow_is_runnable,
    _load_flow_graph,
    _resolve_primary_path,
)

TENANT = uuid4()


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
    agent = Agent(**{**defaults, **kw})
    agent.knowledge_bases = kw.get("knowledge_bases", [])
    agent.published_flow = kw.get("published_flow")
    agent.model_config = kw.get("model_config")
    return agent


def make_flow(**kw) -> SimpleNamespace:
    defaults = {"id": uuid4(), "name": "流程", "current_version": 3, "deleted_at": None, "status": "published"}
    return SimpleNamespace(**{**defaults, **kw})


# ── 流程可用性 ─────────────────────────────────────────────────


def test_flow_runnable_requires_published_flow_id() -> None:
    assert _flow_is_runnable(make_agent()) == (False, 0)


def test_flow_runnable_requires_loaded_and_live_flow() -> None:
    assert _flow_is_runnable(make_agent(published_flow_id=uuid4())) == (False, 0)

    deleted = make_flow(deleted_at=object())
    assert _flow_is_runnable(make_agent(published_flow_id=deleted.id, published_flow=deleted)) == (False, 0)


def test_flow_runnable_requires_positive_version() -> None:
    flow = make_flow(current_version=0)
    assert _flow_is_runnable(make_agent(published_flow_id=flow.id, published_flow=flow)) == (False, 0)


def test_flow_runnable_reports_current_version() -> None:
    flow = make_flow(current_version=7)
    assert _flow_is_runnable(make_agent(published_flow_id=flow.id, published_flow=flow)) == (True, 7)


@pytest.mark.asyncio
async def test_load_flow_graph_returns_dict_only() -> None:
    repo = SimpleNamespace(get_version=AsyncMock(return_value=None))
    assert await _load_flow_graph(repo, uuid4(), 1) is None

    repo.get_version = AsyncMock(return_value=SimpleNamespace(graph_json={"nodes": []}))
    assert await _load_flow_graph(repo, uuid4(), 1) == {"nodes": []}

    repo.get_version = AsyncMock(return_value=SimpleNamespace(graph_json="not-a-dict"))
    assert await _load_flow_graph(repo, uuid4(), 1) is None


# ── 主路径判定 ─────────────────────────────────────────────────


def _resolve(agent: Agent, *, bindings=False, peers=False, flow=False):
    return _resolve_primary_path(agent, has_bindings=bindings, has_peer_refs=peers, flow_runnable=flow)


def test_primary_path_a2a_host_wins_over_everything() -> None:
    agent = make_agent(agent_type=AgentType.A2A, published_flow_id=uuid4(), published_flow=make_flow())

    assert _resolve(agent, bindings=True, peers=True, flow=True) == "a2a_host"


def test_primary_path_subagent_before_a2a_and_flow() -> None:
    assert _resolve(make_agent(), bindings=True, peers=True, flow=True) == "subagent_orchestration"


def test_primary_path_a2a_augmented_before_flow() -> None:
    assert _resolve(make_agent(), peers=True, flow=True) == "a2a_augmented"


def test_primary_path_flow_before_kb_branches() -> None:
    agent = make_agent(knowledge_bases=[SimpleNamespace(id=uuid4(), name="kb")], model_config_id=uuid4())

    assert _resolve(agent, flow=True) == "flow"


def test_primary_path_tool_calling_requires_flag_and_model() -> None:
    flagged = make_agent(config={"enable_tool_calling": True}, model_config_id=uuid4())
    assert _resolve(flagged) == "tool_calling"

    no_model = make_agent(config={"enable_tool_calling": True})
    assert _resolve(no_model) == "direct"


def test_primary_path_direct_without_kb_or_tools() -> None:
    assert _resolve(make_agent()) == "direct"


def test_primary_path_rag_graph_vs_legacy_by_langgraph_predicate() -> None:
    kb = SimpleNamespace(id=uuid4(), name="kb")
    agent = make_agent(knowledge_bases=[kb], model_config_id=uuid4(), model_config=SimpleNamespace(id=uuid4(), name="m"))

    with patch.object(mod, "should_use_langgraph_rag", lambda *_a, **_k: True):
        assert _resolve(agent) == "rag_graph"
    with patch.object(mod, "should_use_langgraph_rag", lambda *_a, **_k: False):
        assert _resolve(agent) == "rag_legacy"


def test_primary_path_rag_retrieve_only_without_model() -> None:
    kb = SimpleNamespace(id=uuid4(), name="kb")

    assert _resolve(make_agent(knowledge_bases=[kb])) == "rag_retrieve_only"
    # 只有 id、未加载关联对象时同样退化
    assert _resolve(make_agent(knowledge_bases=[kb], model_config_id=uuid4())) == "rag_retrieve_only"


# ── 决策步骤 ───────────────────────────────────────────────────


def _steps(agent: Agent, primary, **kw) -> dict[str, SimpleNamespace]:
    return {
        s.id: s
        for s in _build_decision_steps(
            agent,
            has_bindings=kw.get("bindings", False),
            has_peer_refs=kw.get("peers", False),
            flow_runnable=kw.get("flow", False),
            primary=primary,
        )
    }


def test_decision_steps_mark_primary_branch_active() -> None:
    steps = _steps(make_agent(), "a2a_host")

    assert steps["a2a_host"].active is True
    assert steps["entry"].active is False
    assert steps["subagent"].active is False
    # 未命中上游分支时补一条灰显兜底
    assert steps["rag_fallback"].active is False


def test_decision_steps_subagent_active_and_stale_hints_marked() -> None:
    steps = _steps(make_agent(), "subagent_orchestration", bindings=True, peers=False, flow=False)

    assert steps["subagent"].active is True
    assert steps["subagent"].description == "已绑定子智能体"
    assert steps["a2a_augmented"].description.endswith("（未配置）")
    assert steps["flow"].description.endswith("（未绑定或未发布）")


def test_decision_steps_no_kb_branch_for_tool_and_direct() -> None:
    for primary in ("tool_calling", "direct"):
        steps = _steps(make_agent(), primary)
        assert steps["no_kb"].active is True
        assert steps["no_kb"].description == "工具调用或直连大模型"


def test_decision_steps_rag_descriptions_include_kb_count() -> None:
    kbs = [SimpleNamespace(id=uuid4(), name="a"), SimpleNamespace(id=uuid4(), name="b")]
    agent = make_agent(knowledge_bases=kbs)

    assert _steps(agent, "rag_graph")["rag"].description == "已绑定 2 个知识库 · LangGraph"
    assert _steps(agent, "rag_legacy")["rag"].description == "已绑定 2 个知识库 · 线性 RAG"
    assert _steps(agent, "rag_retrieve_only")["rag"].description == "已绑定 2 个知识库 · 未配置大模型"


def test_decision_steps_flow_branch_has_no_stale_suffix_when_runnable() -> None:
    steps = _steps(make_agent(), "flow", flow=True)

    assert steps["flow"].active is True
    assert steps["flow"].description == "已发布流程版本可执行"


# ── overview ───────────────────────────────────────────────────


def _service(monkeypatch, agent, *, bindings=None, peers=None, graph=None) -> SimpleNamespace:
    """装配 service 与替身；模块级依赖用 monkeypatch 打，作用域覆盖整个用例。"""
    db = AsyncMock()
    svc = AgentArchitectureService(db, make_ctx())
    svc._repo = SimpleNamespace(get_detail=AsyncMock(return_value=agent))
    svc._flow_repo = SimpleNamespace(get_version=AsyncMock(return_value=SimpleNamespace(graph_json=graph) if graph else None))
    monkeypatch.setattr(mod, "list_sub_agent_bindings", AsyncMock(return_value=bindings or []))
    monkeypatch.setattr(mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=peers or []))
    return SimpleNamespace(svc=svc, repo=svc._repo, flow_repo=svc._flow_repo)


@pytest.mark.asyncio
async def test_overview_rejects_missing_deleted_and_foreign_agent(monkeypatch) -> None:
    svc = _service(monkeypatch, None).svc
    with pytest.raises(NotFoundError):
        await svc.overview(uuid4())

    deleted = make_agent()
    deleted.deleted_at = object()
    with pytest.raises(NotFoundError):
        await _service(monkeypatch, deleted).svc.overview(deleted.id)

    foreign = make_agent(tenant_id=uuid4())
    with pytest.raises(ForbiddenError):
        await _service(monkeypatch, foreign).svc.overview(foreign.id)


@pytest.mark.asyncio
async def test_overview_assembles_attachments_and_labels(monkeypatch) -> None:
    kb = SimpleNamespace(id=uuid4(), name="知识库")
    model = SimpleNamespace(id=uuid4(), name="gpt-x")
    child = SimpleNamespace(id=uuid4(), name="子智能体")
    binding = SimpleNamespace(child_agent_id=child.id, child_agent=child, role_hint="retrieval")
    orphan_binding = SimpleNamespace(child_agent_id=uuid4(), child_agent=None, role_hint=None)
    peer = SimpleNamespace(id=uuid4(), name="对端")
    peer_ref = SimpleNamespace(peer_id=peer.id, peer=peer, role_hint="summary", enabled=True)
    orphan_peer_ref = SimpleNamespace(peer_id=uuid4(), peer=None, role_hint=None, enabled=False)
    agent = make_agent(knowledge_bases=[kb], model_config=model, model_config_id=model.id)

    harness = _service(monkeypatch, agent, bindings=[binding, orphan_binding], peers=[peer_ref, orphan_peer_ref])
    out = await harness.svc.overview(agent.id)

    assert out.agent_id == str(agent.id)
    assert out.primary_path == "subagent_orchestration"
    assert out.primary_path_label == "内部协同"
    assert out.attachments.model.id == str(model.id)
    assert [k.name for k in out.attachments.kbs] == ["知识库"]
    assert [s.name for s in out.attachments.sub_agents] == ["子智能体", str(orphan_binding.child_agent_id)]
    assert [p.name for p in out.attachments.a2a_peers] == ["对端", str(orphan_peer_ref.peer_id)]
    assert out.attachments.a2a_peers[1].enabled is False
    assert out.attachments.flow is None
    assert out.flow_graph is None


@pytest.mark.asyncio
async def test_overview_includes_flow_ref_and_graph_when_runnable(monkeypatch) -> None:
    flow = make_flow(current_version=4)
    agent = make_agent(published_flow_id=flow.id, published_flow=flow)
    graph = {"nodes": [{"id": "n1"}], "edges": []}

    out = await _service(monkeypatch, agent, graph=graph).svc.overview(agent.id)

    assert out.primary_path == "flow"
    assert out.attachments.flow.id == str(flow.id)
    assert out.attachments.flow.version == 4
    assert out.attachments.flow.status == "published"
    assert out.attachments.flow.is_runtime_path is True
    assert out.flow_graph == graph


@pytest.mark.asyncio
async def test_overview_skips_flow_ref_when_flow_deleted(monkeypatch) -> None:
    flow = make_flow(deleted_at=object())
    agent = make_agent(published_flow_id=flow.id, published_flow=flow)

    out = await _service(monkeypatch, agent, graph={"nodes": []}).svc.overview(agent.id)

    assert out.attachments.flow is None
    assert out.flow_graph is None
    assert out.attachments.flow is None


@pytest.mark.asyncio
async def test_overview_reports_flow_version_for_unversioned_flow(monkeypatch) -> None:
    """版本号 <=0 时回退到 current_version，graph 不再加载。"""
    flow = make_flow(current_version=0)
    agent = make_agent(published_flow_id=flow.id, published_flow=flow)

    harness = _service(monkeypatch, agent, graph={"nodes": []})
    out = await harness.svc.overview(agent.id)

    assert out.attachments.flow.version == 0
    assert out.flow_graph is None
    harness.flow_repo.get_version.assert_not_awaited()
