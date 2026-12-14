"""
PostgreSQL 关键词检索（混合检索的「关键词路」）。

当向量库无原生 hybrid（Milvus/pgvector）时，用 PG ``DocumentChunk.content`` 的
ILIKE 子串匹配补关键词召回，再与向量路做 ``hybrid.rrf_fuse``。

注意：非全文 BM25，score_keyword 为按返回顺序递减的启发式分数。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.models.kb import Document, DocumentChunk
from miles_core.soft_delete import not_deleted

# ILIKE 转义符；用于把用户 query 里的 ``%`` / ``_`` / ``\`` 当字面量匹配
_ESCAPE = "\\"

# 关键词路查询长度上限：ILIKE 子串匹配超长文本（如 OCR 全文/整段粘贴）
# 既几乎不可能命中，又会让 PG 做全表扫描，故截断。
MAX_KEYWORD_QUERY_CHARS = 200


def escape_like(value: str) -> str:
    """转义 LIKE/ILIKE 元字符，使 ``%``/``_`` 按字面量匹配。"""
    return value.replace(_ESCAPE, _ESCAPE * 2).replace("%", f"{_ESCAPE}%").replace("_", f"{_ESCAPE}_")


def build_like_pattern(query: str) -> str | None:
    """
    把用户 query 归一化为可安全用于 ILIKE 的 ``%...%`` pattern。

    返回 None 表示无需检索：空串、纯 NUL（PG text 不接受 0x00，会直接报错）。
    """
    # PG 的 text 类型不允许 NUL 字节；直接拼进参数会抛 DataError → HTTP 500
    q = (query or "").replace("\x00", "").strip()
    if not q:
        return None
    return f"%{escape_like(q[:MAX_KEYWORD_QUERY_CHARS])}%"


def _keyword_stmt(tenant_id: UUID, kb_id: UUID, pattern: str, limit: int):
    """ILIKE 匹配分片正文，排除已软删文档。"""
    return (
        select(
            DocumentChunk.id,
            DocumentChunk.document_id,
            DocumentChunk.content,
        )
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            DocumentChunk.tenant_id == tenant_id,
            DocumentChunk.kb_id == kb_id,
            not_deleted(Document),
            DocumentChunk.content.ilike(pattern, escape=_ESCAPE),
        )
        .order_by(DocumentChunk.created_at.desc())
        .limit(limit)
    )


def _rows_to_hits(rows, limit: int) -> list[dict]:
    """按查询顺序赋予递减 score_keyword（非 BM25）。"""
    hits: list[dict] = []
    for rank, row in enumerate(rows):
        chunk_id, document_id, content = row
        hits.append(
            {
                "chunk_id": str(chunk_id),
                "document_id": str(document_id),
                "content_preview": (content or "")[:500],
                "score": 1.0 - rank / max(limit, 1),
                "score_keyword": 1.0 - rank / max(limit, 1),
            }
        )
    return hits


async def search_chunks_by_keyword(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    kb_id: UUID,
    query: str,
    limit: int = 10,
) -> list[dict]:
    """按分片正文子串匹配，返回与向量检索一致的 hit 结构。"""
    pattern = build_like_pattern(query)
    if pattern is None:
        return []

    rows = (await db.execute(_keyword_stmt(tenant_id, kb_id, pattern, limit))).all()
    return _rows_to_hits(rows, limit)
