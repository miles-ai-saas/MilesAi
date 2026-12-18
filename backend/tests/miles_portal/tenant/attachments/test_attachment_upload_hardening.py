"""附件上传字段加固 + 生命周期（列表分页、删除、鉴权）。

回归背景（全部是**客户端可控输入**导致的 500 或脏数据）：

1. ``filename`` 直接取自 multipart 头，会被原样写进 ``sys_attachments.filename``
   （``String(512)``）并拼进对象 key（``String(1024)``）。超长名、``../../etc/passwd``、
   带换行/反斜杠的名字都能落库，撞列宽时是 DataError → 500；
2. ``mime_type`` 取 ``UploadFile.content_type``（``String(128)``），同样无长度上限，
   且常带 ``; charset=utf-8`` 参数；
3. ``resource_type`` / ``resource_id`` 允许只给一半：附件会挂在「无从反查」的资源上，
   按资源过滤永远查不到，界面上表现为「上传成功但列表里没有」。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_common.schema import PageParams
from miles_common.schemas.attachment import AttachmentUploadMeta
from miles_core.tenant import TenantContext
from miles_portal.tenant.attachments.services.attachment import (
    AttachmentService,
    sanitize_filename,
    sanitize_mime,
)

TENANT = uuid4()


def make_ctx(*, tenant_id=TENANT) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


# ── sanitize_filename ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("note.txt", "note.txt"),
        ("  报告 v2.pdf  ", "报告 v2.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\a.png", "a.png"),
        ("dir/sub/file.jpg", "file.jpg"),
        ("bad\x00name\n.txt", "badname.txt"),
        ("...hidden.txt", "hidden.txt"),
    ],
)
def test_sanitize_filename_keeps_basename_only(raw, expected):
    assert sanitize_filename(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "...", "/", "\\", "\x00\x01"])
def test_sanitize_filename_rejects_empty_or_unprintable(raw):
    assert sanitize_filename(raw) is None


def test_sanitize_filename_truncates_but_keeps_extension():
    raw = "a" * 400 + ".png"
    out = sanitize_filename(raw)
    assert out is not None
    assert out.endswith(".png")
    assert len(out) == 200


def test_sanitize_filename_truncates_without_extension():
    out = sanitize_filename("b" * 400)
    assert out is not None
    assert len(out) == 200


def test_sanitize_filename_keeps_long_suffix_intact():
    """超长「扩展名」不当扩展名处理，直接按普通长名截断（避免把文件名截成 ``.``）。"""
    raw = "x" * 300 + "." + "y" * 30
    out = sanitize_filename(raw)
    assert out is not None
    assert len(out) == 200


# ── sanitize_mime ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("text/plain", "text/plain"),
        ("Text/Plain; charset=utf-8", "text/plain"),
        ("  image/png  ", "image/png"),
        (None, "application/octet-stream"),
        ("", "application/octet-stream"),
        ("garbage", "application/octet-stream"),
        ("no-slash", "application/octet-stream"),
    ],
)
def test_sanitize_mime_normalizes(raw, expected):
    assert sanitize_mime(raw) == expected


def test_sanitize_mime_truncates_to_column_width():
    long_mime = "application/" + "x" * 200
    assert len(sanitize_mime(long_mime)) == 128


# ── upload ───────────────────────────────────────────────────


def _fake_file(*, filename="note.txt", content=b"hello", content_type="text/plain"):
    file = MagicMock()
    file.filename = filename
    file.content_type = content_type
    file.read = AsyncMock(return_value=content)
    return file


async def _run_upload(*, ctx=None, file=None, meta=None, created=None, upload_mock=None, quota_error=None):
    ctx = ctx or make_ctx()
    file = file or _fake_file()
    att_id = uuid4()
    storage = SimpleNamespace(
        default_bucket="bucket",
        storage=SimpleNamespace(upload_bytes=upload_mock or MagicMock()),
    )
    now = datetime.now(UTC)
    row = created or SimpleNamespace(
        id=att_id,
        tenant_id=ctx.tenant_id,
        uploaded_by=ctx.user_id,
        filename="pending",
        mime_type="text/plain",
        file_size=5,
        object_bucket="bucket",
        object_key="pending",
        purpose="general",
        resource_type=None,
        resource_id=None,
        created_at=now,
    )
    db = AsyncMock()
    svc = AttachmentService(db, ctx)
    svc.repo = MagicMock()
    svc.repo.create = AsyncMock(return_value=row)

    from miles_portal.tenant.attachments.services import attachment as mod

    quota = AsyncMock(side_effect=quota_error) if quota_error is not None else AsyncMock()
    with (
        patch.object(mod, "assert_can_upload_bytes", quota),
        patch.object(mod, "resolve_object_storage_async", new_callable=AsyncMock, return_value=storage),
        patch.object(mod, "apply_storage_delta", new_callable=AsyncMock),
    ):
        out = await svc.upload(file, meta or AttachmentUploadMeta())
    return SimpleNamespace(
        out=out,
        row=row,
        quota=quota,
        svc=svc,
        storage=storage,
        create_kwargs=svc.repo.create.await_args.kwargs,
    )


@pytest.mark.asyncio
async def test_upload_rejects_blank_filename():
    with pytest.raises(BadRequestError, match="文件名不能为空"):
        await _run_upload(file=_fake_file(filename="   "))


@pytest.mark.asyncio
async def test_upload_rejects_filename_that_sanitizes_to_nothing():
    with pytest.raises(BadRequestError, match="文件名不能为空"):
        await _run_upload(file=_fake_file(filename="..."))


@pytest.mark.asyncio
async def test_upload_rejects_half_resource_pairing():
    with pytest.raises(BadRequestError, match="须同时提供"):
        await _run_upload(meta=AttachmentUploadMeta(resource_type="agent"))
    with pytest.raises(BadRequestError, match="须同时提供"):
        await _run_upload(meta=AttachmentUploadMeta(resource_id=uuid4()))


@pytest.mark.asyncio
async def test_upload_strips_directory_components_from_key():
    """路径分隔符必须在写 key 前去掉，否则对象存储里会出现伪目录层级。"""
    result = await _run_upload(file=_fake_file(filename="../../a/b/报告 2026.txt"))
    assert result.create_kwargs["filename"] == "报告 2026.txt"
    assert result.row.object_key.endswith("/报告 2026.txt")
    assert ".." not in result.row.object_key
    assert result.row.object_key.count("/") == 3  # tenant/attachments/id/filename


@pytest.mark.asyncio
async def test_upload_truncates_long_filename_before_db_write():
    result = await _run_upload(file=_fake_file(filename="a" * 900 + ".pdf", content_type="application/pdf"))
    assert len(result.create_kwargs["filename"]) == 200
    assert len(result.row.object_key) < 1024


@pytest.mark.asyncio
async def test_upload_normalizes_mime_parameters():
    result = await _run_upload(file=_fake_file(content_type="Text/Plain; charset=utf-8"))
    assert result.create_kwargs["mime_type"] == "text/plain"


@pytest.mark.asyncio
async def test_upload_falls_back_to_octet_stream_for_missing_mime():
    result = await _run_upload(file=_fake_file(content_type=""))
    assert result.create_kwargs["mime_type"] == "application/octet-stream"


@pytest.mark.asyncio
async def test_upload_rejects_unsupported_type_with_sanitized_mime_in_message():
    with pytest.raises(BadRequestError) as exc:
        await _run_upload(file=_fake_file(filename="tool.exe", content_type="application/x-msdownload"))
    assert "application/x-msdownload" in exc.value.message


@pytest.mark.asyncio
async def test_upload_checks_quota_before_uploading_to_storage():
    """配额不足时不应已把字节写进对象存储。"""
    upload_mock = MagicMock()
    with pytest.raises(BadRequestError, match="配额不足"):
        await _run_upload(upload_mock=upload_mock, quota_error=BadRequestError("配额不足"))
    upload_mock.assert_not_called()


# ── list / delete ────────────────────────────────────────────


def test_list_builds_tenant_scoped_filters():
    """列表必须始终带 tenant_id + deleted_at IS NULL，再叠业务过滤。"""
    from miles_core.models.media.attachment import Attachment

    db = AsyncMock()
    svc = AttachmentService(db, make_ctx())
    svc.repo = MagicMock()
    svc.repo.list_page = AsyncMock(return_value=SimpleNamespace(items=[], total=0, page=1, size=20))

    import asyncio

    asyncio.run(
        svc.list_attachments(
            PageParams(page=1, size=20),
            purpose="chat",
            resource_type="agent",
            resource_id=uuid4(),
        )
    )

    filters = svc.repo.list_page.await_args.kwargs["filters"]
    sql = " AND ".join(str(f) for f in filters)
    assert "tenant_id" in sql
    assert "deleted_at IS NULL" in sql
    assert "purpose" in sql
    assert "resource_type" in sql
    assert "resource_id" in sql
    assert Attachment is not None


@pytest.mark.asyncio
async def test_delete_skips_storage_call_for_pending_key():
    """上传中断留下的 ``pending`` 占位不能拿去调 delete_object。"""
    att = SimpleNamespace(id=uuid4(), tenant_id=TENANT, object_key="pending", object_bucket="b", deleted_at=None)
    db = AsyncMock()
    svc = AttachmentService(db, make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=att)

    from miles_portal.tenant.attachments.services import attachment as mod

    with (
        patch.object(mod, "mark_deleted", new_callable=AsyncMock) as md,
        patch.object(mod, "apply_storage_delta", new_callable=AsyncMock) as delta,
        patch.object(mod, "resolve_object_storage_async", new_callable=AsyncMock) as storage,
    ):
        await svc.delete(att.id)

    storage.assert_not_awaited()
    md.assert_awaited_once()
    # 删除必须触发配额重算：delta 传 0 表示「内容已删，请按实际用量重算」
    delta.assert_awaited_once_with(db, TENANT, 0)


@pytest.mark.asyncio
async def test_delete_swallows_storage_failure_but_still_soft_deletes():
    att = SimpleNamespace(id=uuid4(), tenant_id=TENANT, object_key="k/v.png", object_bucket="b", deleted_at=None)
    db = AsyncMock()
    svc = AttachmentService(db, make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=att)
    storage = SimpleNamespace(storage=SimpleNamespace(delete_object=MagicMock(side_effect=RuntimeError("oss down"))))

    from miles_portal.tenant.attachments.services import attachment as mod

    with (
        patch.object(mod, "mark_deleted", new_callable=AsyncMock) as md,
        patch.object(mod, "apply_storage_delta", new_callable=AsyncMock),
        patch.object(mod, "resolve_object_storage_async", new_callable=AsyncMock, return_value=storage),
        patch.object(mod.asyncio, "to_thread", AsyncMock(side_effect=RuntimeError("oss down"))),
    ):
        await svc.delete(att.id)

    md.assert_awaited_once()


# ── get / read / 鉴权 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_returns_purpose_dictionary():
    svc = AttachmentService(AsyncMock(), make_ctx())
    meta = await svc.get_meta()
    assert any(opt.value == "chat" for opt in meta.purposes)
    assert any(opt.value == "" for opt in meta.purpose_filters)


@pytest.mark.asyncio
async def test_get_delegates_to_repo_and_checks_tenant():
    att = SimpleNamespace(
        id=uuid4(),
        tenant_id=TENANT,
        uploaded_by=uuid4(),
        filename="a.txt",
        mime_type="text/plain",
        file_size=1,
        object_bucket="b",
        object_key="k/a.txt",
        purpose="general",
        resource_type=None,
        resource_id=None,
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
        deleted_at=None,
    )
    svc = AttachmentService(AsyncMock(), make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=att)

    out = await svc.get(att.id)
    assert out.id == att.id


@pytest.mark.asyncio
async def test_get_missing_raises_not_found():
    from miles_common.exceptions import NotFoundError

    svc = AttachmentService(AsyncMock(), make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.get(uuid4())


@pytest.mark.asyncio
async def test_get_soft_deleted_raises_not_found():
    from miles_common.exceptions import NotFoundError

    att = SimpleNamespace(id=uuid4(), tenant_id=TENANT, deleted_at=datetime.now(UTC))
    svc = AttachmentService(AsyncMock(), make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=att)
    with pytest.raises(NotFoundError):
        await svc.get(att.id)


@pytest.mark.asyncio
async def test_get_cross_tenant_raises_forbidden():
    from miles_common.exceptions import ForbiddenError

    att = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), deleted_at=None)
    svc = AttachmentService(AsyncMock(), make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=att)
    with pytest.raises(ForbiddenError):
        await svc.get(att.id)


@pytest.mark.asyncio
async def test_read_helpers_delegate_to_core():
    from miles_portal.tenant.attachments.services import attachment as mod

    svc = AttachmentService(AsyncMock(), make_ctx())
    aid = uuid4()
    with (
        patch.object(mod, "core_read_image_bytes", new_callable=AsyncMock, return_value=(b"img", "image/png")) as img,
        patch.object(
            mod,
            "core_read_attachment_bytes",
            new_callable=AsyncMock,
            return_value=(b"data", "application/pdf", "a.pdf"),
        ) as raw,
    ):
        assert await svc.read_image_bytes(aid) == (b"img", "image/png")
        assert await svc.read_attachment_bytes(aid) == (b"data", "application/pdf", "a.pdf")

    img.assert_awaited_once_with(svc.db, svc.ctx, aid)
    raw.assert_awaited_once_with(svc.db, svc.ctx, aid)


@pytest.mark.asyncio
async def test_delete_removes_object_for_ready_attachment():
    att = SimpleNamespace(id=uuid4(), tenant_id=TENANT, object_key="t/a.png", object_bucket="b", deleted_at=None)
    svc = AttachmentService(AsyncMock(), make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=att)
    delete_object = MagicMock()
    storage = SimpleNamespace(storage=SimpleNamespace(delete_object=delete_object))

    from miles_portal.tenant.attachments.services import attachment as mod

    def _inline(fn, *args):
        return fn(*args)

    with (
        patch.object(mod, "mark_deleted", new_callable=AsyncMock),
        patch.object(mod, "apply_storage_delta", new_callable=AsyncMock),
        patch.object(mod, "resolve_object_storage_async", new_callable=AsyncMock, return_value=storage),
        patch.object(mod.asyncio, "to_thread", AsyncMock(side_effect=_inline)),
    ):
        await svc.delete(att.id)

    delete_object.assert_called_once_with("t/a.png", "b")


@pytest.mark.asyncio
async def test_upload_reads_bounded_by_configured_max():
    """上传体按配置上限 +1 有界读取，超限交给配额校验判 400 而非整份进内存。"""
    file = _fake_file(content=b"x" * 10)
    from miles_portal.tenant.attachments.services import attachment as mod

    with patch.object(mod, "get_max_upload_bytes", AsyncMock(return_value=4)):
        await _run_upload(file=file)

    file.read.assert_awaited_once_with(5)
