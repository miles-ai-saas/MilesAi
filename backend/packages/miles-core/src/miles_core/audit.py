"""租户操作审计写入（append-only，表 ``aud_logs``）。

为什么在 ``miles_core`` 而不在 ``tenant/audit_log``：写入是**横切关注点** —— ``auth``
（登录）、``system``（账号/存储配额变更）、``a2a``（对外调用）都要记一笔，但它们跟
「审计查询页」毫无关系。这些写入原先指向 ``tenant/audit_log/services``，于是每个需要
留痕的域都多出一条指向审计域的 import 边，而实际调用只是「往表里插一行」。

审计域保留的是**读**：分页查询、筛选字典（``TenantAuditLogService`` / meta）。
写入放这里，与 ORM（``miles_core.models.audit_log``）同层，任何域都可调用而不产生耦合。

契约（调用方必须遵守）：**不 commit**，由调用方会话收尾 —— 审计与业务变更同事务，
业务回滚时审计一起回滚，不会留下「记了但没做」的假记录。
"""

from __future__ import annotations

from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.models.audit_log.models import TenantAuditLog
from miles_core.tenant import TenantContext


async def _create_row(db: AsyncSession, **fields: object) -> None:
    """插一条审计行并 flush（不 commit），保留给两个公开函数复用。"""
    db.add(TenantAuditLog(**fields))
    await db.flush()


async def write_tenant_audit_log(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    action: str,
    resource_type: str | None = None,
    resource_id: str | None = None,
    request: Request | None = None,
    detail: dict | None = None,
    user_id: UUID | None = None,
) -> None:
    """业务变更成功后写入；不 commit（由调用方会话收尾）。"""
    ip = None
    user_agent = None
    if request:
        ip = request.client.host if request.client else None
        user_agent = request.headers.get("user-agent")
    await _create_row(
        db,
        tenant_id=ctx.tenant_id,
        user_id=user_id or ctx.user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=ip,
        user_agent=user_agent,
        detail=detail or {},
    )


async def write_auth_login_audit(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    """登录成功后写入审计（此时尚无 ``TenantContext``，故显式传 ``tenant_id``）。"""
    await _create_row(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        action="auth.login",
        resource_type="user",
        resource_id=str(user_id),
        ip_address=ip,
        user_agent=(user_agent or "")[:512] or None,
        detail={},
    )
