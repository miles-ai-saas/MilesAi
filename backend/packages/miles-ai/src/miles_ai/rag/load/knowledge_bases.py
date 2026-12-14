"""
按租户加载 ``KnowledgeBase`` ORM（RAG 检索 / 生成用）。

职责
----
- 校验 kb_id 格式、属于 tenant_id 且未软删。
- 多 KB 时保持请求 ``kb_ids`` 顺序（Agent 展示与日志一致）并去重。

避免 rag 子包直接依赖 ``tenant.kb.services``，减少循环 import。

``kb_ids`` 可能来自画布节点配置（任意用户可编辑 JSON），因此**非法 ID 必须是 400**
而不是让 ``UUID()`` 的 ValueError 冒成 500。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.kb import KnowledgeBase
from miles_core.soft_delete import not_deleted


def _parse_kb_ids(kb_ids: list[str]) -> list[UUID]:
    """按请求顺序解析并去重；非法 ID 抛 BadRequestError（脏配置不能打成 500）。"""
    ordered: list[UUID] = []
    seen: set[UUID] = set()
    for raw in kb_ids:
        try:
            uid = UUID(str(raw).strip())
        except (ValueError, AttributeError, TypeError) as exc:
            raise BadRequestError(f"知识库 ID 格式非法: {raw!r}") from exc
        if uid not in seen:
            seen.add(uid)
            ordered.append(uid)
    return ordered


async def load_kbs_for_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    kb_ids: list[str],
) -> list[KnowledgeBase]:
    """按请求顺序加载多个 KB；缺失则 NotFoundError。"""
    if not kb_ids:
        return []
    uuids = _parse_kb_ids(kb_ids)
    rows = (
        (
            await db.execute(
                select(KnowledgeBase).where(
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.id.in_(uuids),
                    not_deleted(KnowledgeBase),
                )
            )
        )
        .scalars()
        .all()
    )
    found = {kb.id for kb in rows}
    missing = [uid for uid in uuids if uid not in found]
    if missing:
        raise NotFoundError("部分知识库不存在或无权访问")
    order = {uid: i for i, uid in enumerate(uuids)}
    return sorted(rows, key=lambda k: order.get(k.id, 0))
