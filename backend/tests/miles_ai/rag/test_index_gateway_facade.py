"""``rag.index.gateway``：L2 向量索引门面。

业务侧只认这个模块，后端差异（Milvus/Weaviate/pgvector）都在 faÃ§ade 之下。这里钉住
参数透传、字段映射与「空输入不打后端」——后者是真事故源：Milvus 空 ``delete`` 表达式、
Weaviate 空 ``ContainsAny`` 都会抛后端异常。
"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from miles_ai.rag.index.gateway import (
    ChunkVectorWrite,
    delete_by_chunk_ids,
    delete_by_document,
    search_vectors,
    upsert_chunk_vector,
    upsert_chunk_vectors,
)


def _write(**overrides: object) -> ChunkVectorWrite:
    payload: dict[str, object] = {
        "vector": [0.1, 0.2],
        "tenant_id": uuid4(),
        "kb_id": uuid4(),
        "document_id": uuid4(),
        "chunk_id": uuid4(),
        "content_preview": "preview",
        "object_key": "kb/o",
    }
    payload.update(overrides)
    return ChunkVectorWrite(**payload)  # type: ignore[arg-type]


@patch("miles_ai.rag.index.gateway.get_vector_store")
def test_empty_batch_never_touches_backend(mock_get: MagicMock):
    """空批次必须直接返回：后端没有「写 0 条」的合法调用。"""
    assert upsert_chunk_vectors([]) == []
    mock_get.assert_not_called()


@patch("miles_ai.rag.index.gateway.get_vector_store")
def test_batch_maps_optional_fields(mock_get: MagicMock):
    store = MagicMock()
    store.upsert_chunks.return_value = ["v1"]
    mock_get.return_value = store

    ids = upsert_chunk_vectors([_write(vector_id="ext-1", page_no=3)])

    assert ids == ["v1"]
    record = store.upsert_chunks.call_args.args[0][0]
    assert record.external_id == "ext-1"
    assert record.page_no == 3
    assert record.content_preview == "preview"
    assert record.vector == [0.1, 0.2]


@patch("miles_ai.rag.index.gateway.upsert_chunk_vectors")
def test_single_upsert_returns_first_id(mock_batch: MagicMock):
    mock_batch.return_value = ["only"]

    result = upsert_chunk_vector(
        vector=[0.5],
        tenant_id=uuid4(),
        kb_id=uuid4(),
        document_id=uuid4(),
        chunk_id=uuid4(),
        content_preview="p",
        object_key="k",
        page_no=1,
        vector_id="ext",
    )

    assert result == "only"
    item = mock_batch.call_args.args[0][0]
    assert item.page_no == 1
    assert item.vector_id == "ext"


@patch("miles_ai.rag.index.gateway.upsert_chunk_vectors")
def test_single_upsert_without_backend_id_is_clear_error(mock_batch: MagicMock):
    """回归：后端返回空 id 列表时原实现 ``[0]`` → IndexError（栈里没有任何业务信息）。"""
    mock_batch.return_value = []

    with pytest.raises(ValueError, match="未返回 vector id"):
        upsert_chunk_vector(
            vector=[0.5],
            tenant_id=uuid4(),
            kb_id=uuid4(),
            document_id=uuid4(),
            chunk_id=uuid4(),
            content_preview="p",
            object_key="k",
        )


@patch("miles_ai.rag.index.gateway.get_vector_store")
def test_search_vectors_passes_filters(mock_get: MagicMock):
    store = MagicMock()
    store.search.return_value = [{"chunk_id": "c"}]
    mock_get.return_value = store
    tenant, kb = uuid4(), uuid4()

    hits = search_vectors([0.1], tenant_id=tenant, kb_id=kb, limit=3)

    assert hits == [{"chunk_id": "c"}]
    store.search.assert_called_once_with([0.1], tenant_id=tenant, kb_id=kb, limit=3)


@patch("miles_ai.rag.index.gateway.get_vector_store")
def test_delete_by_document_delegates(mock_get: MagicMock):
    store = MagicMock()
    mock_get.return_value = store
    doc_id = uuid4()

    delete_by_document(doc_id)

    store.delete_by_document.assert_called_once_with(doc_id)


@patch("miles_ai.rag.index.gateway.get_vector_store")
def test_delete_by_chunk_ids_filters_empty_entries(mock_get: MagicMock):
    store = MagicMock()
    mock_get.return_value = store

    delete_by_chunk_ids(["c1", "", None, "c2"])  # type: ignore[list-item]

    store.delete_by_chunk_ids.assert_called_once_with(["c1", "c2"])


@patch("miles_ai.rag.index.gateway.get_vector_store")
def test_delete_by_chunk_ids_with_nothing_to_delete_skips_backend(mock_get: MagicMock):
    """回归：空列表曾原样下发，Milvus/Weaviate 的空表达式会抛后端异常。"""
    delete_by_chunk_ids([])
    delete_by_chunk_ids([None])  # type: ignore[list-item]

    mock_get.assert_not_called()
