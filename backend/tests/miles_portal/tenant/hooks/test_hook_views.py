"""钩子视图（``hooks/views/hooks.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.hooks.schemas.hook import HookBindingCreate, HookDefinitionCreate, HookDefinitionUpdate
from miles_portal.tenant.hooks.views import hooks as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_executions=AsyncMock(return_value=PageResult(items=["e"], total=1, page=2, size=5)),
        list_hooks=AsyncMock(return_value=PageResult(items=["h"], total=1, page=2, size=5)),
        create_hook=AsyncMock(return_value="hook-created"),
        update_hook=AsyncMock(return_value="hook-updated"),
        delete_hook=AsyncMock(),
        list_bindings=AsyncMock(return_value=["b"]),
        create_binding=AsyncMock(return_value="binding-created"),
        delete_binding=AsyncMock(),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service(monkeypatch):
    # 用真实工厂构造（入参 DB 不会被访问）
    from miles_portal.tenant.hooks.services.hook import HookService

    monkeypatch.undo()
    assert isinstance(views._svc(DB, CTX), HookService)


@pytest.mark.asyncio
async def test_meta(svc):
    assert (await views.hook_meta(ctx=CTX, db=DB)).data == "meta"


@pytest.mark.asyncio
async def test_list_executions_passes_hook_filter(svc):
    hook_id = uuid4()

    resp = await views.list_hook_executions(hook_id=hook_id, params=PAGE, ctx=CTX, db=DB)

    svc.list_executions.assert_awaited_once_with(PAGE, hook_id=hook_id)
    assert resp.data.items == ["e"] and resp.data.page == 2


@pytest.mark.asyncio
async def test_hook_crud_routes(svc):
    hook_id = uuid4()
    create = HookDefinitionCreate(name="审计钩子")
    update = HookDefinitionUpdate(name="新名")

    assert (await views.list_hooks(params=PAGE, ctx=CTX, db=DB)).data.items == ["h"]
    svc.list_hooks.assert_awaited_once_with(PAGE)

    assert (await views.create_hook(create, ctx=CTX, db=DB)).data == "hook-created"
    svc.create_hook.assert_awaited_once_with(create)

    assert (await views.update_hook(hook_id, update, ctx=CTX, db=DB)).data == "hook-updated"
    svc.update_hook.assert_awaited_once_with(hook_id, update)

    resp = await views.delete_hook(hook_id, ctx=CTX, db=DB)
    svc.delete_hook.assert_awaited_once_with(hook_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_binding_routes(svc):
    hook_id, binding_id = uuid4(), uuid4()
    body = HookBindingCreate()

    assert (await views.list_hook_bindings(hook_id, ctx=CTX, db=DB)).data == ["b"]
    svc.list_bindings.assert_awaited_once_with(hook_id)

    assert (await views.create_hook_binding(hook_id, body, ctx=CTX, db=DB)).data == "binding-created"
    svc.create_binding.assert_awaited_once_with(hook_id, body)

    resp = await views.delete_hook_binding(binding_id, ctx=CTX, db=DB)
    svc.delete_binding.assert_awaited_once_with(binding_id)
    assert resp.message == "已删除"
