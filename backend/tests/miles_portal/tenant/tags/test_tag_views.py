"""标签视图（``tags/views/tags.py``）路由分发测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_portal.tenant.tags.schemas.tag import TenantTagCreate
from miles_portal.tenant.tags.services.tag import TagService
from miles_portal.tenant.tags.views import tags as views

CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_tags=AsyncMock(return_value=["t"]),
        create_tag=AsyncMock(return_value="created"),
        delete_tag=AsyncMock(),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), TagService)


@pytest.mark.asyncio
async def test_meta_and_list(svc):
    assert (await views.tags_meta(ctx=CTX, db=DB)).data == "meta"
    svc.get_meta.assert_awaited_once()

    assert (await views.list_tags(ctx=CTX, db=DB)).data == ["t"]
    svc.list_tags.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_and_delete(svc):
    body = TenantTagCreate(name="重要")
    resp = await views.create_tag(body, ctx=CTX, db=DB)
    svc.create_tag.assert_awaited_once_with(body)
    assert resp.data == "created"

    tag_id = uuid4()
    del_resp = await views.delete_tag(tag_id, ctx=CTX, db=DB)
    svc.delete_tag.assert_awaited_once_with(tag_id)
    assert del_resp.message == "已删除"
