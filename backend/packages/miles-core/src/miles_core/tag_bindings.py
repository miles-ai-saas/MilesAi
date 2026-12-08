"""实体标签绑定（``tnt_entity_tag_bindings``，多对多关联表）。

为什么在 ``miles_core``：agent / prompt / skill / tool / flow / 应用市场这些资源域
在「创建、更新、删除、列表筛选」时都要做同样的五件事 —— 校验 tag_id 归属、
全量替换绑定、清空绑定、批量解析标签、按标签过滤实体。这些只是**关联表的通用操作**，
不含任何「标签管理」业务规则（同名冲突、改名、合并）。

它们原先指向 ``tenant/tags/services``，于是每个带标签的资源域都被迫依赖标签域，
哪怕它从不碰标签的创建与删除。标签域保留的是管理侧：列表、创建、删除、meta 字典。

``TagRefOut`` 本身就是中性 DTO，已在 ``miles_common.schemas.tag`` —— 资源响应里的
``tags`` 字段直接引它，不必再经标签域转一手。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError
from miles_common.schemas.tag import TagRefOut
from miles_core.models.meta.tag import EntityTagBinding, TagEntityType, TenantTag
from miles_core.soft_delete import not_deleted
from miles_core.tenant import TenantContext, tenant_filters


def parse_entity_type(value: str) -> str:
    """校验并规范化绑定表中的 entity_type 字符串。"""
    raw = value.strip().lower()
    allowed = {e.value for e in TagEntityType}
    if raw not in allowed:
        raise BadRequestError(f"entity_type 须为: {', '.join(sorted(allowed))}")
    return raw


def _entity_type_value(entity_type: str | TagEntityType) -> str:
    return entity_type.value if isinstance(entity_type, TagEntityType) else parse_entity_type(entity_type)


async def resolve_tag_ids(db: AsyncSession, ctx: TenantContext, tag_ids: list[UUID]) -> list[TenantTag]:
    """校验 tag_ids 均属于当前租户，否则 ``BadRequestError``。"""
    if not tag_ids:
        return []
    stmt = select(TenantTag).where(
        TenantTag.id.in_(tag_ids),
        *tenant_filters(ctx, TenantTag.tenant_id),
        not_deleted(TenantTag),
    )
    rows = (await db.execute(stmt)).scalars().all()
    found = {r.id for r in rows}
    missing = [tid for tid in tag_ids if tid not in found]
    if missing:
        raise BadRequestError("存在无效标签")
    return list(rows)


async def replace_entity_tags(
    db: AsyncSession,
    ctx: TenantContext,
    entity_type: str | TagEntityType,
    entity_id: UUID,
    tag_ids: list[UUID],
) -> None:
    """全量替换某资源上的标签绑定（先删后插）。"""
    et = _entity_type_value(entity_type)
    tags = await resolve_tag_ids(db, ctx, tag_ids)
    await db.execute(
        delete(EntityTagBinding).where(
            EntityTagBinding.tenant_id == ctx.tenant_id,
            EntityTagBinding.entity_type == et,
            EntityTagBinding.entity_id == entity_id,
        )
    )
    for tag in tags:
        db.add(
            EntityTagBinding(
                tenant_id=ctx.tenant_id,
                entity_type=et,
                entity_id=entity_id,
                tag_id=tag.id,
            )
        )
    await db.flush()


async def clear_entity_tags(
    db: AsyncSession,
    ctx: TenantContext,
    entity_type: str | TagEntityType,
    entity_id: UUID,
) -> None:
    """资源删除时移除其全部标签绑定。"""
    await db.execute(
        delete(EntityTagBinding).where(
            EntityTagBinding.tenant_id == ctx.tenant_id,
            EntityTagBinding.entity_type == _entity_type_value(entity_type),
            EntityTagBinding.entity_id == entity_id,
        )
    )


async def get_refs_map(
    db: AsyncSession,
    ctx: TenantContext,
    entity_type: str | TagEntityType,
    entity_ids: set[UUID],
) -> dict[UUID, list[TagRefOut]]:
    """批量加载当前租户下资源的标签列表。"""
    return await get_refs_map_for_tenant(db, entity_type, entity_ids, ctx.tenant_id)


async def get_refs_map_for_tenant(
    db: AsyncSession,
    entity_type: str | TagEntityType,
    entity_ids: set[UUID],
    tenant_id: UUID,
) -> dict[UUID, list[TagRefOut]]:
    """按指定租户加载实体标签（应用市场展示发布方标签时用）。"""
    if not entity_ids:
        return {}
    stmt = (
        select(
            EntityTagBinding.entity_id,
            TenantTag.id,
            TenantTag.name,
            TenantTag.slug,
        )
        .join(TenantTag, TenantTag.id == EntityTagBinding.tag_id)
        .where(
            EntityTagBinding.tenant_id == tenant_id,
            EntityTagBinding.entity_type == _entity_type_value(entity_type),
            EntityTagBinding.entity_id.in_(entity_ids),
            not_deleted(TenantTag),
        )
        .order_by(TenantTag.name.asc())
    )
    rows = (await db.execute(stmt)).all()
    out: dict[UUID, list[TagRefOut]] = {}
    for entity_id, tag_id, name, slug in rows:
        out.setdefault(entity_id, []).append(TagRefOut(id=tag_id, name=name, slug=slug))
    return out


async def slugs_for_tag_ids(db: AsyncSession, ctx: TenantContext, tag_ids: list[UUID]) -> list[str]:
    """解析当前租户标签 ID 对应的 slug（用于跨租户广场筛选）。"""
    tags = await resolve_tag_ids(db, ctx, tag_ids)
    return [t.slug for t in tags]


def entity_id_filter(
    ctx: TenantContext,
    entity_type: str | TagEntityType,
    tag_ids: list[UUID],
) -> Select[tuple[UUID]] | None:
    """返回 IN 子查询：实体至少拥有 tag_ids 中的一个标签；无 tag_ids 时返回 None。"""
    if not tag_ids:
        return None
    return (
        select(EntityTagBinding.entity_id)
        .where(
            EntityTagBinding.tenant_id == ctx.tenant_id,
            EntityTagBinding.entity_type == _entity_type_value(entity_type),
            EntityTagBinding.tag_id.in_(tag_ids),
        )
        .distinct()
    )
