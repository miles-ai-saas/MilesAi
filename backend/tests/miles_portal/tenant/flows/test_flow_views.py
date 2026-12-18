"""流程视图（``flows/views/flows.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.flows.schemas.flow import (
    FlowCreate,
    FlowRestoreVersion,
    FlowRunRequest,
    FlowSaveGraph,
    FlowUpdate,
)
from miles_portal.tenant.flows.services.flow import FlowService
from miles_portal.tenant.flows.views import flows as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_templates=AsyncMock(return_value="templates"),
        list_flows=AsyncMock(return_value=PageResult(items=["f"], total=1, page=2, size=5)),
        create_flow=AsyncMock(return_value="created"),
        get_flow=AsyncMock(return_value="flow"),
        update_flow=AsyncMock(return_value="updated"),
        save_graph=AsyncMock(return_value="graph-saved"),
        list_versions=AsyncMock(return_value=["v1"]),
        get_version_graph=AsyncMock(return_value="version-graph"),
        restore_version=AsyncMock(return_value="restored"),
        subflow_deps=AsyncMock(return_value={"deps": []}),
        get_current_graph=AsyncMock(return_value="current-graph"),
        delete_flow=AsyncMock(),
        publish=AsyncMock(return_value="published"),
        run=AsyncMock(return_value="run-result"),
        compile_preview=AsyncMock(return_value={"compilable": True, "engine": "langgraph"}),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), FlowService)


@pytest.mark.asyncio
async def test_meta_and_templates(svc):
    assert (await views.flow_meta(ctx=CTX, db=DB)).data == "meta"
    svc.get_meta.assert_awaited_once()

    assert (await views.flow_templates(ctx=CTX, db=DB)).data == "templates"
    svc.list_templates.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_passes_tags_and_pagination(svc):
    tag = uuid4()

    resp = await views.list_flows(params=PAGE, tag_ids=[tag], ctx=CTX, db=DB)

    svc.list_flows.assert_awaited_once_with(PAGE, tag_ids=[tag])
    assert resp.data.items == ["f"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_crud_routes(svc):
    flow_id = uuid4()
    create = FlowCreate(name="流程")
    update = FlowUpdate(name="新名")

    assert (await views.create_flow(create, ctx=CTX, db=DB)).data == "created"
    svc.create_flow.assert_awaited_once_with(create)

    assert (await views.get_flow(flow_id, ctx=CTX, db=DB)).data == "flow"
    svc.get_flow.assert_awaited_once_with(flow_id)

    assert (await views.update_flow(flow_id, update, ctx=CTX, db=DB)).data == "updated"
    svc.update_flow.assert_awaited_once_with(flow_id, update)

    resp = await views.delete_flow(flow_id, ctx=CTX, db=DB)
    svc.delete_flow.assert_awaited_once_with(flow_id)
    assert resp.message == "流程已删除"


@pytest.mark.asyncio
async def test_graph_and_version_routes(svc):
    flow_id = uuid4()
    save = FlowSaveGraph(graph_json={"nodes": [], "edges": []})

    assert (await views.save_graph(flow_id, save, ctx=CTX, db=DB)).data == "graph-saved"
    svc.save_graph.assert_awaited_once_with(flow_id, save)

    assert (await views.get_graph(flow_id, ctx=CTX, db=DB)).data == "current-graph"
    svc.get_current_graph.assert_awaited_once_with(flow_id)

    assert (await views.list_flow_versions(flow_id, ctx=CTX, db=DB)).data == ["v1"]
    svc.list_versions.assert_awaited_once_with(flow_id)

    assert (await views.get_flow_version(flow_id, 3, ctx=CTX, db=DB)).data == "version-graph"
    svc.get_version_graph.assert_awaited_once_with(flow_id, 3)

    restore = FlowRestoreVersion(remark="回滚")
    assert (await views.restore_flow_version(flow_id, 3, restore, ctx=CTX, db=DB)).data == "restored"
    svc.restore_version.assert_awaited_once_with(flow_id, 3, restore)

    assert (await views.restore_flow_version(flow_id, 3, None, ctx=CTX, db=DB)).data == "restored"


@pytest.mark.asyncio
async def test_publish_run_compile_deps(svc):
    flow_id = uuid4()
    run_body = FlowRunRequest(inputs={"query": "你好"})

    assert (await views.publish_flow(flow_id, ctx=CTX, db=DB)).data == "published"
    svc.publish.assert_awaited_once_with(flow_id)

    assert (await views.run_flow(flow_id, run_body, ctx=CTX, db=DB)).data == "run-result"
    svc.run.assert_awaited_once_with(flow_id, run_body)

    compile_resp = await views.compile_flow(flow_id, ctx=CTX, db=DB)
    svc.compile_preview.assert_awaited_once_with(flow_id)
    assert compile_resp.data is not None

    assert (await views.subflow_deps(flow_id, ctx=CTX, db=DB)).data == {"deps": []}
    svc.subflow_deps.assert_awaited_once_with(flow_id)
