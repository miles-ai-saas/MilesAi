"""提示词模板 CRUD（智能体 system_prompt 等可引用）。

与 Agent.config 内联 prompt 并存；工作台按 prompt:read 统计数量。
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_common.schemas.tag import TagRefOut
from miles_core.category_dict import get_category_name_map, validate_category_for_domain
from miles_core.models.meta.category import CategoryDomain
from miles_core.models.meta.tag import TagEntityType
from miles_core.models.prompt.models import PromptTemplate
from miles_core.service import BaseService
from miles_core.soft_delete import append_not_deleted, is_marked_deleted, mark_deleted
from miles_core.tag_bindings import (
    clear_entity_tags,
    entity_id_filter,
    get_refs_map,
    replace_entity_tags,
)
from miles_core.tenant import TenantContext, assert_tenant_access, tenant_filters
from miles_portal.tenant.prompts.meta import prompts_meta_dict
from miles_portal.tenant.prompts.schemas.meta import PromptMetaOut
from miles_portal.tenant.prompts.schemas.prompt import (
    PromptTemplateCreate,
    PromptTemplateOut,
    PromptTemplateUpdate,
)

_MAX_NAME_LEN = 128
_MAX_DESCRIPTION_LEN = 256


def _normalize_name(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise BadRequestError("模板名称不能为空")
    if len(name) > _MAX_NAME_LEN:
        raise BadRequestError(f"模板名称不能超过 {_MAX_NAME_LEN} 个字符")
    return name


def _validate_description(description: str | None) -> None:
    if description is not None and len(description) > _MAX_DESCRIPTION_LEN:
        raise BadRequestError(f"描述不能超过 {_MAX_DESCRIPTION_LEN} 个字符")


def _validate_content(content: str) -> None:
    if not content.strip():
        raise BadRequestError("提示词内容不能为空")


class PromptService(BaseService):
    """租户级 PromptTemplate 管理。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        super().__init__(db, ctx)

    async def get_meta(self) -> PromptMetaOut:
        """返回枚举展示字典（无 DB 查询，文案来自 tenant/*/meta.py）。"""
        return PromptMetaOut.model_validate(prompts_meta_dict())

    async def list_templates(
        self,
        params: PageParams,
        *,
        category_id: UUID | None = None,
        tag_ids: list[UUID] | None = None,
    ) -> PageResult[PromptTemplateOut]:
        """分页列表（tenant_filters）；可按 category_id 筛选。"""
        filters = append_not_deleted(
            tenant_filters(self.ctx, PromptTemplate.tenant_id),
            PromptTemplate,
        )
        if category_id is not None:
            filters.append(PromptTemplate.category_id == category_id)
        tag_subq = entity_id_filter(self.ctx, TagEntityType.PROMPT, tag_ids or [])
        if tag_subq is not None:
            filters.append(PromptTemplate.id.in_(tag_subq))
        total = await self.db.scalar(select(func.count()).select_from(PromptTemplate).where(*filters))
        stmt = select(PromptTemplate).where(*filters).order_by(PromptTemplate.created_at.desc()).offset((params.page - 1) * params.size).limit(params.size)
        items = (await self.db.execute(stmt)).scalars().all()
        cat_ids = {i.category_id for i in items if i.category_id}
        cat_names = await get_category_name_map(self.db, CategoryDomain.PROMPT, cat_ids)
        tags_map = await get_refs_map(self.db, self.ctx, TagEntityType.PROMPT, {i.id for i in items})
        return PageResult(
            items=[self._to_out(i, cat_names, tags_map.get(i.id, [])) for i in items],
            total=total or 0,
            page=params.page,
            size=params.size,
        )

    def _to_out(
        self,
        row: PromptTemplate,
        cat_names: dict[UUID, str],
        tags: list[TagRefOut] | None = None,
    ) -> PromptTemplateOut:
        return PromptTemplateOut(
            id=row.id,
            tenant_id=row.tenant_id,
            category_id=row.category_id,
            category_name=cat_names.get(row.category_id) if row.category_id else None,
            tags=tags or [],
            name=row.name,
            description=row.description,
            content=row.content,
            is_active=row.is_active,
            created_at=row.created_at,
        )

    async def create_template(self, body: PromptTemplateCreate) -> PromptTemplateOut:
        """创建模板并绑定标签；分类须属于 prompt 域。"""
        name = _normalize_name(body.name)
        _validate_description(body.description)
        _validate_content(body.content)
        await validate_category_for_domain(self.db, body.category_id, CategoryDomain.PROMPT)
        row = PromptTemplate(
            tenant_id=self.ctx.tenant_id,
            category_id=body.category_id,
            name=name,
            description=body.description,
            content=body.content,
        )
        self.db.add(row)
        await self.db.flush()
        if body.tag_ids:
            await replace_entity_tags(self.db, self.ctx, TagEntityType.PROMPT, row.id, body.tag_ids)
        await self.db.refresh(row)
        tags_map = await get_refs_map(self.db, self.ctx, TagEntityType.PROMPT, {row.id})
        return self._to_out(row, {}, tags_map.get(row.id, []))

    async def update_template(self, template_id: UUID, body: PromptTemplateUpdate) -> PromptTemplateOut:
        """更新模板与标签；切换分类时校验分类域。"""
        row = await self._get_or_raise(template_id)
        data = body.model_dump(exclude_unset=True)
        tag_ids = data.pop("tag_ids", None)
        # NOT NULL 列（name/content/is_active）显式传 null 视为未提供，否则 flush 时
        # 触发非空约束 500；description 与 category_id 可空，保留 null 以支持清空。
        for key in ("name", "content", "is_active"):
            if data.get(key, object()) is None:
                data.pop(key)
        if "category_id" in data:
            await validate_category_for_domain(self.db, data.get("category_id"), CategoryDomain.PROMPT)
        if "name" in data:
            data["name"] = _normalize_name(data["name"])
        if "description" in data:
            _validate_description(data["description"])
        if "content" in data:
            _validate_content(data["content"])
        for k, v in data.items():
            setattr(row, k, v)
        await self.db.flush()
        if tag_ids is not None:
            await replace_entity_tags(self.db, self.ctx, TagEntityType.PROMPT, row.id, tag_ids)
        await self.db.refresh(row)
        cat_names = await get_category_name_map(
            self.db,
            CategoryDomain.PROMPT,
            {row.category_id} if row.category_id else set(),
        )
        tags_map = await get_refs_map(self.db, self.ctx, TagEntityType.PROMPT, {row.id})
        return self._to_out(row, cat_names, tags_map.get(row.id, []))

    async def delete_template(self, template_id: UUID) -> None:
        """清标签后软删模板。"""
        row = await self._get_or_raise(template_id)
        await clear_entity_tags(self.db, self.ctx, TagEntityType.PROMPT, row.id)
        await mark_deleted(self.db, row)

    async def _get_or_raise(self, template_id: UUID) -> PromptTemplate:
        """校验存在、未删、租户归属。"""
        row = await self.db.get(PromptTemplate, template_id)
        if not row or is_marked_deleted(row):
            raise NotFoundError("提示词模版不存在")
        assert_tenant_access(self.ctx, row.tenant_id)
        return row
