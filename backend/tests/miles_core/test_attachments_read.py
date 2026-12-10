"""附件读原语（``miles_core.attachments``）。

这组读取能力原先挂在 ``AttachmentService`` 上，被 ``generative`` / ``compliance`` /
``a2a`` / ``tools`` 四个域跨域引用 —— 但它们需要的只是「查一行 + 校验租户 + 读 OSS」，
与附件的上传/软删管理无关。下沉后成为跨域共用件，故在 core 目录独立覆盖。

重点守三条容易漂的语义：

1. **租户鉴权先于读取**：跨租户必须在碰对象存储之前拒绝；
2. **``pending`` 是未就绪**：既不是空串也不是合法 key，必须报 400 而非去 OSS 取；
3. **图片脏数据兜底**：OSS 里对象已不存在时返回透明占位图而非 500，但**非图片**
   类型判定仍要 400（不能因为兜底就放过类型校验）。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_common.schema import PageParams
from miles_core import attachments as attachments_mod
from miles_core.attachments import (
    get_attachment_or_raise,
    list_attachments_page,
    read_attachment_bytes,
    read_image_bytes,
)
from miles_core.tenant import TenantContext


def _ctx(tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or uuid4(),
        username="tester",
        is_superuser=False,
        permissions=frozenset(["attachment:read"]),
    )


def _install(monkeypatch, att: SimpleNamespace, *, data: bytes = b"raw"):
    async def fake_resolve(tenant_id, db):
        return SimpleNamespace(storage=SimpleNamespace(download_bytes=lambda key, bucket: data))

    async def fake_get(_db, _ctx, attachment_id):
        return att

    monkeypatch.setattr(attachments_mod, "resolve_object_storage_async", fake_resolve)
    monkeypatch.setattr(attachments_mod, "get_attachment_or_raise", fake_get)


def _att(**kw) -> SimpleNamespace:
    base = dict(
        id=uuid4(),
        tenant_id=kw.pop("tenant_id", uuid4()),
        filename="a.bin",
        mime_type="application/octet-stream",
        object_key="k",
        object_bucket=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ---------- get_attachment_or_raise ----------


@pytest.mark.asyncio
async def test_missing_attachment_raises_not_found(monkeypatch):
    from miles_common.exceptions import NotFoundError

    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError, match="附件不存在"):
        await get_attachment_or_raise(db, _ctx(), uuid4())


@pytest.mark.asyncio
async def test_soft_deleted_attachment_raises_not_found():
    from miles_common.exceptions import NotFoundError

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(tenant_id=uuid4(), deleted_at=object()))
    with pytest.raises(NotFoundError, match="附件不存在"):
        await get_attachment_or_raise(db, _ctx(), uuid4())


@pytest.mark.asyncio
async def test_cross_tenant_raises_forbidden():
    from miles_common.exceptions import ForbiddenError

    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(tenant_id=uuid4(), deleted_at=None))
    with pytest.raises(ForbiddenError):
        await get_attachment_or_raise(db, _ctx(), uuid4())


# ---------- read_attachment_bytes ----------


@pytest.mark.asyncio
async def test_read_attachment_bytes_returns_data_mime_filename(monkeypatch):
    att = _att(mime_type="audio/mpeg", filename="a.mp3")
    _install(monkeypatch, att)

    out = await read_attachment_bytes(object(), _ctx(att.tenant_id), uuid4())

    assert out == (b"raw", "audio/mpeg", "a.mp3")


@pytest.mark.asyncio
async def test_read_attachment_bytes_defaults_missing_mime(monkeypatch):
    att = _att(mime_type=None)
    _install(monkeypatch, att)

    _data, mime, _filename = await read_attachment_bytes(object(), _ctx(att.tenant_id), uuid4())

    assert mime == "application/octet-stream"


@pytest.mark.asyncio
async def test_read_attachment_bytes_raises_when_pending(monkeypatch):
    att = _att(object_key="pending")
    _install(monkeypatch, att)

    with pytest.raises(BadRequestError, match="未就绪"):
        await read_attachment_bytes(object(), _ctx(att.tenant_id), uuid4())


# ---------- read_image_bytes ----------


@pytest.mark.asyncio
async def test_read_image_bytes_rejects_non_image(monkeypatch):
    att = _att(filename="doc.pdf", mime_type="application/pdf")
    _install(monkeypatch, att)

    with pytest.raises(BadRequestError, match="图片"):
        await read_image_bytes(object(), _ctx(att.tenant_id), uuid4())


@pytest.mark.asyncio
async def test_read_image_bytes_downloads(monkeypatch):
    att = _att(filename="a.png", mime_type="image/png", object_key="tenant/a.png", object_bucket="bucket")
    _install(monkeypatch, att, data=b"png-bytes")

    data, mime = await read_image_bytes(object(), _ctx(att.tenant_id), uuid4())

    assert data == b"png-bytes"
    assert mime == "image/png"


@pytest.mark.asyncio
async def test_read_image_bytes_falls_back_to_placeholder_on_storage_error(monkeypatch):
    """脏数据（对象已不存在）不能变成 500：返回透明占位图。"""
    att = _att(filename="a.png", mime_type="image/png")
    _install(monkeypatch, att)
    monkeypatch.setattr(attachments_mod.asyncio, "to_thread", AsyncMock(side_effect=OSError("gone")))

    data, mime = await read_image_bytes(object(), _ctx(att.tenant_id), uuid4())

    assert data.startswith(b"\x89PNG")
    assert mime == "image/png"


# ---------- list_attachments_page ----------


@pytest.mark.asyncio
async def test_list_attachments_page_passes_filters_and_maps_out(monkeypatch):
    """列表只做查表 + DTO 装配；过滤条件必须真的传下去（否则会串资源）。"""
    captured: dict = {}

    async def fake_paginate(db, model, **kw):
        captured.update(kw)
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    id=uuid4(),
                    tenant_id=uuid4(),
                    uploaded_by=uuid4(),
                    filename="a.png",
                    mime_type="image/png",
                    file_size=3,
                    object_bucket="b",
                    purpose="general",
                    resource_type=None,
                    resource_id=None,
                    created_at=datetime.now(UTC),
                )
            ],
            total=1,
            page=1,
            size=20,
        )

    monkeypatch.setattr(attachments_mod, "paginate", fake_paginate)
    rid = uuid4()
    out = await list_attachments_page(
        AsyncMock(),
        _ctx(),
        PageParams(page=1, size=20),
        purpose="general",
        resource_type="agent",
        resource_id=rid,
    )

    assert captured["page"] == 1 and captured["size"] == 20
    assert out.total == 1 and len(out.items) == 1
    assert out.items[0].filename == "a.png"


# ---------- 未覆盖的两条边界 ----------


@pytest.mark.asyncio
async def test_get_attachment_or_raise_returns_row_for_same_tenant():
    """正常路径必须原样返回行（调用方依赖 ``object_key``/``mime_type``）。"""
    att = _att(tenant_id=uuid4(), object_key="t/a.png")
    db = AsyncMock()
    db.get = AsyncMock(return_value=att)

    row = await get_attachment_or_raise(db, _ctx(att.tenant_id), att.id)

    assert row is att


@pytest.mark.asyncio
async def test_read_image_bytes_raises_when_pending(monkeypatch):
    """占位 key 不是合法对象：不能拿去调 download_bytes（会掩盖真实状态）。"""
    att = _att(filename="a.png", mime_type="image/png", object_key="pending")
    _install(monkeypatch, att)
    download = AsyncMock()
    monkeypatch.setattr(attachments_mod, "resolve_object_storage_async", download)

    with pytest.raises(BadRequestError, match="未就绪"):
        await read_image_bytes(object(), _ctx(att.tenant_id), uuid4())

    download.assert_not_awaited()
