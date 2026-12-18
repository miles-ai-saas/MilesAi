"""知识库文档：列表分片数、上传校验与配额、重试边界、删除清理。

关注点都是「外部输入不可信」与「状态机边界」：UploadFile 的类型/大小、
对象存储失败、失败态文档的重试前置条件。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.kb import Document, DocumentStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.kb.services.kb import KnowledgeBaseService

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def make_kb(kb_id=None, tenant_id=None) -> SimpleNamespace:
    return SimpleNamespace(id=kb_id or uuid4(), tenant_id=tenant_id or TENANT, name="产品库")


def make_doc(**over) -> Document:
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "kb_id": uuid4(),
        "filename": "手册.pdf",
        "mime_type": "application/pdf",
        "file_size": 1024,
        "object_bucket": "bucket",
        "object_key": "tenant/kb/doc/手册.pdf",
        "status": DocumentStatus.READY,
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 9, tzinfo=UTC),
        "celery_task_id": None,
        "fail_reason": None,
    }
    data.update(over)
    return Document(**data)


def make_upload(filename="手册.pdf", content=b"data", content_type="application/pdf") -> SimpleNamespace:
    return SimpleNamespace(
        filename=filename,
        content_type=content_type,
        read=AsyncMock(return_value=content),
    )


def page_of(items: list, total: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(items=items, total=total if total is not None else len(items), page=1, size=20)


@pytest.fixture
def env():
    return SimpleNamespace(db=AsyncMock(), ctx=make_ctx())


def service(env) -> KnowledgeBaseService:
    svc = KnowledgeBaseService(env.db, env.ctx)
    svc._get_kb_or_raise = AsyncMock(return_value=make_kb())
    return svc


# ── 列表 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_documents_attaches_chunk_count_only_for_ready(env) -> None:
    ready = make_doc(status=DocumentStatus.READY)
    pending = make_doc(status=DocumentStatus.PENDING)
    svc = service(env)
    svc.doc_repo.list_page = AsyncMock(return_value=page_of([ready, pending]))
    svc.chunk_repo.count_by_document_ids = AsyncMock(return_value={ready.id: 7})

    out = await svc.list_documents(ready.kb_id, PageParams(page=1, size=20))

    assert out.items[0].chunk_count == 7
    assert out.items[1].chunk_count is None
    # 只对 READY 文档统计分片，避免给未完成文档白跑一次聚合
    svc.chunk_repo.count_by_document_ids.assert_awaited_once_with([ready.id])


@pytest.mark.asyncio
async def test_list_documents_skips_chunk_query_when_no_ready(env) -> None:
    svc = service(env)
    svc.doc_repo.list_page = AsyncMock(return_value=page_of([make_doc(status=DocumentStatus.PARSING)]))
    svc.chunk_repo.count_by_document_ids = AsyncMock(return_value={})

    await svc.list_documents(uuid4(), PageParams(page=1, size=20))

    svc.chunk_repo.count_by_document_ids.assert_awaited_once_with([])


@pytest.mark.asyncio
async def test_list_documents_requires_kb(env) -> None:
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(side_effect=NotFoundError("知识库不存在"))

    with pytest.raises(NotFoundError):
        await svc.list_documents(uuid4(), PageParams(page=1, size=20))


# ── 分片列表 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_chunks_rejects_other_kb(env) -> None:
    doc = make_doc()
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(NotFoundError, match="文档不存在"):
        await svc.list_document_chunks(uuid4(), doc.id, PageParams(page=1, size=20))


@pytest.mark.asyncio
async def test_list_chunks_rejects_deleted_doc(env) -> None:
    doc = make_doc()
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.is_marked_deleted",
            return_value=True,
        ),
        pytest.raises(NotFoundError),
    ):
        await svc.list_document_chunks(doc.kb_id, doc.id, PageParams(page=1, size=20))


@pytest.mark.asyncio
async def test_list_chunks_rejects_other_tenant(env) -> None:
    doc = make_doc(tenant_id=uuid4())
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(ForbiddenError):
        await svc.list_document_chunks(doc.kb_id, doc.id, PageParams(page=1, size=20))


@pytest.mark.asyncio
async def test_list_chunks_returns_page(env) -> None:
    doc = make_doc()
    now = datetime(2026, 12, 9, tzinfo=UTC)
    chunk = SimpleNamespace(
        id=uuid4(),
        tenant_id=TENANT,
        document_id=doc.id,
        kb_id=doc.kb_id,
        chunk_index=0,
        content="正文",
        created_at=now,
        updated_at=now,
    )
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    svc.chunk_repo.list_page = AsyncMock(return_value=page_of([chunk]))

    out = await svc.list_document_chunks(doc.kb_id, doc.id, PageParams(page=1, size=20))

    assert out.items[0].content == "正文"
    filters = svc.chunk_repo.list_page.await_args.kwargs["filters"]
    # 分片查询必须同时约束 document_id 与 kb_id，防止跨库越权读正文
    assert len(filters) == 2


# ── 上传 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upload_rejects_missing_filename(env) -> None:
    svc = service(env)

    with pytest.raises(BadRequestError, match="文件名不能为空"):
        await svc.upload_document(uuid4(), make_upload(filename=""))


@pytest.mark.asyncio
async def test_upload_rejects_empty_file(env) -> None:
    svc = service(env)
    file = make_upload(content=b"")

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes",
            new_callable=AsyncMock,
            side_effect=BadRequestError("文件内容为空"),
        ),
        pytest.raises(BadRequestError, match="文件内容为空"),
    ):
        await svc.upload_document(uuid4(), file)


@pytest.mark.asyncio
async def test_upload_rejects_quota_exceeded(env) -> None:
    svc = service(env)

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes",
            new_callable=AsyncMock,
            side_effect=ForbiddenError("存储空间不足"),
        ),
        pytest.raises(ForbiddenError),
    ):
        await svc.upload_document(uuid4(), make_upload())


@pytest.mark.asyncio
async def test_upload_rejects_unsupported_type(env) -> None:
    svc = service(env)

    with (
        patch("miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes", AsyncMock()),
        patch("miles_portal.tenant.kb.services.kb.documents.is_kb_upload_allowed", return_value=False),
        pytest.raises(BadRequestError, match="不支持的文件类型"),
    ):
        await svc.upload_document(uuid4(), make_upload(filename="a.exe", content_type="application/x-msdownload"))


@pytest.mark.asyncio
async def test_upload_defaults_mime_for_unknown_type(env) -> None:
    doc = make_doc(object_key="pending")
    storage = SimpleNamespace(
        default_bucket="bucket",
        storage=SimpleNamespace(upload_bytes=MagicMock()),
    )
    svc = service(env)
    svc.doc_repo.create = AsyncMock(return_value=doc)

    with (
        patch("miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes", AsyncMock()),
        patch("miles_portal.tenant.kb.services.kb.documents.is_kb_upload_allowed", return_value=True),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.resolve_object_storage_async",
            AsyncMock(return_value=storage),
        ),
        patch("miles_portal.tenant.kb.services.kb.documents.build_object_key", return_value="k/obj"),
        patch("miles_portal.tenant.kb.services.kb.documents.apply_storage_delta", AsyncMock()),
        patch("miles_core.jobs.celery_app.dispatch_task", AsyncMock(return_value=SimpleNamespace(id="t1"))),
        patch("miles_core.jobs.task_record.create_task_record", AsyncMock()) as mock_task,
    ):
        # UploadFile.content_type 缺失时不能把 None 写进 NOT NULL 的 mime_type
        await svc.upload_document(uuid4(), make_upload(content_type=None, filename="a.pdf"))

    assert svc.doc_repo.create.await_args.kwargs["mime_type"] == "application/octet-stream"
    mock_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_upload_sets_pending_key_then_object_key(env) -> None:
    doc = make_doc(object_key="pending")
    storage = SimpleNamespace(
        default_bucket="bucket",
        storage=SimpleNamespace(upload_bytes=MagicMock()),
    )
    svc = service(env)
    svc.doc_repo.create = AsyncMock(return_value=doc)
    task = SimpleNamespace(id="celery-1")

    with (
        patch("miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes", AsyncMock()) as mock_quota,
        patch("miles_portal.tenant.kb.services.kb.documents.is_kb_upload_allowed", return_value=True),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.resolve_object_storage_async",
            AsyncMock(return_value=storage),
        ),
        patch("miles_portal.tenant.kb.services.kb.documents.build_object_key", return_value="k/obj"),
        patch("miles_portal.tenant.kb.services.kb.documents.apply_storage_delta", AsyncMock()) as mock_storage,
        patch("miles_core.jobs.celery_app.dispatch_task", AsyncMock(return_value=task)),
        patch("miles_core.jobs.task_record.create_task_record", AsyncMock()),
    ):
        out = await svc.upload_document(uuid4(), make_upload())

    # 先占位 pending 再写真实 key，避免上传中断留下可下载的空对象
    assert svc.doc_repo.create.await_args.kwargs["object_key"] == "pending"
    assert doc.object_key == "k/obj"
    storage.storage.upload_bytes.assert_called_once_with(b"data", "k/obj", "application/pdf")
    assert doc.celery_task_id == "celery-1"
    mock_quota.assert_awaited_once()
    mock_storage.assert_awaited_once_with(env.db, TENANT, 4)
    assert out.id == doc.id


@pytest.mark.asyncio
async def test_upload_uses_kb_tenant_for_quota(env) -> None:
    # 超级管理员代管其他租户时，配额扣的是 KB 所属租户，不是调用方
    other_tenant = uuid4()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=make_kb(tenant_id=other_tenant))
    svc.doc_repo.create = AsyncMock(return_value=make_doc())

    with (
        patch("miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes", AsyncMock()) as mock_quota,
        patch("miles_portal.tenant.kb.services.kb.documents.is_kb_upload_allowed", return_value=True),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.resolve_object_storage_async",
            AsyncMock(return_value=SimpleNamespace(default_bucket="b", storage=MagicMock())),
        ),
        patch("miles_portal.tenant.kb.services.kb.documents.build_object_key", return_value="k"),
        patch("miles_portal.tenant.kb.services.kb.documents.apply_storage_delta", AsyncMock()) as mock_storage,
        patch("miles_core.jobs.celery_app.dispatch_task", AsyncMock(return_value=SimpleNamespace(id="t"))),
        patch("miles_core.jobs.task_record.create_task_record", AsyncMock()),
    ):
        await svc.upload_document(uuid4(), make_upload())

    assert mock_quota.await_args.args[1] == other_tenant
    assert mock_storage.await_args.args[1] == other_tenant


# ── 批量上传 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_batch_requires_files(env) -> None:
    with pytest.raises(BadRequestError, match="至少选择一个文件"):
        await service(env).upload_documents_batch(uuid4(), [])


@pytest.mark.asyncio
async def test_batch_rejects_too_many_files(env) -> None:
    files = [make_upload(filename=f"{i}.pdf") for i in range(21)]

    with pytest.raises(BadRequestError, match="最多上传 20"):
        await service(env).upload_documents_batch(uuid4(), files)


@pytest.mark.asyncio
async def test_batch_continues_after_partial_failure(env) -> None:
    svc = service(env)
    ok = SimpleNamespace(id=uuid4())
    svc.upload_document = AsyncMock(side_effect=[ok, BadRequestError("不支持的文件类型"), ok])

    out = await svc.upload_documents_batch(uuid4(), [make_upload(), make_upload(), make_upload()])

    # 单文件失败不中断整批，成功项照常返回
    assert len(out) == 2


@pytest.mark.asyncio
async def test_batch_all_failed_reports_first_five(env) -> None:
    svc = service(env)
    svc.upload_document = AsyncMock(side_effect=BadRequestError("坏了"))

    with pytest.raises(BadRequestError) as exc:
        await svc.upload_documents_batch(uuid4(), [make_upload(filename=f"{i}.pdf") for i in range(7)])

    # 错误信息最多列 5 条，避免超长响应
    assert str(exc.value).count("坏了") == 5


@pytest.mark.asyncio
async def test_batch_uses_placeholder_for_unnamed_file(env) -> None:
    svc = service(env)
    svc.upload_document = AsyncMock(side_effect=BadRequestError("坏了"))

    with pytest.raises(BadRequestError, match="未命名"):
        await svc.upload_documents_batch(uuid4(), [make_upload(filename=None)])


# ── 重试 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [DocumentStatus.PENDING, DocumentStatus.PARSING, DocumentStatus.EMBEDDING],
)
async def test_retry_rejects_in_flight_status(env, status) -> None:
    doc = make_doc(status=status)
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="仅失败或已完成的文档可重新入库"):
        await svc.retry_document(doc.kb_id, doc.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "pending"])
async def test_retry_rejects_missing_object(env, key) -> None:
    doc = make_doc(status=DocumentStatus.PARSE_FAILED, object_key=key)
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="文档文件不可用"):
        await svc.retry_document(doc.kb_id, doc.id)


@pytest.mark.asyncio
async def test_retry_rejects_foreign_kb(env) -> None:
    doc = make_doc(status=DocumentStatus.PARSE_FAILED)
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(NotFoundError):
        await svc.retry_document(uuid4(), doc.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [DocumentStatus.PARSE_FAILED, DocumentStatus.EMBED_FAILED, DocumentStatus.READY],
)
async def test_retry_resets_status_and_dispatches(env, status) -> None:
    doc = make_doc(status=status, fail_reason="旧原因")
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with (
        patch("miles_core.jobs.celery_app.dispatch_task", AsyncMock(return_value=SimpleNamespace(id="t9"))),
        patch("miles_core.jobs.task_record.create_task_record", AsyncMock()) as mock_task,
    ):
        out = await svc.retry_document(doc.kb_id, doc.id)

    assert doc.status == DocumentStatus.PENDING
    assert doc.fail_reason is None
    assert doc.celery_task_id == "t9"
    assert out.id == doc.id
    mock_task.assert_awaited_once()


# ── 删除 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_document_rejects_foreign_kb(env) -> None:
    doc = make_doc()
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(NotFoundError):
        await svc.delete_document(uuid4(), doc.id)


@pytest.mark.asyncio
async def test_delete_document_skips_pending_object(env) -> None:
    doc = make_doc(object_key="pending")
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=MagicMock())

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.clear_document_derived_data_async",
            AsyncMock(),
        ),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.resolve_object_storage_async",
            AsyncMock(return_value=storage),
        ) as mock_resolve,
        patch("miles_portal.tenant.kb.services.kb.documents.mark_deleted", AsyncMock()),
        patch("miles_portal.tenant.kb.services.kb.documents.apply_storage_delta", AsyncMock()) as mock_storage,
    ):
        await svc.delete_document(doc.kb_id, doc.id)

    # 占位 key 没有真实对象，不该去 OSS 删
    mock_resolve.assert_not_awaited()
    assert mock_storage.await_args.args[2] == 0


@pytest.mark.asyncio
async def test_delete_document_swallows_oss_failure(env) -> None:
    doc = make_doc()
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.clear_document_derived_data_async",
            AsyncMock(),
        ),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.resolve_object_storage_async",
            AsyncMock(side_effect=RuntimeError("s3 down")),
        ),
        patch("miles_portal.tenant.kb.services.kb.documents.mark_deleted", AsyncMock()) as mock_mark,
        patch("miles_portal.tenant.kb.services.kb.documents.apply_storage_delta", AsyncMock()),
    ):
        await svc.delete_document(doc.kb_id, doc.id)

    # OSS 删除失败不能阻断软删：否则用户永远删不掉这条记录
    mock_mark.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_document_skips_storage_recalc_without_size(env) -> None:
    doc = make_doc(file_size=0)
    svc = service(env)
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.clear_document_derived_data_async",
            AsyncMock(),
        ),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.resolve_object_storage_async",
            AsyncMock(return_value=SimpleNamespace(storage=MagicMock())),
        ),
        patch("miles_portal.tenant.kb.services.kb.documents.mark_deleted", AsyncMock()),
        patch("miles_portal.tenant.kb.services.kb.documents.apply_storage_delta", AsyncMock()) as mock_storage,
    ):
        await svc.delete_document(doc.kb_id, doc.id)

    mock_storage.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_reads_bounded_by_configured_max(env) -> None:
    """上传体按配置上限 +1 有界读取，超限交给配额校验判 400 而非整份进内存。"""
    svc = service(env)
    file = make_upload(content=b"x" * 10)

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.documents.get_max_upload_bytes",
            AsyncMock(return_value=4),
        ),
        patch(
            "miles_portal.tenant.kb.services.kb.documents.assert_can_upload_bytes",
            AsyncMock(side_effect=BadRequestError("单文件不能超过 1 MB")),
        ) as quota,
        pytest.raises(BadRequestError),
    ):
        await svc.upload_document(uuid4(), file)

    file.read.assert_awaited_once_with(5)
    quota.assert_awaited_once()
