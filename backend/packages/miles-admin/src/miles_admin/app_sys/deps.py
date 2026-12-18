"""平台运营后台依赖：管理员认证。

与 core.deps 租户 JWT 完全分离；payload.type 须为 admin_access。
"""

from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_admin.app_sys.session_store import validate_admin_session
from miles_admin.models import PlatformAdmin
from miles_common.exceptions import ForbiddenError, UnauthorizedError
from miles_core.infra.db import get_db
from miles_core.security import safe_decode_token

admin_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AdminContext:
    """注入到 request.state.admin_ctx，供 app_ops 视图使用。"""

    admin_id: UUID  # 平台管理员 ID
    username: str  # 登录名
    role: str  # 管理员角色


async def get_platform_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(admin_bearer),
    db: AsyncSession = Depends(get_db),
) -> AdminContext:
    """Bearer admin JWT → PlatformAdmin 行校验。"""
    if not credentials:
        raise UnauthorizedError("未提供管理员令牌")
    payload = safe_decode_token(credentials.credentials)
    if not payload or payload.get("type") != "admin_access":
        raise UnauthorizedError("无效的管理员令牌")
    raw_admin_id = payload.get("sub")
    if not raw_admin_id:
        raise UnauthorizedError("无效令牌载荷")
    try:
        admin_id = UUID(str(raw_admin_id))
    except (ValueError, TypeError, AttributeError) as exc:
        # 非 UUID 的 sub（手工签发/历史格式）应 401，而不是 UUID() 抛 ValueError 变 500
        raise UnauthorizedError("无效令牌载荷") from exc
    jti = payload.get("jti")
    if not await validate_admin_session(admin_id, str(jti) if jti else None):
        raise UnauthorizedError("会话已失效，请重新登录")
    admin = await db.scalar(
        select(PlatformAdmin).where(
            PlatformAdmin.id == admin_id,
            PlatformAdmin.is_active.is_(True),
        )
    )
    if not admin:
        raise UnauthorizedError("管理员不存在或已禁用")
    request.state.admin_ctx = AdminContext(admin_id=admin.id, username=admin.username, role=admin.role)
    return request.state.admin_ctx


def require_admin_role(*roles: str):
    """super_admin 可访问所有角色受限端点。"""

    async def checker(ctx: AdminContext = Depends(get_platform_admin)) -> AdminContext:
        if roles and ctx.role not in roles and ctx.role != "super_admin":
            raise ForbiddenError(f"需要角色: {', '.join(roles)}")
        return ctx

    return checker
