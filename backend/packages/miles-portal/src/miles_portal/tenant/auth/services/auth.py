"""租户用户登录、JWT 签发与 Redis 会话。"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from miles_common.exceptions import BadRequestError, UnauthorizedError
from miles_core.audit import write_auth_login_audit
from miles_core.auth import login_guard, session_store
from miles_core.models.platform.role import Role
from miles_core.models.platform.user import User
from miles_core.security import decode_token, issue_tokens_for_user, verify_password
from miles_core.service import BaseService
from miles_core.soft_delete import not_deleted
from miles_core.tenant import TenantContext
from miles_portal.tenant.auth.schemas.auth import LoginRequest, TokenResponse, UserInfo, UserSessionOut
from miles_portal.tenant.system.repositories.user import UserRepository


class AuthService(BaseService):
    """access/refresh 双令牌；多设备会话 + jti 黑名单。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext | None = None) -> None:
        super().__init__(db, ctx)
        self.users = UserRepository(db)

    async def login(
        self,
        body: LoginRequest,
        *,
        user_agent: str | None = None,
        ip: str | None = None,
    ) -> TokenResponse:
        """校验用户名密码并签发双令牌；写登录审计、登记 Redis 会话。

        失败按「用户名 + 来源 IP」计数，达到阈值后**先于查库**拒绝，避免撞库把
        无效尝试放大成数据库压力；仅密码错误计数，账号被禁用 / 删除不计数。
        """
        await login_guard.assert_login_allowed(body.username, ip)
        user = await self.users.get_by_username(body.username)
        if not user or not verify_password(body.password, user.hashed_password):
            await login_guard.record_login_failure(body.username, ip)
            raise UnauthorizedError("用户名或密码错误")
        if getattr(user, "deleted_at", None) is not None:
            raise UnauthorizedError("用户已删除")
        if not user.is_active:
            raise UnauthorizedError("用户已禁用")
        await login_guard.clear_login_failures(body.username, ip)
        access, refresh = issue_tokens_for_user(user)
        await session_store.register_session(user.id, access, user_agent=user_agent, ip=ip)
        await write_auth_login_audit(
            self.db,
            tenant_id=user.tenant_id,
            user_id=user.id,
            ip=ip,
            user_agent=user_agent,
        )
        return TokenResponse(access_token=access, refresh_token=refresh)

    async def logout(
        self,
        user_id: UUID,
        *,
        access_token: str | None = None,
        current_jti: str | None = None,
    ) -> None:
        """登出：将 access 加入 jti 黑名单并吊销当前会话。"""
        if access_token:
            await session_store.blacklist_token(access_token)
        if current_jti:
            await session_store.revoke_session(user_id, current_jti)

    async def refresh(
        self,
        refresh_token: str | None,
        *,
        user_agent: str | None = None,
        ip: str | None = None,
    ) -> TokenResponse:
        """用 refresh 令牌换新双令牌；缺失或类型错误分别抛 BadRequest/Unauthorized。"""
        if not refresh_token:
            raise BadRequestError("缺少 refresh_token")
        payload = decode_token(refresh_token)
        if payload.get("type") != "refresh":
            raise UnauthorizedError("令牌类型错误")
        user_id = payload.get("sub")
        try:
            uid = UUID(str(user_id))
        except (ValueError, TypeError, AttributeError) as exc:
            # 令牌 sub 缺失/非 UUID（如手工签发或历史格式）应 401，而不是 500
            raise UnauthorizedError("无效的令牌主体") from exc
        user = await self.users.get_one(
            User.id == uid,
            User.is_active.is_(True),
            not_deleted(User),
        )
        if not user:
            raise UnauthorizedError("用户不存在")
        access, new_refresh = issue_tokens_for_user(user)
        await session_store.register_session(user.id, access, user_agent=user_agent, ip=ip)
        return TokenResponse(access_token=access, refresh_token=new_refresh)

    async def get_me(self, ctx: TenantContext) -> UserInfo:
        """返回当前用户资料与权限（超管为 ``["*"]``）。"""
        result = await self.db.execute(
            select(User).where(User.id == ctx.user_id, not_deleted(User)).options(selectinload(User.roles).selectinload(Role.permissions))
        )
        user = result.scalar_one_or_none()
        if not user:
            # 令牌仍有效但用户已被软删：401 而不是 scalar_one 的 NoResultFound 500
            raise UnauthorizedError("用户不存在")
        perms = sorted(ctx.permissions) if not ctx.is_superuser else ["*"]
        return UserInfo(
            id=user.id,
            username=user.username,
            email=user.email,
            tenant_id=user.tenant_id,
            is_superuser=user.is_superuser,
            permissions=perms,
        )

    async def list_sessions(self, user_id: UUID, *, current_jti: str | None = None) -> list[UserSessionOut]:
        """列出用户多设备会话，标记当前 jti。"""
        rows = await session_store.list_sessions(user_id)
        return [
            UserSessionOut(
                jti=r["jti"],
                user_agent=r.get("user_agent") or None,
                ip=r.get("ip") or None,
                created_at=r.get("created_at") or "",
                last_seen_at=r.get("last_seen_at"),
                is_current=bool(current_jti and r.get("jti") == current_jti),
            )
            for r in rows
        ]

    async def revoke_session(self, user_id: UUID, jti: str, *, current_jti: str | None = None) -> None:
        """下线指定会话；不允许下线当前会话（抛 BadRequestError）。"""
        if current_jti and jti == current_jti:
            raise BadRequestError("不能下线当前会话，请使用登出")
        await session_store.revoke_session(user_id, jti)

    async def revoke_other_sessions(self, user_id: UUID, *, keep_jti: str | None) -> int:
        """保留 keep_jti 会话，吊销其余会话并返回吊销数。"""
        return await session_store.revoke_all_sessions(user_id, keep_jti=keep_jti)

    async def admin_revoke_user_sessions(self, user_id: UUID) -> int:
        """管理员吊销目标用户全部会话，返回吊销数。"""
        return await session_store.revoke_all_sessions(user_id)
