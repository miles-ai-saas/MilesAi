"""
知识库分片向量索引门面（L2）。

职责
----
- 业务（ingest、删除文档、检索）**只**应 import 本模块的 ``upsert_chunk_vector`` /
  ``upsert_chunk_vectors`` / ``search_vectors`` / ``delete_*``，不要直接
  ``from miles_core.infra.vector_store import ...``。
- 底层实现由 ``VECTOR_STORE_BACKEND`` 切换：weaviate | milvus | pgvector（见 factory）。
- ``ChunkVectorRecord`` 在此组装，屏蔽各后端参数差异。

与检索的关系
------------
- 纯向量：``search_vectors`` → store.search
- 混合（hybrid）：``miles_ai.rag.retrieve.retriever`` 在 Weaviate 上可调 store.search_hybrid，
  其他后端则 gateway.search_vectors + PG 关键词 + RRF。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from miles_core.infra.vector_store.base import ChunkVectorRecord
from miles_core.infra.vector_store.factory import get_vector_store


@dataclass(frozen=True)
class ChunkVectorWrite:
    """gateway 批量写入入参（与 ``upsert_chunk_vector`` 关键字一致）。"""

    vector: list[float]
    tenant_id: UUID
    kb_id: UUID
    document_id: UUID
    chunk_id: UUID
    content_preview: str
    object_key: str
    page_no: int | None = None
    vector_id: str | None = None


def upsert_chunk_vectors(items: list[ChunkVectorWrite]) -> list[str]:
    """批量写入分片向量。每个 item 的字段与 ``upsert_chunk_vector`` 关键字参数一致。"""
    if not items:
        return []
    records = [
        ChunkVectorRecord(
            vector=i.vector,
            tenant_id=i.tenant_id,
            kb_id=i.kb_id,
            document_id=i.document_id,
            chunk_id=i.chunk_id,
            content_preview=i.content_preview,
            object_key=i.object_key,
            page_no=i.page_no,
            external_id=i.vector_id,
        )
        for i in items
    ]
    return get_vector_store().upsert_chunks(records)


def upsert_chunk_vector(
    *,
    vector: list[float],
    tenant_id: UUID,
    kb_id: UUID,
    document_id: UUID,
    chunk_id: UUID,
    content_preview: str,
    object_key: str,
    page_no: int | None = None,
    vector_id: str | None = None,
) -> str:
    """
    写入或更新单条分片向量。

    由 ``miles_ai.rag.pipeline.ingest`` 在分片 embedding 完成后调用。
    返回值写入 PG ``kb_vector_refs.vector_id``，供后续按 id 删除或对账。
    """
    ids = upsert_chunk_vectors(
        [
            ChunkVectorWrite(
                vector=vector,
                tenant_id=tenant_id,
                kb_id=kb_id,
                document_id=document_id,
                chunk_id=chunk_id,
                content_preview=content_preview,
                object_key=object_key,
                page_no=page_no,
                vector_id=vector_id,
            )
        ]
    )
    if not ids:
        # 后端返回空 id 列表时，直接 [0] 会是 IndexError（栈里看不到任何业务信息）；
        # 调用方要拿这个 id 写 kb_vector_refs，拿不到就等于丢了一条向量引用。
        raise ValueError("向量库未返回 vector id（单条写入）")
    return ids[0]


def search_vectors(
    query_vector: list[float],
    *,
    tenant_id: UUID,
    kb_id: UUID | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    语义向量检索。

    返回 hit 列表，字段见 ``infra.vector_store.documents._doc_to_hit_row``
    （chunk_id、document_id、score、score_vector 等）。
    """
    return get_vector_store().search(query_vector, tenant_id=tenant_id, kb_id=kb_id, limit=limit)


def delete_by_document(document_id: UUID) -> None:
    """删除文档时级联清理向量库中该 document 的全部分片。"""
    get_vector_store().delete_by_document(document_id)


def delete_by_chunk_ids(chunk_ids: list[str]) -> None:
    """
    按外部向量主键（``kb_vector_refs.vector_id``）批量删除。

    文档级删除走 ``delete_by_document``；本函数供按 chunk 重建索引等需要精确
    清理个别向量的场景。空列表/空主键直接跳过：Milvus 的 ``delete(expr="")``
    与 Weaviate 的空 ``ContainsAny`` 都是非法表达式，会抛后端异常，
    而「没有旧向量要删」本就是正常路径。
    """
    ids = [str(cid) for cid in chunk_ids if cid]
    if not ids:
        return
    get_vector_store().delete_by_chunk_ids(ids)
