"""租户全局标签库管理：列表、创建、删除、展示字典。

表结构（ORM 在 ``miles_core.models.meta.tag``）：
- ``tnt_tags``：租户内 (tenant_id, slug) 唯一
- ``tnt_entity_tag_bindings``：多对多关联表

**实体绑定不在本域**：各资源域写自己的标签是关联表操作（``miles_core.tag_bindings``），
与标签库的创建/改名/冲突判定无关。本服务只管标签库本身。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, ConflictError, NotFoundError
from miles_common.slug import slugify
from miles_core.models.meta.tag import EntityTagBinding, TenantTag
from miles_core.service import BaseService
from miles_core.soft_delete import is_marked_deleted, mark_deleted, not_deleted
from miles_core.tenant import TenantContext, assert_tenant_access, tenant_filters
from miles_portal.tenant.tags.meta import tags_meta_dict
from miles_portal.tenant.tags.schemas.meta import TagMetaOut
from miles_portal.tenant.tags.schemas.tag import TenantTagCreate, TenantTagOut


class TagService(BaseService):
    """租户全局标签服务（跨 agent/prompt/skill/tool/flow）。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        super().__init__(db, ctx)

    async def get_meta(self) -> TagMetaOut:
        """返回枚举展示字典（无 DB 查询，文案来自 tenant/*/meta.py）。"""
        return TagMetaOut.model_validate(tags_meta_dict())

    async def list_tags(self) -> list[TenantTagOut]:
        """本租户标签库全量列表。"""
        stmt = select(TenantTag).where(*tenant_filters(self.ctx, TenantTag.tenant_id), not_deleted(TenantTag)).order_by(TenantTag.name.asc())
        rows = (await self.db.execute(stmt)).scalars().all()
        return [TenantTagOut.model_validate(r) for r in rows]

    async def create_tag(self, body: TenantTagCreate) -> TenantTagOut:
        """按 name 创建标签；slug 冲突视为同名已存在。"""
        name = body.name.strip()
        if not name:
            raise BadRequestError("标签名称不能为空")
        if len(name) > 64:
            raise BadRequestError("标签名称不能超过 64 个字符")
        slug = slugify(name)
        # 唯一索引 ``uk_tnt_tags_tenant_slug`` 覆盖软删行：这里必须连同已删行一起判重，
        # 否则删掉标签后再建同名调用会绕过检查、撞索引变 500。
        exists = await self.db.scalar(
            select(TenantTag.id)
            .where(
                TenantTag.tenant_id == self.ctx.tenant_id,
                TenantTag.slug == slug,
            )
            .limit(1)
        )
        if exists:
            raise ConflictError(f"标签「{name}」已存在")
        row = TenantTag(tenant_id=self.ctx.tenant_id, name=name, slug=slug)
        self.db.add(row)
        await self.db.flush()
        await self.db.refresh(row)
        return TenantTagOut.model_validate(row)

    async def delete_tag(self, tag_id: UUID) -> None:
        """删除标签行并清理全部绑定关系。"""
        row = await self._get_tag_or_raise(tag_id)
        await self.db.execute(
            delete(EntityTagBinding).where(
                EntityTagBinding.tenant_id == self.ctx.tenant_id,
                EntityTagBinding.tag_id == row.id,
            )
        )
        await mark_deleted(self.db, row)

    async def _get_tag_or_raise(self, tag_id: UUID) -> TenantTag:
        row = await self.db.get(TenantTag, tag_id)
        if not row or is_marked_deleted(row):
            raise NotFoundError("标签不存在")
        assert_tenant_access(self.ctx, row.tenant_id)
        return row

    # 实体绑定能力（replace/get_refs_map/entity_id_filter/…）已下沉 ``miles_core.tag_bindings``：
    # 资源域写自己的标签是关联表操作，不是标签管理。此处只保留标签库自身的 CRUD。
