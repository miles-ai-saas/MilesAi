"""MCP 视图（``mcp/views/mcp.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.mcp.schemas.mcp import McpServiceCreate, McpServiceUpdate, McpToolInvokeRequest
from miles_portal.tenant.mcp.views import mcp as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def manager_cls(monkeypatch):
    created: list[SimpleNamespace] = []

    class _Manager:
        def __init__(self, db, ctx):
            self.db = db
            self.ctx = ctx
            self.list_services = AsyncMock(return_value=PageResult(items=["m"], total=1, page=2, size=5))
            self.create_service = AsyncMock(return_value="created")
            self.get_meta = AsyncMock(return_value="meta")
            self.get_service = AsyncMock(return_value="svc")
            self.update_service = AsyncMock(return_value="updated")
            self.delete_service = AsyncMock()
            self.sync_service = AsyncMock(return_value="synced")
            self.invoke_tool = AsyncMock(return_value="invoked")
            created.append(self)

    monkeypatch.setattr(views, "McpServiceManager", _Manager)
    return created


@pytest.mark.asyncio
async def test_list_passes_transport_and_pagination(manager_cls):
    resp = await views.list_mcp(params=PAGE, transport="http", ctx=CTX, db=DB)

    manager_cls[0].list_services.assert_awaited_once_with(PAGE, transport_tab="http")
    assert resp.data.items == ["m"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_create_and_meta(manager_cls):
    body = McpServiceCreate(name="fs", transport="stdio")

    assert (await views.create_mcp(body, ctx=CTX, db=DB)).data == "created"
    manager_cls[-1].create_service.assert_awaited_once_with(body)

    assert (await views.mcp_meta(ctx=CTX, db=DB)).data == "meta"
    manager_cls[-1].get_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_crud_routes(manager_cls):
    service_id = uuid4()
    update = McpServiceUpdate(name="新名")

    assert (await views.get_mcp(service_id, ctx=CTX, db=DB)).data == "svc"
    manager_cls[-1].get_service.assert_awaited_once_with(service_id)

    assert (await views.update_mcp(service_id, update, ctx=CTX, db=DB)).data == "updated"
    manager_cls[-1].update_service.assert_awaited_once_with(service_id, update)

    resp = await views.delete_mcp(service_id, ctx=CTX, db=DB)
    manager_cls[-1].delete_service.assert_awaited_once_with(service_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_sync_and_invoke_tool(manager_cls):
    service_id = uuid4()
    body = McpToolInvokeRequest(params={"q": "hi"})

    assert (await views.sync_mcp(service_id, ctx=CTX, db=DB)).data == "synced"
    manager_cls[-1].sync_service.assert_awaited_once_with(service_id)

    assert (await views.invoke_mcp_tool(service_id, "search", body, ctx=CTX, db=DB)).data == "invoked"
    manager_cls[-1].invoke_tool.assert_awaited_once_with(service_id, "search", body)
