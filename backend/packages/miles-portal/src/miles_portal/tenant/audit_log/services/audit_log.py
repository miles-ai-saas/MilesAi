"""租户操作审计写库与分页查询（与运营端 admin 审计分离）。"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.schema import PageParams, PageResult

# 写入助手已下沉 ``miles_core.audit``：它是横切关注点（auth/system/a2a 都要留痕），
# 而非审计域的读侧逻辑。此处 re-export 保持既有 import 路径可用。
from miles_core.audit import write_auth_login_audit, write_tenant_audit_log  # noqa: F401
from miles_core.models.platform.user import User
from miles_core.tenant import TenantContext
from miles_portal.tenant.audit_log.meta import audit_meta_dict
from miles_portal.tenant.audit_log.repositories.audit_log import TenantAuditLogRepository
from miles_portal.tenant.audit_log.schemas.audit_log import TenantAuditLogOut
from miles_portal.tenant.audit_log.schemas.meta import AuditMetaOut

__all__ = ["TenantAuditLogService", "write_auth_login_audit", "write_tenant_audit_log"]


class TenantAuditLogService:
    """租户内操作审计只读列表（写入用 write_tenant_audit_log）。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        self.db = db
        self.ctx = ctx
        self.repo = TenantAuditLogRepository(db)

    async def get_meta(self) -> AuditMetaOut:
        """返回枚举展示字典（无 DB 查询，文案来自 tenant/*/meta.py）。"""
        return AuditMetaOut.model_validate(audit_meta_dict())

    async def list_logs(
        self,
        params: PageParams,
        *,
        user_id: UUID | None = None,
        action: str | None = None,
        resource_type: str | None = None,
    ) -> PageResult[TenantAuditLogOut]:
        """按租户分页查询日志，并批量回填操作用户名。"""
        page = await self.repo.list_by_tenant(
            self.ctx.tenant_id,
            page=params.page,
            size=params.size,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
        )
        user_ids = {row.user_id for row in page.items if row.user_id}
        username_by_id: dict[UUID, str] = {}
        if user_ids:
            result = await self.db.execute(select(User.id, User.username).where(User.id.in_(user_ids)))
            username_by_id = {uid: name for uid, name in result.all()}

        items: list[TenantAuditLogOut] = []
        for row in page.items:
            out = TenantAuditLogOut.model_validate(row)
            if row.user_id:
                out.username = username_by_id.get(row.user_id)
            items.append(out)
        return PageResult(
            items=items,
            total=page.total,
            page=page.page,
            size=page.size,
        )
