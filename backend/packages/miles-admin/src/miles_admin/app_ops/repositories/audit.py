"""运营端审计日志仓储：写入与查询。"""

from uuid import UUID

from fastapi import Request
from sqlalchemy import distinct, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_admin.models import AuditLog, PlatformAdmin
from miles_core.repository import BaseRepository

# 列宽上限（与 adm_audit_logs 表定义一致）；超长请求头/路径截断，避免审计写库 DataError 500。
_ACTION_MAX = 128
_RESOURCE_MAX = 64
_IP_MAX = 64
_USER_AGENT_MAX = 512


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    return value[:limit]


class AuditLogRepository(BaseRepository[AuditLog]):
    """审计日志读写仓储。"""

    def __init__(self, db: AsyncSession) -> None:
        super().__init__(db, AuditLog)

    async def append(
        self,
        *,
        admin_id: UUID | None,
        action: str,
        tenant_id: UUID | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        request: Request | None = None,
        detail: dict | None = None,
    ) -> AuditLog:
        """新增一条审计记录；传入 Request 时自动提取客户端 IP 与 User-Agent。"""
        ip = None
        ua = None
        if request:
            ip = request.client.host if request.client else None
            ua = request.headers.get("user-agent")
        return await self.create(
            admin_id=admin_id,
            tenant_id=tenant_id,
            action=_clip(action, _ACTION_MAX) or "",
            resource_type=_clip(resource_type, _RESOURCE_MAX),
            resource_id=_clip(resource_id, _RESOURCE_MAX),
            ip_address=_clip(ip, _IP_MAX),
            user_agent=_clip(ua, _USER_AGENT_MAX),
            detail=detail or {},
        )

    async def list_distinct_actions(self) -> list[str]:
        """返回已出现过的 action 去重列表（按字典序升序）。"""
        stmt = select(distinct(AuditLog.action)).order_by(AuditLog.action)
        return list((await self.db.execute(stmt)).scalars().all())

    async def list_audit_admins(self) -> list[PlatformAdmin]:
        """返回产生过审计记录的管理员（按用户名升序）。"""
        stmt = select(PlatformAdmin).join(AuditLog, AuditLog.admin_id == PlatformAdmin.id).distinct().order_by(PlatformAdmin.username)
        return list((await self.db.execute(stmt)).scalars().all())

    async def load_admin_usernames(self, admin_ids: set[UUID]) -> dict[UUID, str]:
        """按 admin_id 批量查询用户名映射，供列表补全展示。"""
        if not admin_ids:
            return {}
        stmt = select(PlatformAdmin.id, PlatformAdmin.username).where(PlatformAdmin.id.in_(admin_ids))
        rows = (await self.db.execute(stmt)).all()
        return {row[0]: row[1] for row in rows}
