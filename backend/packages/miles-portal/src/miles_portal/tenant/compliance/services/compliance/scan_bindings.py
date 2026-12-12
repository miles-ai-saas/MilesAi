"""租户扫描词库绑定。"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, ConflictError
from miles_core.models.compliance.models import (
    COMPLIANCE_SCOPE_TENANT,
    ComplianceLibraryBinding,
    WordLibrary,
)
from miles_core.soft_delete import is_marked_deleted, mark_deleted, not_deleted
from miles_portal.tenant.compliance.schemas.compliance import (
    ComplianceScanBindingsOut,
    ComplianceScanBindingsUpdate,
)


class ComplianceScanBindingsMixin:
    """租户参与扫描的词库绑定维护。"""

    async def get_scan_bindings(self) -> ComplianceScanBindingsOut:
        """查询当前租户参与扫描的词库绑定。"""
        libs = await self.list_libraries_query(active_only=False)
        bound_ids = set(
            (
                await self.db.execute(
                    select(ComplianceLibraryBinding.library_id).where(
                        ComplianceLibraryBinding.tenant_id == self.ctx.tenant_id,
                        ComplianceLibraryBinding.scope == COMPLIANCE_SCOPE_TENANT,
                        not_deleted(ComplianceLibraryBinding),
                    )
                )
            )
            .scalars()
            .all()
        )
        counts = await self._word_counts([lib.id for lib in libs])
        out_libs = [self._to_out(lib, counts.get(lib.id, 0)) for lib in libs]
        return ComplianceScanBindingsOut(library_ids=list(bound_ids), libraries=out_libs)

    async def set_scan_bindings(self, body: ComplianceScanBindingsUpdate) -> ComplianceScanBindingsOut:
        """全量更新租户扫描词库绑定。"""
        wanted = set(body.library_ids)
        if wanted:
            found = (
                (
                    await self.db.execute(
                        select(WordLibrary.id).where(
                            WordLibrary.id.in_(wanted),
                            WordLibrary.tenant_id == self.ctx.tenant_id,
                            not_deleted(WordLibrary),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if len(found) != len(wanted):
                raise BadRequestError("部分词库不存在或无权访问")
        existing = (
            # 含软删行：``un_cmp_compliance_library_bindings_tenant_lib_scope`` 不含
            # deleted_at，解绑后再绑定必须原地复活，否则插入会撞唯一约束冒 500。
            (
                await self.db.execute(
                    select(ComplianceLibraryBinding).where(
                        ComplianceLibraryBinding.tenant_id == self.ctx.tenant_id,
                        ComplianceLibraryBinding.scope == COMPLIANCE_SCOPE_TENANT,
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_map = {b.library_id: b for b in existing}
        for lib_id, row in list(existing_map.items()):
            if lib_id not in wanted and not is_marked_deleted(row):
                await mark_deleted(self.db, row)
        for lib_id in wanted:
            row = existing_map.get(lib_id)
            if row is None:
                self.db.add(
                    ComplianceLibraryBinding(
                        tenant_id=self.ctx.tenant_id,
                        library_id=lib_id,
                        scope=COMPLIANCE_SCOPE_TENANT,
                    )
                )
            elif is_marked_deleted(row):
                row.deleted_at = None
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            raise ConflictError("扫描词库绑定并发更新冲突，请重试") from exc
        return await self.get_scan_bindings()
