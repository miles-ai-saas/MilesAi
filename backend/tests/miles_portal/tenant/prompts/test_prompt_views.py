"""提示词视图（``prompts/views/prompts.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.prompts.schemas.prompt import PromptTemplateCreate, PromptTemplateUpdate
from miles_portal.tenant.prompts.services.prompt import PromptService
from miles_portal.tenant.prompts.views import prompts as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def service_cls(monkeypatch):
    """视图直接构造 ``PromptService(db, ctx)``，用可调用工厂替换类引用。"""
    created: list[object] = []

    class _Fake:
        def __init__(self, db, ctx):
            self.db = db
            self.ctx = ctx
            self.get_meta = AsyncMock(return_value="meta")
            self.list_templates = AsyncMock(return_value=PageResult(items=["t"], total=1, page=2, size=5))
            self.create_template = AsyncMock(return_value="created")
            self.update_template = AsyncMock(return_value="updated")
            self.delete_template = AsyncMock()
            created.append(self)

    monkeypatch.setattr(views, "PromptService", _Fake)
    return created


@pytest.mark.asyncio
async def test_meta(service_cls):
    resp = await views.prompts_meta(ctx=CTX, db=DB)

    assert resp.data == "meta"
    assert service_cls[0].get_meta.await_args is not None


@pytest.mark.asyncio
async def test_list_passes_filters_and_pagination(service_cls):
    category_id, tag = uuid4(), uuid4()

    resp = await views.list_prompts(params=PAGE, category_id=category_id, tag_ids=[tag], ctx=CTX, db=DB)

    service_cls[0].list_templates.assert_awaited_once_with(PAGE, category_id=category_id, tag_ids=[tag])
    assert resp.data.items == ["t"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_create_update_delete(service_cls):
    template_id = uuid4()
    create = PromptTemplateCreate(name="模板", content="内容")
    update = PromptTemplateUpdate(name="新名")

    assert (await views.create_prompt(create, ctx=CTX, db=DB)).data == "created"
    service_cls[-1].create_template.assert_awaited_once_with(create)

    assert (await views.update_prompt(template_id, update, ctx=CTX, db=DB)).data == "updated"
    service_cls[-1].update_template.assert_awaited_once_with(template_id, update)

    resp = await views.delete_prompt(template_id, ctx=CTX, db=DB)
    service_cls[-1].delete_template.assert_awaited_once_with(template_id)
    assert resp.message == "已删除"


def test_service_ref_is_real_service():
    assert PromptService is not None
