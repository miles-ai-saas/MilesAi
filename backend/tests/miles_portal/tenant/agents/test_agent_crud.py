"""智能体 CRUD：创建/更新的绑定同步编排、详情装配、删除级联与打包导出。

create/update 里串了 KB 绑定、子智能体、A2A 对端、标签四条同步链路，漏一条的结果
是"接口 200 但绑定没生效"，只能靠翻库发现，故把编排顺序与分支逐个锁死。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_core.models.agent import Agent, AgentStatus, AgentType
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.agent import (
    A2aPeerRefIn,
    AgentCreate,
    AgentPackage,
    AgentUpdate,
    SubAgentBindingIn,
)
from miles_portal.tenant.agents.services import agent as agent_pkg  # noqa: F401
from miles_portal.tenant.agents.services.agent import crud as mod
from miles_portal.tenant.agents.services.agent.crud import AgentCrudMixin

TENANT = uuid4()


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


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
        "system_prompt": None,
        "prompt_template_id": None,
        "category_id": None,
    }
    agent = Agent(**{**defaults, **kw})
    agent.knowledge_bases = kw.get("knowledge_bases", [])
    agent.sub_agent_bindings = kw.get("sub_agent_bindings", [])
    return agent


@pytest.fixture
def harness(monkeypatch):
    """装配 mixin + repo 替身；模块级依赖统一打桩（类型校验也打桩）。"""
    return _build_harness(monkeypatch, stub_validate=True)


@pytest.fixture
def harness_real_validate(monkeypatch):
    """保留真实的 ``validate_agent_type_constraints``，用于验证传参口径。"""
    return _build_harness(monkeypatch, stub_validate=False)


def _build_harness(monkeypatch, *, stub_validate: bool):
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows([]))
    db.get = AsyncMock(return_value=None)

    svc = AgentCrudMixin(db, make_ctx())
    repo = SimpleNamespace(
        get_detail=AsyncMock(return_value=None),
        create=AsyncMock(),
        update_fields=AsyncMock(),
        replace_kb_bindings=AsyncMock(),
        list_page=AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10)),
    )
    svc.repo = repo

    stubs = SimpleNamespace(
        agent_out=AsyncMock(return_value="OUT"),
        get_refs_map=AsyncMock(return_value={}),
        get_category_name_map=AsyncMock(return_value={}),
        replace_entity_tags=AsyncMock(),
        clear_entity_tags=AsyncMock(),
        mark_deleted=AsyncMock(),
        before_delete_agent=AsyncMock(),
        sync_sub=AsyncMock(),
        sync_host=AsyncMock(),
        sync_peer=AsyncMock(),
        validate_category=AsyncMock(),
        validate_type=MagicMock(),
        prompt_block=AsyncMock(return_value=""),
        list_bindings=AsyncMock(return_value=[]),
        can_create=AsyncMock(),
    )

    monkeypatch.setattr(mod, "agent_out", stubs.agent_out)
    monkeypatch.setattr(mod, "get_refs_map", stubs.get_refs_map)
    monkeypatch.setattr(mod, "get_category_name_map", stubs.get_category_name_map)
    monkeypatch.setattr(mod, "replace_entity_tags", stubs.replace_entity_tags)
    monkeypatch.setattr(mod, "clear_entity_tags", stubs.clear_entity_tags)
    monkeypatch.setattr(mod, "mark_deleted", stubs.mark_deleted)
    monkeypatch.setattr(mod, "before_delete_agent", stubs.before_delete_agent)
    monkeypatch.setattr(mod, "validate_and_sync_sub_agents", stubs.sync_sub)
    monkeypatch.setattr(mod, "validate_and_sync_host_peer_bindings", stubs.sync_host)
    monkeypatch.setattr(mod, "validate_and_sync_agent_a2a_peer_refs", stubs.sync_peer)
    monkeypatch.setattr(mod, "validate_category_for_domain", stubs.validate_category)
    if stub_validate:
        monkeypatch.setattr(mod, "validate_agent_type_constraints", stubs.validate_type)
    else:
        # 包一层 spy 但真实执行，既能断言传参口径又保留校验行为
        stubs.validate_type = MagicMock(side_effect=mod.validate_agent_type_constraints)
        monkeypatch.setattr(mod, "validate_agent_type_constraints", stubs.validate_type)
    monkeypatch.setattr(mod, "build_skill_mcp_prompt_block", stubs.prompt_block)
    monkeypatch.setattr(mod, "list_sub_agent_bindings", stubs.list_bindings)

    # 函数体内延迟 import，需打在所在模块上
    import miles_portal.tenant.system.services.quota as quota

    monkeypatch.setattr(quota, "assert_can_create_agent", stubs.can_create)

    return SimpleNamespace(svc=svc, db=db, repo=repo, stubs=stubs, monkeypatch=monkeypatch)


# ── 读取 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_has_no_db_access(harness) -> None:
    meta = await harness.svc.get_meta()

    assert meta is not None
    harness.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_system_prompt_prefers_explicit_prompt(harness) -> None:
    agent = make_agent(system_prompt="  自定义人设  ")

    assert await harness.svc.resolve_system_prompt(agent) == "自定义人设"


@pytest.mark.asyncio
async def test_resolve_system_prompt_appends_skill_block(harness) -> None:
    harness.stubs.prompt_block.return_value = "技能块"
    agent = make_agent(system_prompt="人设")

    assert await harness.svc.resolve_system_prompt(agent) == "人设\n\n技能块"


@pytest.mark.asyncio
async def test_resolve_system_prompt_uses_active_template(harness) -> None:
    tpl_id = uuid4()
    harness.db.get = AsyncMock(return_value=SimpleNamespace(content="模板内容", is_active=True, deleted_at=None))
    agent = make_agent(prompt_template_id=tpl_id)

    assert await harness.svc.resolve_system_prompt(agent) == "模板内容"
    harness.db.get.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tpl",
    [
        None,
        SimpleNamespace(content="停用模板", is_active=False, deleted_at=None),
        SimpleNamespace(content="已删模板", is_active=True, deleted_at=object()),
    ],
)
async def test_resolve_system_prompt_falls_back_to_default(harness, tpl) -> None:
    harness.db.get = AsyncMock(return_value=tpl)

    assert await harness.svc.resolve_system_prompt(make_agent(prompt_template_id=uuid4())) == ("你是企业智能助手，请准确、简洁地回答用户问题。")


@pytest.mark.asyncio
async def test_resolve_system_prompt_default_without_prompt_or_template(harness) -> None:
    assert await harness.svc.resolve_system_prompt(make_agent()) == "你是企业智能助手，请准确、简洁地回答用户问题。"
    harness.db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_agent_or_raise_rejects_missing_deleted_foreign(harness) -> None:
    with pytest.raises(NotFoundError):
        await harness.svc.get_agent_or_raise(uuid4())

    deleted = make_agent()
    deleted.deleted_at = object()
    harness.repo.get_detail = AsyncMock(return_value=deleted)
    with pytest.raises(NotFoundError):
        await harness.svc.get_agent_or_raise(deleted.id)

    harness.repo.get_detail = AsyncMock(return_value=make_agent(tenant_id=uuid4()))
    with pytest.raises(ForbiddenError):
        await harness.svc.get_agent_or_raise(uuid4())


@pytest.mark.asyncio
async def test_list_agents_filters_and_eager_loads(harness) -> None:
    agent = make_agent(category_id=uuid4())
    harness.repo.list_page = AsyncMock(return_value=PageResult(items=[agent], total=1, page=1, size=10))
    harness.stubs.get_category_name_map.return_value = {agent.category_id: "客服"}
    harness.stubs.get_refs_map.return_value = {agent.id: ["tag"]}

    page = await harness.svc.list_agents(PageParams(page=1, size=10), agent_type=AgentType.CUSTOM, category_id=agent.category_id, tag_ids=[uuid4()])

    assert page.total == 1
    kwargs = harness.repo.list_page.await_args.kwargs
    filters_sql = " ".join(str(f) for f in kwargs["filters"])
    assert "agt_agents.agent_type = " in filters_sql
    assert "agt_agents.category_id = " in filters_sql
    # 子智能体绑定必须与父级一起 eager load，否则列表退化成 N+1
    paths = " ".join(repr(o.path) for o in kwargs["options"])
    assert "knowledge_bases" in paths
    assert "sub_agent_bindings" in paths
    harness.stubs.agent_out.assert_awaited_once()
    assert harness.stubs.agent_out.await_args.kwargs["category_names"] == {agent.category_id: "客服"}


@pytest.mark.asyncio
async def test_get_agent_returns_serialized_detail(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)

    assert await harness.svc.get_agent(agent.id) == "OUT"
    harness.stubs.agent_out.assert_awaited_once()


# ── 创建 ───────────────────────────────────────────────────────


def _create_body(**kw) -> AgentCreate:
    defaults = {"name": "新智能体"}
    return AgentCreate(**{**defaults, **kw})


@pytest.mark.asyncio
async def test_create_agent_blocks_on_quota(harness) -> None:
    harness.stubs.can_create.side_effect = ForbiddenError("智能体数量已达上限")

    with pytest.raises(ForbiddenError, match="上限"):
        await harness.svc.create_agent(_create_body())

    harness.repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_agent_persists_core_fields_and_validates_type(harness) -> None:
    created = make_agent()
    harness.repo.create = AsyncMock(return_value=created)
    harness.repo.get_detail = AsyncMock(return_value=created)

    await harness.svc.create_agent(_create_body(name="客服", system_prompt="人设"))

    kwargs = harness.repo.create.await_args.kwargs
    assert kwargs["tenant_id"] == TENANT
    assert kwargs["name"] == "客服"
    assert kwargs["status"] == AgentStatus.ENABLED
    assert harness.stubs.validate_type.call_count == 1
    assert harness.stubs.validate_type.call_args.kwargs["is_create"] is True
    assert harness.stubs.validate_category.await_args.args[1] is None


@pytest.mark.asyncio
async def test_create_agent_syncs_kb_tags_and_reloads(harness) -> None:
    created = make_agent()
    kb_id, tag_id = uuid4(), uuid4()
    harness.repo.create = AsyncMock(return_value=created)
    harness.repo.get_detail = AsyncMock(return_value=created)
    harness.stubs.get_refs_map.return_value = {created.id: ["t"]}

    await harness.svc.create_agent(_create_body(kb_ids=[kb_id], tag_ids=[tag_id]))

    harness.repo.replace_kb_bindings.assert_awaited_once_with(created.id, [kb_id], tenant_id=TENANT)
    harness.stubs.replace_entity_tags.assert_awaited_once()
    # 刷新后重新走 get_agent_or_raise，保证返回体带齐关联
    assert harness.db.refresh.await_args.args[1] == ["knowledge_bases", "sub_agent_bindings"]


@pytest.mark.asyncio
async def test_create_agent_without_kb_or_tags_skips_sync(harness) -> None:
    created = make_agent()
    harness.repo.create = AsyncMock(return_value=created)
    harness.repo.get_detail = AsyncMock(return_value=created)

    await harness.svc.create_agent(_create_body())

    harness.repo.replace_kb_bindings.assert_not_awaited()
    harness.stubs.replace_entity_tags.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_agent_sub_agents_enable_planner(harness) -> None:
    created = make_agent()
    harness.repo.create = AsyncMock(return_value=created)
    harness.repo.get_detail = AsyncMock(return_value=created)
    child = uuid4()

    await harness.svc.create_agent(_create_body(sub_agents=[SubAgentBindingIn(child_agent_id=child, role_hint="retrieval")]))

    assert created.config["planner"] == "deepagents"
    assert created.config["runtime_mode"] == "autonomous"
    harness.stubs.sync_sub.assert_awaited_once()
    assert harness.stubs.sync_sub.await_args.args[3] == [(child, "retrieval", 0)]


@pytest.mark.asyncio
async def test_create_agent_routes_a2a_peers_by_type(harness) -> None:
    peer = A2aPeerRefIn(peer_id=uuid4())

    for agent_type, sync in ((AgentType.A2A, "sync_host"), (AgentType.CUSTOM, "sync_peer")):
        created = make_agent(agent_type=agent_type)
        harness.repo.create = AsyncMock(return_value=created)
        harness.repo.get_detail = AsyncMock(return_value=created)
        harness.stubs.sync_host.reset_mock()
        harness.stubs.sync_peer.reset_mock()

        await harness.svc.create_agent(_create_body(agent_type=agent_type, a2a_peers=[peer]))

        assert getattr(harness.stubs, sync).await_count == 1, agent_type


# ── 更新 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_agent_only_sends_provided_fields(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)

    await harness.svc.update_agent(agent.id, AgentUpdate(name="改名"))

    fields = harness.repo.update_fields.await_args.args[1]
    assert fields == {"name": "改名"}


@pytest.mark.asyncio
async def test_update_agent_validates_category_only_when_present(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)
    category_id = uuid4()

    await harness.svc.update_agent(agent.id, AgentUpdate(name="x"))
    harness.stubs.validate_category.assert_not_awaited()

    await harness.svc.update_agent(agent.id, AgentUpdate(category_id=category_id))
    assert harness.stubs.validate_category.await_args.args[1] == category_id


@pytest.mark.asyncio
async def test_update_agent_replaces_kb_only_when_supplied(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)

    await harness.svc.update_agent(agent.id, AgentUpdate(name="x"))
    harness.repo.replace_kb_bindings.assert_not_awaited()

    await harness.svc.update_agent(agent.id, AgentUpdate(kb_ids=[]))
    harness.repo.replace_kb_bindings.assert_awaited_once_with(agent.id, [], tenant_id=TENANT)


@pytest.mark.asyncio
async def test_update_agent_syncs_sub_agents_and_planner(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)
    child = uuid4()

    await harness.svc.update_agent(agent.id, AgentUpdate(sub_agents=[SubAgentBindingIn(child_agent_id=child)]))

    assert agent.config["planner"] == "deepagents"
    harness.stubs.sync_sub.assert_awaited_once()
    assert harness.stubs.sync_sub.await_args.args[3] == [(child, None, 0)]


@pytest.mark.asyncio
async def test_update_agent_config_change_reuses_existing_bindings_flag(harness) -> None:
    agent = make_agent(config={"runtime_mode": "autonomous", "planner": "deepagents"})
    harness.repo.get_detail = AsyncMock(return_value=agent)
    harness.stubs.list_bindings.return_value = [object()]

    await harness.svc.update_agent(agent.id, AgentUpdate(config={"runtime_mode": "legacy"}))

    # 仍有子智能体 → 重新补回 planner 默认项
    assert agent.config["planner"] == "deepagents"
    harness.stubs.sync_sub.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_agent_config_change_strips_planner_without_bindings(harness) -> None:
    agent = make_agent(config={"planner": "deepagents", "runtime_mode": "autonomous"})
    harness.repo.get_detail = AsyncMock(return_value=agent)
    harness.stubs.list_bindings.return_value = []

    await harness.svc.update_agent(agent.id, AgentUpdate(config={"runtime_mode": "legacy"}))

    assert "planner" not in agent.config
    assert agent.config["runtime_mode"] == "legacy"


@pytest.mark.asyncio
async def test_update_agent_routes_a2a_peers_by_current_type(harness) -> None:
    for agent_type, sync in ((AgentType.A2A, "sync_host"), (AgentType.CUSTOM, "sync_peer")):
        agent = make_agent(agent_type=agent_type)
        harness.repo.get_detail = AsyncMock(return_value=agent)
        harness.stubs.sync_host.reset_mock()
        harness.stubs.sync_peer.reset_mock()

        await harness.svc.update_agent(agent.id, AgentUpdate(a2a_peers=[A2aPeerRefIn(peer_id=uuid4())]))

        assert getattr(harness.stubs, sync).await_count == 1, agent_type


@pytest.mark.asyncio
async def test_update_agent_replaces_tags_when_supplied(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)
    tag_id = uuid4()

    await harness.svc.update_agent(agent.id, AgentUpdate(tag_ids=[tag_id]))

    harness.stubs.replace_entity_tags.assert_awaited_once()
    assert harness.stubs.replace_entity_tags.await_args.args[4] == [tag_id]


# ── 类型切换：按生效值校验（custom → a2a） ─────────────────────


def make_plain_agent(**kw) -> SimpleNamespace:
    """类型切换用例只需字段可读，用普通对象避免 ORM 关系装配。"""
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "agent_type": AgentType.CUSTOM,
        "config": {},
        "published_flow_id": None,
        "knowledge_bases": [],
        "sub_agent_bindings": [],
        "category_id": None,
        "model_config_id": uuid4(),
    }
    return SimpleNamespace(**{**defaults, **kw})


@pytest.mark.asyncio
async def test_switch_to_a2a_rejected_when_kb_bindings_remain(harness_real_validate) -> None:
    agent = make_plain_agent(knowledge_bases=[SimpleNamespace(id=uuid4())])
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    with pytest.raises(BadRequestError, match="不支持绑定知识库"):
        await harness_real_validate.svc.update_agent(agent.id, AgentUpdate(agent_type=AgentType.A2A))

    harness_real_validate.repo.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_switch_to_a2a_rejected_when_sub_agents_remain(harness_real_validate) -> None:
    agent = make_plain_agent(sub_agent_bindings=[SimpleNamespace(child_agent_id=uuid4())])
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    with pytest.raises(BadRequestError, match="不支持绑定平台内子智能体"):
        await harness_real_validate.svc.update_agent(agent.id, AgentUpdate(agent_type=AgentType.A2A))


@pytest.mark.asyncio
async def test_switch_to_a2a_rejected_when_flow_remains(harness_real_validate) -> None:
    agent = make_plain_agent(published_flow_id=uuid4())
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    with pytest.raises(BadRequestError, match="不支持绑定可视化流程"):
        await harness_real_validate.svc.update_agent(agent.id, AgentUpdate(agent_type=AgentType.A2A))


@pytest.mark.asyncio
async def test_switch_to_a2a_allowed_when_bindings_cleared_in_same_request(harness_real_validate) -> None:
    agent = make_plain_agent(
        knowledge_bases=[SimpleNamespace(id=uuid4())],
        sub_agent_bindings=[SimpleNamespace(child_agent_id=uuid4())],
        published_flow_id=uuid4(),
    )
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    await harness_real_validate.svc.update_agent(
        agent.id,
        AgentUpdate(agent_type=AgentType.A2A, kb_ids=[], sub_agents=[], published_flow_id=None),
    )

    harness_real_validate.repo.update_fields.assert_awaited_once()
    assert harness_real_validate.repo.update_fields.await_args.args[1]["agent_type"] == AgentType.A2A


@pytest.mark.asyncio
async def test_unchanged_type_keeps_payload_only_validation(harness_real_validate) -> None:
    # 已是 custom 且库里有 KB，但本次只改名：不应因未传 kb_ids 被拦（历史数据兼容）
    agent = make_plain_agent(knowledge_bases=[SimpleNamespace(id=uuid4())])
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    await harness_real_validate.svc.update_agent(agent.id, AgentUpdate(name="改名"))

    kwargs = harness_real_validate.stubs.validate_type.call_args.kwargs
    assert kwargs["kb_ids"] is None
    assert kwargs["sub_agents"] is None


@pytest.mark.asyncio
async def test_switch_validation_uses_effective_values(harness_real_validate) -> None:
    kb_id = uuid4()
    agent = make_plain_agent(knowledge_bases=[SimpleNamespace(id=kb_id)])
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    # 只改类型不传 kb_ids：校验必须看到库里的 KB，而不是 None
    with pytest.raises(BadRequestError):
        await harness_real_validate.svc.update_agent(agent.id, AgentUpdate(agent_type=AgentType.A2A))

    kwargs = harness_real_validate.stubs.validate_type.call_args.kwargs
    assert kwargs["kb_ids"] == [kb_id]
    assert kwargs["agent_type"] == AgentType.A2A


@pytest.mark.asyncio
async def test_switch_accepts_string_agent_type(harness_real_validate) -> None:
    agent = make_plain_agent()
    harness_real_validate.repo.get_detail = AsyncMock(return_value=agent)

    await harness_real_validate.svc.update_agent(agent.id, AgentUpdate(agent_type="a2a"))

    assert harness_real_validate.stubs.validate_type.call_args.kwargs["agent_type"] == AgentType.A2A


# ── 删除与打包 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_agent_clears_dependents_before_soft_delete(harness) -> None:
    agent = make_agent()
    harness.repo.get_detail = AsyncMock(return_value=agent)
    order: list[str] = []
    harness.stubs.clear_entity_tags.side_effect = lambda *a, **k: order.append("tags")
    harness.stubs.before_delete_agent.side_effect = lambda *a, **k: order.append("cascade")
    harness.stubs.mark_deleted.side_effect = lambda *a, **k: order.append("soft_delete")

    await harness.svc.delete_agent(agent.id)

    assert order == ["tags", "cascade", "soft_delete"]


@pytest.mark.asyncio
async def test_export_package_collects_kb_ids() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows([(uuid4(),), (uuid4(),)]))
    svc = AgentCrudMixin(db, make_ctx())
    agent = make_agent(system_prompt="人设", config={"a": 1})
    svc.repo = SimpleNamespace(get_detail=AsyncMock(return_value=agent))

    pkg = await svc.export_package(agent.id)

    assert pkg.version == "1.0"
    assert len(pkg.agent.kb_ids) == 2
    assert pkg.agent.name == agent.name
    assert pkg.agent.system_prompt == "人设"
    assert pkg.agent.config == {"a": 1}


@pytest.mark.asyncio
async def test_export_package_rejects_missing_agent() -> None:
    db = AsyncMock()
    svc = AgentCrudMixin(db, make_ctx())
    svc.repo = SimpleNamespace(get_detail=AsyncMock(return_value=None))

    with pytest.raises(NotFoundError):
        await svc.export_package(uuid4())


@pytest.mark.asyncio
async def test_import_package_delegates_to_create(harness) -> None:
    agent = make_agent()
    harness.repo.create = AsyncMock(return_value=agent)
    harness.repo.get_detail = AsyncMock(return_value=agent)
    pkg = AgentPackage(agent=AgentCreate(name="导入的"))

    out = await harness.svc.import_package(pkg)

    assert out == "OUT"
    assert harness.repo.create.await_args.kwargs["name"] == "导入的"
