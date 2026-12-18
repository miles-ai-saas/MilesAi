"""附件视图（``attachments/views/attachment.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.attachments.services.attachment import AttachmentService
from miles_portal.tenant.attachments.views import attachment as views

PAGE = PageParams(page=2, size=3)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        list_attachments=AsyncMock(return_value=PageResult(items=["a"], total=1, page=2, size=3)),
        upload=AsyncMock(return_value="uploaded"),
        get_meta=AsyncMock(return_value="meta"),
        read_image_bytes=AsyncMock(return_value=(b"img", "image/png")),
        get=AsyncMock(return_value="att"),
        delete=AsyncMock(),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), AttachmentService)


@pytest.mark.asyncio
async def test_list_passes_filters_and_pagination(svc):
    resource_id = uuid4()

    resp = await views.list_attachments(
        params=PAGE,
        purpose="chat",
        resource_type="agent",
        resource_id=resource_id,
        ctx=CTX,
        db=DB,
    )

    svc.list_attachments.assert_awaited_once_with(
        PAGE,
        purpose="chat",
        resource_type="agent",
        resource_id=resource_id,
    )
    assert resp.data.items == ["a"] and resp.data.page == 2 and resp.data.size == 3


@pytest.mark.asyncio
async def test_upload_builds_meta_and_passes_file(svc):
    file = object()
    resource_id = uuid4()

    resp = await views.upload_attachment(
        file=file,
        purpose="chat",
        resource_type="agent",
        resource_id=resource_id,
        ctx=CTX,
        db=DB,
    )

    assert resp.data == "uploaded"
    args = svc.upload.await_args.args
    assert args[0] is file
    assert args[1].purpose == "chat"
    assert args[1].resource_type == "agent"
    assert args[1].resource_id == resource_id


@pytest.mark.asyncio
async def test_meta_returns_meta(svc):
    assert (await views.attachments_meta(ctx=CTX, db=DB)).data == "meta"
    svc.get_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_content_returns_response_with_mime(svc):
    att_id = uuid4()

    resp = await views.get_attachment_content(att_id, ctx=CTX, db=DB)

    svc.read_image_bytes.assert_awaited_once_with(att_id)
    assert resp.body == b"img"
    assert resp.media_type == "image/png"


@pytest.mark.asyncio
async def test_get_and_delete(svc):
    att_id = uuid4()

    assert (await views.get_attachment(att_id, ctx=CTX, db=DB)).data == "att"
    svc.get.assert_awaited_once_with(att_id)

    resp = await views.delete_attachment(att_id, ctx=CTX, db=DB)
    svc.delete.assert_awaited_once_with(att_id)
    assert resp.message == "已删除"
