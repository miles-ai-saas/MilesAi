"""全局分类字典访问（``sys_categories``，平台级、无租户副本）。

为什么在 ``miles_core``：分类是**平台级字典**，各资源域（agent / prompt / skill / tool …）
创建与列表时都要做同样两件事 —— 校验 ``category_id`` 属于本域、把 ID 批量解析成展示名。
这两个动作只依赖 ``SysCategory`` 表与 ``CategoryDomain`` 枚举，不含任何「分类管理」的业务规则。

这些调用原先指向 ``tenant/categories/services``，于是每个带分类的资源域都多出一条指向
分类域的 import 边，而实际只是查同一张全局表。分类域保留的是**管理侧**：
``get_meta``（枚举字典）、按域列出可选项、``CategoryOut`` 输出模型。

与 ``miles_core.audit`` / ``miles_core.jobs.task_record`` 同一处理口径：横切读能力下沉，
域内只留与自身业务相关的编排。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.meta.category import CategoryDomain, SysCategory
from miles_core.soft_delete import is_marked_deleted, not_deleted


def _domain_value(domain: CategoryDomain | str) -> str:
    """接受枚举或字符串（外部输入往往已是字符串），非法值转 ``BadRequestError``。"""
    if isinstance(domain, CategoryDomain):
        return domain.value
    try:
        return CategoryDomain(domain.strip().lower()).value
    except ValueError as exc:
        raise BadRequestError(f"不支持的分类域: {domain}") from exc


async def _get_or_raise(db: AsyncSession, category_id: UUID) -> SysCategory:
    row = await db.get(SysCategory, category_id)
    if not row or is_marked_deleted(row):
        raise NotFoundError("分类不存在")
    return row


async def validate_category_for_domain(db: AsyncSession, category_id: UUID | None, domain: CategoryDomain | str) -> None:
    """创建/更新资源时校验 ``category_id`` 属于全局字典且 domain 一致。

    ``category_id`` 为空时直接放行（分类是可选项）。
    """
    if not category_id:
        return
    row = await _get_or_raise(db, category_id)
    if row.domain != _domain_value(domain):
        raise BadRequestError("分类与资源类型不匹配")


async def get_category_name_map(db: AsyncSession, domain: CategoryDomain | str, ids: set[UUID]) -> dict[UUID, str]:
    """批量解析分类 ID → 展示名；跨域（不同 domain）的 ID 会被静默忽略。"""
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(SysCategory.id, SysCategory.name).where(
                SysCategory.id.in_(ids),
                SysCategory.domain == _domain_value(domain),
                not_deleted(SysCategory),
            )
        )
    ).all()
    return {row[0]: row[1] for row in rows}
