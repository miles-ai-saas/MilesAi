"""知识库配额服务与仓储分支补齐测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import ForbiddenError
from miles_portal.tenant.kb.repositories.kb import (
    DocumentChunkRepository,
    DocumentRepository,
    KnowledgeBaseRepository,
    VectorRefRepository,
)
from miles_portal.tenant.kb.services import quota as kb_quota
from miles_portal.tenant.kb.services.quota import (
    assert_can_create_kb,
    count_knowledge_bases,
    get_kb_quota_out,
)


def _tenant(**over):
    base = dict(max_knowledge_bases=3, max_storage_mb=100)
    base.update(over)
    return SimpleNamespace(**base)


# ── kb.services.quota ────────────────────────────────────────


@pytest.mark.asyncio
async def test_count_knowledge_bases_handles_none_scalar():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)

    assert await count_knowledge_bases(db, uuid4()) == 0


@pytest.mark.asyncio
async def test_assert_can_create_kb_missing_tenant_and_under_limit():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    with pytest.raises(ForbiddenError, match="租户不存在"):
        await assert_can_create_kb(db, uuid4())

    db_ok = AsyncMock()
    db_ok.get = AsyncMock(return_value=_tenant(max_knowledge_bases=3))
    with patch.object(kb_quota, "count_knowledge_bases", AsyncMock(return_value=2)):
        await assert_can_create_kb(db_ok, uuid4())


@pytest.mark.asyncio
async def test_get_kb_quota_out_assembles_fields():
    tenant_id = uuid4()
    db = AsyncMock()
    db.get = AsyncMock(return_value=_tenant(max_knowledge_bases=3, max_storage_mb=100))

    with (
        patch.object(kb_quota, "count_knowledge_bases", AsyncMock(return_value=2)),
        patch.object(kb_quota, "sum_storage_bytes", AsyncMock(return_value=3 * 1024 * 1024 + 100)),
        patch.object(kb_quota, "get_max_file_mb", AsyncMock(return_value=50)),
    ):
        out = await get_kb_quota_out(db, tenant_id)

    assert out == {
        "used_knowledge_bases": 2,
        "max_knowledge_bases": 3,
        "used_storage_mb": 3,
        "max_storage_mb": 100,
        "max_file_mb": 50,
    }


@pytest.mark.asyncio
async def test_get_kb_quota_out_missing_tenant():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    with pytest.raises(ForbiddenError, match="租户不存在"):
        await get_kb_quota_out(db, uuid4())


# ── kb repositories ──────────────────────────────────────────


def _result(*, all_rows=None, scalars_rows=None, scalar_one=None):
    return SimpleNamespace(
        all=lambda: list(all_rows or []),
        scalars=lambda: SimpleNamespace(all=lambda: list(scalars_rows or [])),
        scalar_one_or_none=lambda: scalar_one,
    )


def test_repository_constructors_bind_models():
    db = MagicMock()
    assert KnowledgeBaseRepository(db).model.__name__ == "KnowledgeBase"
    assert DocumentRepository(db).model.__name__ == "Document"


@pytest.mark.asyncio
async def test_document_chunk_repository_count_by_document_ids():
    db = AsyncMock()
    repo = DocumentChunkRepository(db)

    assert await repo.count_by_document_ids([]) == {}
    db.execute.assert_not_awaited()

    doc1, doc2 = uuid4(), uuid4()
    stmt_capture = {}

    async def fake_execute(stmt):
        stmt_capture["sql"] = " ".join(str(stmt).split())
        return _result(all_rows=[(doc1, 2), (doc2, 0)])

    db.execute = fake_execute

    counts = await repo.count_by_document_ids([doc1, doc2])

    assert counts == {doc1: 2, doc2: 0}
    assert "GROUP BY" in stmt_capture["sql"]
    assert "kb_document_chunks.document_id IN" in stmt_capture["sql"]


@pytest.mark.asyncio
async def test_vector_ref_repository_list_by_document_joins_chunks():
    db = AsyncMock()
    v1, v2 = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
    stmt_capture = {}

    async def fake_execute(stmt):
        stmt_capture["sql"] = " ".join(str(stmt).split())
        return _result(scalars_rows=[v1, v2])

    db.execute = fake_execute

    refs = await VectorRefRepository(db).list_by_document(uuid4())

    assert refs == [v1, v2]
    assert "kb_document_chunks.document_id" in stmt_capture["sql"]
