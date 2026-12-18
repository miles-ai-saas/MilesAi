"""知识库视图（``kb/views/kb.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.kb.schemas.kb import KnowledgeBaseCreate, KnowledgeBaseUpdate, SearchRequest
from miles_portal.tenant.kb.views import kb as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        get_quota=AsyncMock(return_value="quota"),
        list_kbs=AsyncMock(return_value=PageResult(items=["kb"], total=1, page=2, size=5)),
        create_kb=AsyncMock(return_value="kb-created"),
        get_kb=AsyncMock(return_value="kb"),
        update_kb=AsyncMock(return_value="kb-updated"),
        delete_kb=AsyncMock(),
        list_documents=AsyncMock(return_value=PageResult(items=["doc"], total=1, page=2, size=5)),
        upload_document=AsyncMock(return_value="doc-uploaded"),
        upload_documents_batch=AsyncMock(return_value=["doc-a"]),
        retry_document=AsyncMock(return_value="doc-retried"),
        list_document_chunks=AsyncMock(return_value=PageResult(items=["chunk"], total=1, page=2, size=5)),
        delete_document=AsyncMock(),
        list_search_logs=AsyncMock(return_value=PageResult(items=["log"], total=1, page=2, size=5)),
        search=AsyncMock(return_value="search-result"),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    from miles_portal.tenant.kb.services.kb import KnowledgeBaseService

    assert isinstance(views._svc(DB, CTX), KnowledgeBaseService)


@pytest.mark.asyncio
async def test_meta_quota_and_list(svc):
    assert (await views.kb_meta(ctx=CTX, db=DB)).data == "meta"
    assert (await views.get_kb_quota(ctx=CTX, db=DB)).data == "quota"

    resp = await views.list_kbs(params=PAGE, ctx=CTX, db=DB)
    svc.list_kbs.assert_awaited_once_with(PAGE)
    assert resp.data.items == ["kb"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_kb_crud_routes(svc):
    kb_id = uuid4()
    create = KnowledgeBaseCreate(name="知识库")
    update = KnowledgeBaseUpdate(name="新名")

    assert (await views.create_kb(create, ctx=CTX, db=DB)).data == "kb-created"
    svc.create_kb.assert_awaited_once_with(create)

    assert (await views.get_kb(kb_id, ctx=CTX, db=DB)).data == "kb"
    svc.get_kb.assert_awaited_once_with(kb_id)

    assert (await views.update_kb(kb_id, update, ctx=CTX, db=DB)).data == "kb-updated"
    svc.update_kb.assert_awaited_once_with(kb_id, update)

    resp = await views.delete_kb(kb_id, ctx=CTX, db=DB)
    svc.delete_kb.assert_awaited_once_with(kb_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_document_routes(svc):
    kb_id, doc_id = uuid4(), uuid4()
    upload = SimpleNamespace(filename="a.txt")
    files = [SimpleNamespace(filename="a.txt"), SimpleNamespace(filename="b.txt")]

    assert (await views.list_documents(kb_id, params=PAGE, ctx=CTX, db=DB)).data.items == ["doc"]
    svc.list_documents.assert_awaited_once_with(kb_id, PAGE)

    assert (await views.upload_document(kb_id, file=upload, ctx=CTX, db=DB)).data == "doc-uploaded"
    svc.upload_document.assert_awaited_once_with(kb_id, upload)

    assert (await views.upload_documents_batch(kb_id, files=files, ctx=CTX, db=DB)).data == ["doc-a"]
    svc.upload_documents_batch.assert_awaited_once_with(kb_id, files)

    assert (await views.retry_document(kb_id, doc_id, ctx=CTX, db=DB)).data == "doc-retried"
    svc.retry_document.assert_awaited_once_with(kb_id, doc_id)

    assert (await views.list_document_chunks(kb_id, doc_id, params=PAGE, ctx=CTX, db=DB)).data.items == ["chunk"]
    svc.list_document_chunks.assert_awaited_once_with(kb_id, doc_id, PAGE)

    resp = await views.delete_document(kb_id, doc_id, ctx=CTX, db=DB)
    svc.delete_document.assert_awaited_once_with(kb_id, doc_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_search_logs_and_search(svc):
    kb_id = uuid4()
    body = SearchRequest(query="怎么退款")

    assert (await views.list_kb_search_logs(kb_id, params=PAGE, ctx=CTX, db=DB)).data.items == ["log"]
    svc.list_search_logs.assert_awaited_once_with(kb_id, PAGE)

    assert (await views.search_kb(kb_id, body, ctx=CTX, db=DB)).data == "search-result"
    svc.search.assert_awaited_once_with(kb_id, body)
