"""流程 CRUD（``flows/services/flow/crud.py``）边界与覆盖测试。

修复回归：
1. ``FlowUpdate.name`` 为可选字段且无长度约束：显式 ``null`` 会被写进 NOT NULL 列
   触发 IntegrityError 500；超 128 字符触发 DataError 500。现服务层统一校验/剔除。
2. ``FlowCreate.name`` 仅靠 schema 校验，纯空白名称会原样落库；现去空白后校验非空。
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_common.schemas.tag import TagRefOut
from miles_core.models.flow import Flow, FlowStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.flows.schemas.flow import FlowCreate, FlowUpdate
from miles_portal.tenant.flows.services import flow as flow_pkg
from miles_portal.tenant.flows.services.flow import FlowService
from miles_portal.tenant.flows.services.flow import crud as crud_mod

TENANT = uuid4()


def _ctx(*, tenant_id=TENANT, is_superuser=False):
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="u",
        is_superuser=is_superuser,
        permissions=frozenset(["flow:write"]),
    )


def _flow(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "RAG",
        "description": "desc",
        "status": FlowStatus.DRAFT,
        "current_version": 1,
        "created_at": datetime.now(UTC),
        "deleted_at": None,
    }
    data.update(over)
    return Flow(**data)


def _service(ctx=None, db=None):
    db = db or AsyncMock()
    svc = FlowService(db, ctx or _ctx())
    return svc, db


# ------------------------------------------------------------------ meta/templates


@pytest.mark.asyncio
async def test_get_meta_and_list_templates_do_not_query_db():
    svc, db = _service()

    meta = await svc.get_meta()
    templates = await svc.list_templates()

    assert meta is not None
    assert templates.items
    db.execute.assert_not_awaited()


# -------------------------------------------------------------------- list_flows


@pytest.mark.asyncio
async def test_list_flows_returns_tags_map_and_applies_tenant_filter(monkeypatch):
    svc, _ = _service()
    flow = _flow()
    svc.repo.list_page = AsyncMock(return_value=PageResult(items=[flow], total=1, page=1, size=10))
    refs = {flow.id: [TagRefOut(id=uuid4(), name="tag", slug="t")]}
    get_refs = AsyncMock(return_value=refs)
    monkeypatch.setattr(crud_mod, "get_refs_map", get_refs)

    out = await svc.list_flows(PageParams(page=1, size=10))

    assert out.total == 1 and out.items[0].id == flow.id
    get_refs.assert_awaited_once()
    filters = svc.repo.list_page.await_args.kwargs["filters"]
    assert len(filters) == 1  # 仅租户过滤，无标签子查询


@pytest.mark.asyncio
async def test_list_flows_with_tag_ids_adds_subquery_filter(monkeypatch):
    svc, _ = _service()
    svc.repo.list_page = AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10))
    monkeypatch.setattr(crud_mod, "get_refs_map", AsyncMock(return_value={}))

    await svc.list_flows(PageParams(page=1, size=10), tag_ids=[uuid4()])

    filters = svc.repo.list_page.await_args.kwargs["filters"]
    assert len(filters) == 2  # 租户过滤 + 标签 IN 子查询


# ------------------------------------------------------------------ get_flow


@pytest.mark.asyncio
async def test_get_flow_returns_mapped_tags(monkeypatch):
    svc, _ = _service()
    flow = _flow()
    svc.repo.get_by_id = AsyncMock(return_value=flow)
    monkeypatch.setattr(crud_mod, "get_refs_map", AsyncMock(return_value={flow.id: []}))

    out = await svc.get_flow(flow.id)

    assert out.id == flow.id and out.tags == []


@pytest.mark.asyncio
async def test_get_flow_missing_or_soft_deleted_raises_not_found():
    svc, _ = _service()
    svc.repo.get_by_id = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError, match="流程不存在"):
        await svc.get_flow(uuid4())

    svc.repo.get_by_id = AsyncMock(return_value=_flow(deleted_at=datetime.now(UTC)))
    with pytest.raises(NotFoundError, match="流程不存在"):
        await svc.get_flow(uuid4())


@pytest.mark.asyncio
async def test_get_flow_foreign_tenant_forbidden_for_regular_user():
    svc, _ = _service(ctx=_ctx(tenant_id=uuid4()))
    svc.repo.get_by_id = AsyncMock(return_value=_flow())

    with pytest.raises(ForbiddenError):
        await svc.get_flow(uuid4())


# ----------------------------------------------------------------- create_flow


@pytest.mark.asyncio
async def test_create_flow_without_tags_trims_name_and_saves_version(monkeypatch):
    svc, db = _service()
    flow = _flow(name="RAG")
    svc.repo.create = AsyncMock(return_value=flow)
    svc._save_version = AsyncMock()
    monkeypatch.setattr(
        "miles_portal.tenant.system.services.quota.assert_can_create_flow",
        AsyncMock(),
    )
    replace = AsyncMock()
    monkeypatch.setattr(crud_mod, "replace_entity_tags", replace)
    monkeypatch.setattr(crud_mod, "get_refs_map", AsyncMock(return_value={}))

    out = await svc.create_flow(FlowCreate(name="  RAG  ", description="d"))

    assert out.name == "RAG"
    assert svc.repo.create.await_args.kwargs["name"] == "RAG"
    replace.assert_not_awaited()
    svc._save_version.assert_awaited_once()
    db.flush.assert_awaited()
    db.refresh.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_name", ["   ", "", "x" * 129])
async def test_create_flow_rejects_blank_or_too_long_name(monkeypatch, bad_name):
    svc, _ = _service()
    monkeypatch.setattr(
        "miles_portal.tenant.system.services.quota.assert_can_create_flow",
        AsyncMock(),
    )
    svc.repo.create = AsyncMock()

    body = FlowCreate.model_construct(name=bad_name, description=None, tag_ids=[], graph_json={"nodes": [], "edges": []})
    with pytest.raises(BadRequestError, match="流程名称"):
        await svc.create_flow(body)

    svc.repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_flow_rejects_non_string_name(monkeypatch):
    svc, _ = _service()
    monkeypatch.setattr(
        "miles_portal.tenant.system.services.quota.assert_can_create_flow",
        AsyncMock(),
    )
    body = FlowCreate.model_construct(name=123, description=None, tag_ids=[], graph_json={})
    with pytest.raises(BadRequestError, match="流程名称不能为空"):
        await svc.create_flow(body)


# ----------------------------------------------------------------- update_flow


def _patch_update_env(monkeypatch, svc, flow):
    monkeypatch.setattr(svc, "_get_flow_or_raise", AsyncMock(return_value=flow))
    svc.repo.update_fields = AsyncMock()
    svc.db.flush = AsyncMock()
    svc.db.refresh = AsyncMock()
    replace = AsyncMock()
    monkeypatch.setattr(crud_mod, "replace_entity_tags", replace)
    monkeypatch.setattr(crud_mod, "get_refs_map", AsyncMock(return_value={flow.id: []}))
    return replace


@pytest.mark.asyncio
async def test_update_flow_trims_name_and_passes_description(monkeypatch):
    svc, _ = _service()
    flow = _flow()
    replace = _patch_update_env(monkeypatch, svc, flow)

    await svc.update_flow(flow.id, FlowUpdate(name="  New Name  ", description="d2"))

    svc.repo.update_fields.assert_awaited_once_with(flow, {"name": "New Name", "description": "d2"})
    replace.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_flow_strips_explicit_null_name(monkeypatch):
    """显式 name=null 不应写进 NOT NULL 列。"""
    svc, _ = _service()
    flow = _flow()
    _patch_update_env(monkeypatch, svc, flow)

    await svc.update_flow(flow.id, FlowUpdate(name=None, description=None))

    svc.repo.update_fields.assert_awaited_once_with(flow, {"description": None})


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_name", ["   ", "x" * 129])
async def test_update_flow_rejects_invalid_name(monkeypatch, bad_name):
    svc, _ = _service()
    flow = _flow()
    _patch_update_env(monkeypatch, svc, flow)

    with pytest.raises(BadRequestError, match="流程名称"):
        await svc.update_flow(flow.id, FlowUpdate.model_construct(name=bad_name))

    svc.repo.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_flow_tag_ids_empty_list_still_replaces(monkeypatch):
    svc, _ = _service()
    flow = _flow()
    replace = _patch_update_env(monkeypatch, svc, flow)

    await svc.update_flow(flow.id, FlowUpdate(tag_ids=[]))

    replace.assert_awaited_once()


# ----------------------------------------------------------------- delete_flow


@pytest.mark.asyncio
async def test_delete_flow_clears_tags_cascades_and_marks_deleted(monkeypatch):
    svc, _ = _service()
    flow = _flow()
    monkeypatch.setattr(svc, "_get_flow_or_raise", AsyncMock(return_value=flow))
    clear = AsyncMock()
    cascade = AsyncMock()
    mark = AsyncMock()
    monkeypatch.setattr(crud_mod, "clear_entity_tags", clear)
    monkeypatch.setattr(crud_mod, "before_delete_flow", cascade)
    monkeypatch.setattr(crud_mod, "mark_deleted", mark)

    await svc.delete_flow(flow.id)

    clear.assert_awaited_once()
    cascade.assert_awaited_once_with(svc.db, flow.id)
    mark.assert_awaited_once_with(svc.db, flow)


def test_flow_service_reexports_mixin():
    assert flow_pkg.FlowService is FlowService
