"""敏感词词库 CRUD。"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, ConflictError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_core.models.compliance.models import (
    DEFAULT_WORD_LIBRARY_NAME,
    ComplianceLibraryBinding,
    LibraryWordBinding,
    SensitiveWordEntry,
    WordLibrary,
)
from miles_core.soft_delete import append_not_deleted, is_marked_deleted, mark_deleted, not_deleted
from miles_core.tenant import assert_tenant_access, tenant_filters
from miles_portal.tenant.compliance.schemas.compliance import (
    WordLibraryCreate,
    WordLibraryOut,
    WordLibraryUpdate,
)

#: ``cmp_word_libraries`` 中 NOT NULL 的列；更新时显式传 null 直接忽略。
_LIBRARY_NON_NULLABLE_FIELDS = ("name", "is_active", "sort_order")


class WordLibraryMixin:
    """敏感词词库 CRUD 与输出组装。"""

    async def count_words_in_library(self, library_id: UUID) -> int:
        """统计词库内有效词条数量。"""
        return int(
            await self.db.scalar(
                select(func.count())
                .select_from(LibraryWordBinding)
                .join(SensitiveWordEntry, SensitiveWordEntry.id == LibraryWordBinding.entry_id)
                .where(
                    LibraryWordBinding.library_id == library_id,
                    not_deleted(LibraryWordBinding),
                    not_deleted(SensitiveWordEntry),
                )
            )
            or 0
        )

    async def _word_counts(self, library_ids: list[UUID]) -> dict[UUID, int]:
        """批量取各词库的有效词条数（一次 ``GROUP BY``，别退化成每词库一次 count）。"""
        if not library_ids:
            return {}
        stmt = (
            select(LibraryWordBinding.library_id, func.count())
            .join(SensitiveWordEntry, SensitiveWordEntry.id == LibraryWordBinding.entry_id)
            .where(
                LibraryWordBinding.library_id.in_(library_ids),
                not_deleted(LibraryWordBinding),
                not_deleted(SensitiveWordEntry),
            )
            .group_by(LibraryWordBinding.library_id)
        )
        return {lid: int(n) for lid, n in (await self.db.execute(stmt)).all()}

    def _to_out(self, lib: WordLibrary, word_count: int) -> WordLibraryOut:
        data = WordLibraryOut.model_validate(lib)
        return data.model_copy(update={"word_count": word_count})

    async def library_out(self, lib: WordLibrary) -> WordLibraryOut:
        """单条组装；列表路径请用 ``_word_counts`` 批量取，避免 N+1。"""
        counts = await self._word_counts([lib.id])
        return self._to_out(lib, counts.get(lib.id, 0))

    async def list_libraries_query(self, *, active_only: bool) -> list[WordLibrary]:
        """查询词库列表（可选仅启用）。"""
        filters = append_not_deleted(tenant_filters(self.ctx, WordLibrary.tenant_id), WordLibrary)
        if active_only:
            filters.append(WordLibrary.is_active.is_(True))
        stmt = select(WordLibrary).where(*filters).order_by(WordLibrary.sort_order.asc(), WordLibrary.created_at.desc())
        return list((await self.db.execute(stmt)).scalars().all())

    async def list_libraries(self, params: PageParams) -> PageResult[WordLibraryOut]:
        """分页列出词库。"""
        filters = append_not_deleted(tenant_filters(self.ctx, WordLibrary.tenant_id), WordLibrary)
        total = await self.db.scalar(select(func.count()).select_from(WordLibrary).where(*filters))
        stmt = (
            select(WordLibrary)
            .where(*filters)
            .order_by(WordLibrary.sort_order.asc(), WordLibrary.created_at.desc())
            .offset((params.page - 1) * params.size)
            .limit(params.size)
        )
        items = (await self.db.execute(stmt)).scalars().all()
        counts = await self._word_counts([i.id for i in items])
        return PageResult(
            items=[self._to_out(i, counts.get(i.id, 0)) for i in items],
            total=total or 0,
            page=params.page,
            size=params.size,
        )

    async def create_library(self, body: WordLibraryCreate) -> WordLibraryOut:
        """创建词库。

        ``un_cmp_word_libraries_tenant_name`` 是**不带** ``deleted_at`` 条件的普通
        唯一约束：删掉「政策词库」再建同名库，插入会撞约束冒 500。故同名软删行
        直接复活（原地重置字段），既不 500 也不会出现两个同名库。
        """
        name = _clean_name(body.name)
        existing = await self._find_library_by_name(name)
        if existing is not None:
            if not is_marked_deleted(existing):
                raise ConflictError(f"词库「{name}」已存在")
            existing.deleted_at = None
            existing.description = body.description
            existing.is_active = body.is_active
            existing.sort_order = body.sort_order
            await self.db.flush()
            await self.db.refresh(existing)
            return await self.library_out(existing)

        row = WordLibrary(
            tenant_id=self.ctx.tenant_id,
            name=name,
            description=body.description,
            is_active=body.is_active,
            sort_order=body.sort_order,
        )
        self.db.add(row)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            # 并发建同名库：查重与插入之间的窗口由唯一约束兜底。
            await self.db.rollback()
            raise ConflictError(f"词库「{name}」已存在") from exc
        await self.db.refresh(row)
        return await self.library_out(row)

    async def get_library(self, library_id: UUID) -> WordLibraryOut:
        """获取单个词库详情。"""
        row = await self.get_library_or_raise(library_id)
        return await self.library_out(row)

    async def update_library(self, library_id: UUID, body: WordLibraryUpdate) -> WordLibraryOut:
        """更新词库字段。"""
        row = await self.get_library_or_raise(library_id)
        data = body.model_dump(exclude_unset=True)
        # NOT NULL 列显式传 null 时忽略：透传到 flush 会炸成 500。
        for key in _LIBRARY_NON_NULLABLE_FIELDS:
            if key in data and data[key] is None:
                data.pop(key)
        if "name" in data:
            name = _clean_name(data["name"])
            if name != row.name:
                clash = await self._find_library_by_name(name, exclude_id=row.id)
                if clash is not None and not is_marked_deleted(clash):
                    raise ConflictError(f"词库「{name}」已存在")
                # 同名软删行同样占着唯一约束，改成它会让改名直接撞约束。
                if clash is not None:
                    raise ConflictError(f"词库「{name}」与已删除的同名词库重名，请换一个名称")
            data["name"] = name
        for k, v in data.items():
            setattr(row, k, v)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            raise ConflictError(f"词库「{data.get('name') or row.name}」已存在") from exc
        await self.db.refresh(row)
        return await self.library_out(row)

    async def delete_library(self, library_id: UUID) -> None:
        """软删词库及库内绑定、扫描绑定。"""
        row = await self.get_library_or_raise(library_id)
        await mark_deleted(self.db, row)
        bindings = (
            (await self.db.execute(select(LibraryWordBinding).where(LibraryWordBinding.library_id == library_id, not_deleted(LibraryWordBinding))))
            .scalars()
            .all()
        )
        for b in bindings:
            await mark_deleted(self.db, b)
        scan_bindings = (
            (
                await self.db.execute(
                    select(ComplianceLibraryBinding).where(
                        ComplianceLibraryBinding.library_id == library_id,
                        not_deleted(ComplianceLibraryBinding),
                    )
                )
            )
            .scalars()
            .all()
        )
        for b in scan_bindings:
            await mark_deleted(self.db, b)

    async def get_library_or_raise(self, library_id: UUID) -> WordLibrary:
        """加载词库并校验租户权限。"""
        row = await self.db.get(WordLibrary, library_id)
        if not row or is_marked_deleted(row):
            raise NotFoundError("词库不存在")
        assert_tenant_access(self.ctx, row.tenant_id)
        return row

    async def ensure_default_library(self) -> WordLibraryOut:
        """确保租户存在默认词库（种子/迁移）。"""
        existing = (
            await self.db.execute(
                select(WordLibrary).where(
                    WordLibrary.tenant_id == self.ctx.tenant_id,
                    WordLibrary.name == DEFAULT_WORD_LIBRARY_NAME,
                    not_deleted(WordLibrary),
                )
            )
        ).scalar_one_or_none()
        if existing:
            return await self.library_out(existing)
        return await self.create_library(WordLibraryCreate(name=DEFAULT_WORD_LIBRARY_NAME, description="系统迁移/种子默认词库"))

    async def _find_library_by_name(self, name: str, *, exclude_id: UUID | None = None) -> WordLibrary | None:
        """按租户 + 名称找词库（**含软删行**，唯一约束对它们同样生效）。"""
        stmt = select(WordLibrary).where(
            WordLibrary.tenant_id == self.ctx.tenant_id,
            WordLibrary.name == name,
        )
        if exclude_id is not None:
            stmt = stmt.where(WordLibrary.id != exclude_id)
        return (await self.db.execute(stmt)).scalars().first()


def _clean_name(raw: object) -> str:
    """名称去空白并拒绝空名。

    ``WordLibraryCreate.name`` 只有 ``min_length=1``：``"   "`` 能过校验，
    strip 之后落库就是一条无名词库，列表里显示为空白行。
    """
    name = str(raw or "").strip()
    if not name:
        raise BadRequestError("词库名称不能为空")
    return name
