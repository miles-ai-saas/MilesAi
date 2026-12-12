"""
词条解析、扫描词表合并（BLOCK 优先）。

调用方
------
- ``CompliancePipeline`` / ``intercept``：Agent 对话敏感词扫描
- ``compliance_nodes.compliance_check``：画布 ComplianceCheck 节点
- 词库 CRUD：``get_or_create_entry`` 去重创建词条行
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, ConflictError
from miles_core.models.compliance.models import (
    COMPLIANCE_SCOPE_TENANT,
    ComplianceLibraryBinding,
    LibraryWordBinding,
    SensitiveAction,
    SensitiveWordEntry,
    WordLibrary,
)
from miles_core.soft_delete import is_marked_deleted, not_deleted


def merge_scan_words(pairs: list[tuple[str, SensitiveAction]]) -> list[tuple[str, SensitiveAction]]:
    """同一词面多次出现时 BLOCK 覆盖 WARN（词面统一 strip + lower，与扫描侧一致）。"""
    merged: dict[str, SensitiveAction] = {}
    for word, action in pairs:
        w = str(word or "").strip().lower()
        if not w:
            continue
        if w not in merged or action == SensitiveAction.BLOCK:
            merged[w] = action
    return [(w, a) for w, a in merged.items()]


async def load_tenant_scan_words(
    db: AsyncSession,
    tenant_id: UUID,
) -> list[tuple[str, SensitiveAction]]:
    """仅加载已绑定且启用的词库中的启用词条。"""
    bound_lib_ids = (
        (
            await db.execute(
                select(ComplianceLibraryBinding.library_id).where(
                    ComplianceLibraryBinding.tenant_id == tenant_id,
                    ComplianceLibraryBinding.scope == COMPLIANCE_SCOPE_TENANT,
                    not_deleted(ComplianceLibraryBinding),
                )
            )
        )
        .scalars()
        .all()
    )
    if not bound_lib_ids:
        return []

    active_libs = (
        (
            await db.execute(
                select(WordLibrary.id).where(
                    WordLibrary.id.in_(bound_lib_ids),
                    WordLibrary.tenant_id == tenant_id,
                    WordLibrary.is_active.is_(True),
                    not_deleted(WordLibrary),
                )
            )
        )
        .scalars()
        .all()
    )
    if not active_libs:
        return []

    stmt = (
        select(SensitiveWordEntry.word, LibraryWordBinding.action)
        .join(LibraryWordBinding, LibraryWordBinding.entry_id == SensitiveWordEntry.id)
        .where(
            LibraryWordBinding.library_id.in_(active_libs),
            LibraryWordBinding.is_active.is_(True),
            not_deleted(LibraryWordBinding),
            not_deleted(SensitiveWordEntry),
            SensitiveWordEntry.tenant_id == tenant_id,
        )
    )
    rows = (await db.execute(stmt)).all()
    return merge_scan_words([(r[0], r[1]) for r in rows])


async def get_or_create_entry(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    word: str,
) -> SensitiveWordEntry:
    """按租户 + 词面查找或新建 ``SensitiveWordEntry``（未绑定词库前仅占位）。

    空白词直接 400：``word`` 是 NOT NULL，但空白串能落库，之后扫描侧
    ``if not w: continue`` 会静默跳过，留下一条「永远不生效」的脏词条。

    软删行也会被复活：``un_cmp_sensitive_word_entries_tenant_word`` 不含
    ``deleted_at``，直接插新行会撞唯一约束冒 500。
    """
    normalized = str(word or "").strip()
    if not normalized:
        raise BadRequestError("敏感词不能为空")
    existing = (
        await db.execute(
            select(SensitiveWordEntry).where(
                SensitiveWordEntry.tenant_id == tenant_id,
                SensitiveWordEntry.word == normalized,
            )
        )
    ).scalar_one_or_none()
    if existing:
        if is_marked_deleted(existing):
            existing.deleted_at = None
            await db.flush()
        return existing
    row = SensitiveWordEntry(tenant_id=tenant_id, word=normalized)
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        # 并发添加同一个词：查重与插入之间的窗口由唯一约束兜底，回读已存在行。
        await db.rollback()
        again = (
            await db.execute(
                select(SensitiveWordEntry).where(
                    SensitiveWordEntry.tenant_id == tenant_id,
                    SensitiveWordEntry.word == normalized,
                )
            )
        ).scalar_one_or_none()
        if again is None:
            raise ConflictError("敏感词并发创建失败，请重试") from exc
        return again
    await db.refresh(row)
    return row
