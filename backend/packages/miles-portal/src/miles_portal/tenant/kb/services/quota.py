"""知识库配额：KB 数量上限校验与 ``GET /kb/quota`` 响应。

存储计量本身（单文件大小、租户总存储、用量回写）在 ``miles_core.storage_quota``：
那是全租户口径，同时统计知识库文档与附件，不属于本域。这里只保留**与知识库强相关**的
两件事 —— 知识库条数上限，以及配额页需要的字段拼装。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import ForbiddenError
from miles_core.models.kb import KnowledgeBase
from miles_core.models.platform.tenant import Tenant
from miles_core.soft_delete import not_deleted
from miles_core.storage_quota import get_max_file_mb, sum_storage_bytes


async def _load_tenant(db: AsyncSession, tenant_id: UUID) -> Tenant:
    """加载租户行，不存在抛 ``ForbiddenError``。"""
    tenant = await db.get(Tenant, tenant_id)
    if not tenant:
        raise ForbiddenError("租户不存在")
    return tenant


async def count_knowledge_bases(db: AsyncSession, tenant_id: UUID) -> int:
    """统计未删除的知识库数量。"""
    return int(await db.scalar(select(func.count()).select_from(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id, not_deleted(KnowledgeBase))) or 0)


async def assert_can_create_kb(db: AsyncSession, tenant_id: UUID) -> None:
    """校验知识库数量未超 ``tenant.max_knowledge_bases``。"""
    tenant = await _load_tenant(db, tenant_id)
    count = await count_knowledge_bases(db, tenant_id)
    if count >= tenant.max_knowledge_bases:
        raise ForbiddenError(f"知识库数量已达上限（{tenant.max_knowledge_bases}），请联系管理员提升配额")


async def get_kb_quota_out(db: AsyncSession, tenant_id: UUID) -> dict:
    """组装 ``GET /kb/quota`` 响应字段。"""
    tenant = await _load_tenant(db, tenant_id)
    used_bases = await count_knowledge_bases(db, tenant_id)
    used_bytes = await sum_storage_bytes(db, tenant_id)
    return {
        "used_knowledge_bases": used_bases,
        "max_knowledge_bases": tenant.max_knowledge_bases,
        "used_storage_mb": used_bytes // (1024 * 1024),
        "max_storage_mb": tenant.max_storage_mb,
        "max_file_mb": await get_max_file_mb(db),
    }
