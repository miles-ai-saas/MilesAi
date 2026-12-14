"""
检索结果按 ``VectorRef.vector_type``（text/image/audio/video）过滤。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.models.kb import VectorRef
from miles_core.soft_delete import not_deleted


def _allowed_types(media_types: list[str] | None) -> set[str] | None:
    """归一化 media_types 为小写集合；空则不过滤。"""
    if not media_types:
        return None
    cleaned = {t.strip().lower() for t in media_types if t and t.strip()}
    return cleaned or None


def _chunk_uuid(value: object) -> UUID | None:
    """hit 的 chunk_id 转 UUID；非 UUID 视为脏 payload 跳过该项。"""
    if not value:
        return None
    try:
        return UUID(str(value))
    except (ValueError, AttributeError):
        # 静默可接受：向量库 payload 可能来自旧版本写入，非法 chunk_id 等同于「无此命中」
        return None


async def filter_hits_by_media_types_async(
    db: AsyncSession,
    hits: list[dict[str, Any]],
    media_types: list[str] | None,
    *,
    tenant_id: UUID | None = None,
) -> list[dict[str, Any]]:
    """
    异步过滤检索 hit，保留 vector_type 在 media_types 内的分片。

    ``tenant_id`` 用于把 ``kb_vector_refs`` 查询收敛到本租户（索引已按 chunk_id 唯一，
    传租户条件属于纵深防御）。
    """
    allowed = _allowed_types(media_types)
    if not allowed or not hits:
        return hits

    chunk_ids: list[UUID] = []
    seen: set[UUID] = set()
    for h in hits:
        parsed = _chunk_uuid(h.get("chunk_id"))
        if parsed is not None and parsed not in seen:
            seen.add(parsed)
            chunk_ids.append(parsed)
    if not chunk_ids:
        return []

    stmt = select(VectorRef.chunk_id, VectorRef.vector_type).where(
        VectorRef.chunk_id.in_(chunk_ids),
        not_deleted(VectorRef),
    )
    if tenant_id is not None:
        stmt = stmt.where(VectorRef.tenant_id == tenant_id)
    rows = (await db.execute(stmt)).all()
    type_by_chunk: dict[str, str] = {str(row[0]): str(row[1]) for row in rows}

    filtered: list[dict[str, Any]] = []
    for h in hits:
        cid_text = str(h.get("chunk_id") or "")
        vtype = (type_by_chunk.get(cid_text) or "text").lower()
        if vtype in allowed:
            merged = dict(h)
            merged["vector_type"] = vtype
            filtered.append(merged)
    return filtered
