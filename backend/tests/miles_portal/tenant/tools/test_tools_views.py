"""工具视图（``tools/views/tools.py``）路由分发、分页透传与路由顺序测试。

加固点：``GET /builtin`` 曾注册在 ``GET /{tool_id}`` 之后，FastAPI 按注册顺序匹配，
导致 ``GET /tools/builtin`` 被动态段抢占、按 UUID 解析失败返回 422。这里同时用
路由表顺序与接口调用钉住该行为。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.tools.schemas.tools import ToolCreate, ToolInvokeRequest, ToolUpdate
from miles_portal.tenant.tools.services.tools import ToolsService
from miles_portal.tenant.tools.views import tools as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_invocation_logs=AsyncMock(return_value=PageResult(items=["log"], total=1, page=2, size=5)),
        list_catalog=AsyncMock(return_value=["item"]),
        list_tools=AsyncMock(return_value=PageResult(items=["t"], total=1, page=2, size=5)),
        create_tool=AsyncMock(return_value="created"),
        get_tool=AsyncMock(return_value="tool"),
        update_tool=AsyncMock(return_value="updated"),
        delete_tool=AsyncMock(),
        invoke=AsyncMock(return_value="invoked"),
        list_builtin=AsyncMock(return_value=[{"slug": "calc"}]),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), ToolsService)


def test_builtin_route_registered_before_tool_id():
    paths = [getattr(r, "path", "") for r in views.router.routes]
    assert paths.index("/builtin") < paths.index("/{tool_id}")


@pytest.mark.asyncio
async def test_meta_and_invocation_logs(svc):
    assert (await views.tools_meta(ctx=CTX, db=DB)).data == "meta"

    resp = await views.list_invocation_logs(params=PAGE, tool_slug="calc", ctx=CTX, db=DB)
    svc.list_invocation_logs.assert_awaited_once_with(PAGE, tool_slug="calc")
    assert resp.data.items == ["log"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_catalog_and_list_pass_filters(svc):
    category_id, tag = uuid4(), uuid4()

    assert (await views.tool_catalog(source="custom", category_id=category_id, tag_ids=[tag], ctx=CTX, db=DB)).data == ["item"]
    svc.list_catalog.assert_awaited_once_with(source="custom", category_id=category_id, tag_ids=[tag])

    resp = await views.list_tools(params=PAGE, category_id=category_id, tag_ids=[tag], ctx=CTX, db=DB)
    svc.list_tools.assert_awaited_once_with(PAGE, category_id=category_id, tag_ids=[tag])
    assert resp.data.items == ["t"] and resp.data.page == 2


@pytest.mark.asyncio
async def test_crud_routes(svc):
    tool_id = uuid4()
    create = ToolCreate(slug="calc", name="计算器")
    update = ToolUpdate(name="新名")

    assert (await views.create_tool(create, ctx=CTX, db=DB)).data == "created"
    svc.create_tool.assert_awaited_once_with(create)

    assert (await views.get_tool(tool_id, ctx=CTX, db=DB)).data == "tool"
    svc.get_tool.assert_awaited_once_with(tool_id)

    assert (await views.update_tool(tool_id, update, ctx=CTX, db=DB)).data == "updated"
    svc.update_tool.assert_awaited_once_with(tool_id, update)

    resp = await views.delete_tool(tool_id, ctx=CTX, db=DB)
    svc.delete_tool.assert_awaited_once_with(tool_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_invoke_and_builtin(svc):
    body = ToolInvokeRequest(params={"x": 1})

    assert (await views.invoke_tool("calc", body, ctx=CTX, db=DB)).data == "invoked"
    svc.invoke.assert_awaited_once_with("calc", body)

    assert (await views.list_builtin(ctx=CTX, db=DB)).data == [{"slug": "calc"}]
    svc.list_builtin.assert_awaited_once()
