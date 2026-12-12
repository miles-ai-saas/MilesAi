"""合规 HTTP 层接线与 service 门面。

views 是薄壳，但薄壳里仍有会静默出错的东西：分页包装写错会变成空页、
``delete`` 不返回统一信封会让前端 500、``batch`` 的 body 被换成单条 schema
会让上限（200）失效。这里按「参数是否原样透传到 service」逐条钉住。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_core.tenant import TenantContext
from miles_portal.tenant.compliance.schemas.compliance import (
    ComplianceScanBindingsUpdate,
    ComplianceScanRequest,
    EntryLibrariesUpdate,
    LibraryWordBatchCreate,
    LibraryWordCreate,
    LibraryWordUpdate,
    WordLibraryCreate,
    WordLibraryUpdate,
)
from miles_portal.tenant.compliance.services.compliance.service import ComplianceService
from miles_portal.tenant.compliance.views import compliance as views

PAGE = PageParams(page=2, size=5)


@pytest.fixture
def svc(monkeypatch):  # noqa: ANN001
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        get_scan_bindings=AsyncMock(return_value="bindings"),
        set_scan_bindings=AsyncMock(return_value="bindings-set"),
        list_libraries=AsyncMock(return_value=PageResult(items=["l"], total=1, page=2, size=5)),
        create_library=AsyncMock(return_value="lib-created"),
        get_library=AsyncMock(return_value="lib"),
        update_library=AsyncMock(return_value="lib-updated"),
        delete_library=AsyncMock(),
        list_library_words=AsyncMock(return_value=PageResult(items=["w"], total=1, page=2, size=5)),
        add_library_word=AsyncMock(return_value="word-added"),
        batch_add_library_words=AsyncMock(return_value=["a", "b"]),
        update_library_word=AsyncMock(return_value="word-updated"),
        delete_library_word=AsyncMock(),
        get_entry=AsyncMock(return_value="entry"),
        set_entry_libraries=AsyncMock(return_value="entry-updated"),
        scan_text=AsyncMock(return_value="scan"),
        list_logs=AsyncMock(return_value=PageResult(items=["log"], total=1, page=2, size=5)),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


DB = object()
CTX = object()


@pytest.mark.asyncio
async def test_meta_and_bindings(svc) -> None:  # noqa: ANN001
    body = ComplianceScanBindingsUpdate(library_ids=[uuid4()])

    await views.compliance_meta(ctx=CTX, db=DB)
    await views.get_scan_bindings(ctx=CTX, db=DB)
    await views.set_scan_bindings(body, ctx=CTX, db=DB)

    svc.get_meta.assert_awaited_once()
    svc.get_scan_bindings.assert_awaited_once()
    svc.set_scan_bindings.assert_awaited_once_with(body)


@pytest.mark.asyncio
async def test_library_routes(svc) -> None:  # noqa: ANN001
    lib_id = uuid4()

    await views.list_libraries(params=PAGE, ctx=CTX, db=DB)
    await views.create_library(WordLibraryCreate(name="政策词库"), ctx=CTX, db=DB)
    await views.get_library(lib_id, ctx=CTX, db=DB)
    await views.update_library(lib_id, WordLibraryUpdate(name="新名"), ctx=CTX, db=DB)
    resp = await views.delete_library(lib_id, ctx=CTX, db=DB)

    svc.list_libraries.assert_awaited_once_with(PAGE)
    svc.get_library.assert_awaited_once_with(lib_id)
    svc.update_library.assert_awaited_once()
    svc.delete_library.assert_awaited_once_with(lib_id)
    assert resp is not None, "删除接口也要返回统一信封"


@pytest.mark.asyncio
async def test_library_word_routes(svc) -> None:  # noqa: ANN001
    lib_id, binding_id = uuid4(), uuid4()
    batch = LibraryWordBatchCreate(words=[LibraryWordCreate(word="a"), LibraryWordCreate(word="b")])

    await views.list_library_words(lib_id, params=PAGE, ctx=CTX, db=DB)
    await views.add_library_word(lib_id, LibraryWordCreate(word="a"), ctx=CTX, db=DB)
    await views.batch_add_library_words(lib_id, batch, ctx=CTX, db=DB)
    await views.update_library_word(lib_id, binding_id, LibraryWordUpdate(is_active=False), ctx=CTX, db=DB)
    resp = await views.delete_library_word(lib_id, binding_id, ctx=CTX, db=DB)

    svc.list_library_words.assert_awaited_once_with(lib_id, PAGE)
    svc.add_library_word.assert_awaited_once()
    # 批量入口必须把整批透传，不能被换成单条 schema
    assert svc.batch_add_library_words.await_args.args[0] == lib_id
    assert len(svc.batch_add_library_words.await_args.args[1].words) == 2
    svc.update_library_word.assert_awaited_once()
    svc.delete_library_word.assert_awaited_once_with(lib_id, binding_id)
    assert resp is not None


@pytest.mark.asyncio
async def test_entry_and_scan_routes(svc) -> None:  # noqa: ANN001
    entry_id = uuid4()
    body = EntryLibrariesUpdate(library_ids=[uuid4()])
    scan = ComplianceScanRequest(text="待扫描文本")

    await views.get_entry(entry_id, ctx=CTX, db=DB)
    await views.set_entry_libraries(entry_id, body, ctx=CTX, db=DB)
    await views.scan_text(scan, ctx=CTX, db=DB)
    await views.list_logs(params=PAGE, ctx=CTX, db=DB)

    svc.get_entry.assert_awaited_once_with(entry_id)
    svc.set_entry_libraries.assert_awaited_once_with(entry_id, body)
    svc.scan_text.assert_awaited_once_with(scan)
    svc.list_logs.assert_awaited_once_with(PAGE)


def test_views_svc_builds_facade_with_context() -> None:
    db = object()
    ctx = SimpleNamespace(tenant_id=uuid4())

    built = views._svc(db, ctx)

    assert isinstance(built, ComplianceService)
    assert built.db is db
    assert built.ctx is ctx


@pytest.mark.asyncio
async def test_service_get_meta_reads_labels() -> None:
    ctx = TenantContext(
        user_id=uuid4(),
        tenant_id=uuid4(),
        username="t",
        is_superuser=False,
        permissions=frozenset(),
    )

    meta = await ComplianceService(AsyncMock(), ctx).get_meta()

    assert meta.schema_version
    assert meta.sensitive_actions and meta.scan_modules
