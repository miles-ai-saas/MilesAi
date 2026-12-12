"""词库内词条绑定。"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_core.models.compliance.models import LibraryWordBinding, SensitiveWordEntry, WordLibrary
from miles_core.soft_delete import is_marked_deleted, mark_deleted, not_deleted, utc_now
from miles_core.tenant import assert_tenant_access
from miles_portal.tenant.compliance.schemas.compliance import (
    LibraryWordBatchCreate,
    LibraryWordCreate,
    LibraryWordOut,
    LibraryWordUpdate,
)
from miles_portal.tenant.compliance.services.word_resolve import get_or_create_entry


class LibraryWordMixin:
    """词库内词条（绑定）维护。"""

    def binding_out(self, binding: LibraryWordBinding, word: str) -> LibraryWordOut:
        """组装 ``LibraryWordOut``。"""
        return LibraryWordOut(
            id=binding.id,
            library_id=binding.library_id,
            entry_id=binding.entry_id,
            word=word,
            action=binding.action,
            is_active=binding.is_active,
            created_at=binding.created_at,
        )

    async def list_library_words(self, library_id: UUID, params: PageParams) -> PageResult[LibraryWordOut]:
        """分页列出词库内词条。"""
        await self.get_library_or_raise(library_id)
        filters = [
            LibraryWordBinding.library_id == library_id,
            not_deleted(LibraryWordBinding),
            not_deleted(SensitiveWordEntry),
        ]
        total = await self.db.scalar(
            select(func.count()).select_from(LibraryWordBinding).join(SensitiveWordEntry, SensitiveWordEntry.id == LibraryWordBinding.entry_id).where(*filters)
        )
        stmt = (
            select(LibraryWordBinding, SensitiveWordEntry.word)
            .join(SensitiveWordEntry, SensitiveWordEntry.id == LibraryWordBinding.entry_id)
            .where(*filters)
            .order_by(LibraryWordBinding.created_at.desc())
            .offset((params.page - 1) * params.size)
            .limit(params.size)
        )
        rows = (await self.db.execute(stmt)).all()
        return PageResult(
            items=[self.binding_out(b, w) for b, w in rows],
            total=total or 0,
            page=params.page,
            size=params.size,
        )

    async def add_library_word(self, library_id: UUID, body: LibraryWordCreate) -> LibraryWordOut:
        """向词库添加词条（自动建 entry）。"""
        lib = await self.get_library_or_raise(library_id)
        entry = await get_or_create_entry(self.db, tenant_id=lib.tenant_id, word=body.word)
        binding = await self._binding_for(library_id, entry.id)
        if binding is not None and not is_marked_deleted(binding):
            raise BadRequestError("该词已存在于本词库")
        if binding is not None:
            # ``un_cmp_library_word_bindings_lib_entry`` 不含 deleted_at：把词从库里
            # 删掉再加回来，插入新行会撞约束。原地复活旧绑定并覆盖本次配置。
            binding.deleted_at = None
            binding.action = body.action
            binding.is_active = body.is_active
            await self.db.flush()
            return self.binding_out(binding, entry.word)

        binding = LibraryWordBinding(library_id=library_id, entry_id=entry.id, action=body.action, is_active=body.is_active)
        self.db.add(binding)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            # 并发添加同一个词：查重与插入之间的窗口由唯一约束兜底。
            await self.db.rollback()
            raise BadRequestError("该词已存在于本词库") from exc
        await self.db.refresh(binding)
        return self.binding_out(binding, entry.word)

    async def batch_add_library_words(self, library_id: UUID, body: LibraryWordBatchCreate) -> list[LibraryWordOut]:
        """批量添加词条（重复词跳过）。

        逐条走 ``add_library_word`` 会为每个词打 3~4 次库（查 entry、查绑定、flush、
        refresh）：200 词的批次就是近千次往返。这里先把词面归一化去重，再用两次
        ``IN`` 查询一次性取回已有 entry / 绑定，最后只为缺失的词建行。
        """
        lib = await self.get_library_or_raise(library_id)
        wanted: dict[str, LibraryWordCreate] = {}
        for item in body.words:
            # 同一批里重复词面只保留第一条（与「重复词跳过」语义一致）。
            wanted.setdefault(str(item.word or "").strip(), item)
        wanted.pop("", None)
        if not wanted:
            return []

        entry_map = await self._entries_by_word(lib.tenant_id, list(wanted))
        created_entries = [word for word in wanted if word not in entry_map]
        for word in created_entries:
            entry = SensitiveWordEntry(tenant_id=lib.tenant_id, word=word, created_at=utc_now(), updated_at=utc_now())
            self.db.add(entry)
            entry_map[word] = entry
        # 新建 entry 要先拿到 id 才能建绑定。
        if created_entries:
            await self.db.flush()

        binding_map = await self._bindings_by_entry(library_id, [e.id for e in entry_map.values()])
        out: list[LibraryWordOut] = []
        pending: list[tuple[LibraryWordBinding, str]] = []
        for word, item in wanted.items():
            entry = entry_map[word]
            binding = binding_map.get(entry.id)
            if binding is not None and not is_marked_deleted(binding):
                continue
            if binding is not None:
                # 同 add_library_word：软删绑定占着唯一约束，原地复活。
                binding.deleted_at = None
                binding.action = item.action
                binding.is_active = item.is_active
                out.append(self.binding_out(binding, word))
                continue
            new_binding = LibraryWordBinding(
                library_id=library_id,
                entry_id=entry.id,
                action=item.action,
                is_active=item.is_active,
                # 批量路径不逐条 refresh；时间戳显式写入，避免响应里 created_at 为 None。
                created_at=utc_now(),
                updated_at=utc_now(),
            )
            self.db.add(new_binding)
            pending.append((new_binding, word))
        if pending or out:
            await self.db.flush()
        out.extend(self.binding_out(b, w) for b, w in pending)
        return out

    async def update_library_word(self, library_id: UUID, binding_id: UUID, body: LibraryWordUpdate) -> LibraryWordOut:
        """更新库内词条绑定属性。"""
        await self.get_library_or_raise(library_id)
        binding = await self.get_binding_or_raise(binding_id, library_id)
        data = body.model_dump(exclude_unset=True)
        # action / is_active 都是 NOT NULL：显式传 null 时忽略，否则 flush 时炸成 500。
        for key in ("action", "is_active"):
            if key in data and data[key] is None:
                data.pop(key)
        for k, v in data.items():
            setattr(binding, k, v)
        await self.db.flush()
        entry = await self.db.get(SensitiveWordEntry, binding.entry_id)
        return self.binding_out(binding, entry.word if entry else "")

    async def delete_library_word(self, library_id: UUID, binding_id: UUID) -> None:
        """软删库内词条绑定。"""
        await self.get_library_or_raise(library_id)
        binding = await self.get_binding_or_raise(binding_id, library_id)
        await mark_deleted(self.db, binding)

    async def get_binding_or_raise(self, binding_id: UUID, library_id: UUID) -> LibraryWordBinding:
        """加载库内绑定并校验词库归属。"""
        row = await self.db.get(LibraryWordBinding, binding_id)
        if not row or is_marked_deleted(row) or row.library_id != library_id:
            raise NotFoundError("词条关联不存在")
        lib = await self.db.get(WordLibrary, library_id)
        if lib:
            assert_tenant_access(self.ctx, lib.tenant_id)
        return row

    async def _binding_for(self, library_id: UUID, entry_id: UUID) -> LibraryWordBinding | None:
        """查库内绑定（**含软删行**：唯一约束对它们同样生效）。"""
        return (
            await self.db.execute(
                select(LibraryWordBinding).where(
                    LibraryWordBinding.library_id == library_id,
                    LibraryWordBinding.entry_id == entry_id,
                )
            )
        ).scalar_one_or_none()

    async def _bindings_by_entry(self, library_id: UUID, entry_ids: list[UUID]) -> dict[UUID, LibraryWordBinding]:
        """批量取库内绑定（含软删行），供 batch 判定「已存在 / 需复活」。"""
        if not entry_ids:
            return {}
        rows = (
            (
                await self.db.execute(
                    select(LibraryWordBinding).where(
                        LibraryWordBinding.library_id == library_id,
                        LibraryWordBinding.entry_id.in_(entry_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        return {row.entry_id: row for row in rows}

    async def _entries_by_word(self, tenant_id: UUID, words: list[str]) -> dict[str, SensitiveWordEntry]:
        """一次性取回已有词条（含软删行）。"""
        rows = (
            (
                await self.db.execute(
                    select(SensitiveWordEntry).where(
                        SensitiveWordEntry.tenant_id == tenant_id,
                        SensitiveWordEntry.word.in_(words),
                    )
                )
            )
            .scalars()
            .all()
        )
        by_word: dict[str, SensitiveWordEntry] = {}
        for row in rows:
            # 软删词条占着 ``un_cmp_sensitive_word_entries_tenant_word``：复活它，
            # 否则插入同名新行会撞唯一约束冒 500。
            row.deleted_at = None
            by_word[row.word] = row
        return by_word
