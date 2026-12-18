"""平台管理员账号治理（仅 super_admin）。"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from miles_admin.app_ops.schemas.admin import (
    ADMIN_ROLES,
    AdminResetPasswordRequest,
    PlatformAdminCreate,
    PlatformAdminOut,
    PlatformAdminUpdate,
)
from miles_admin.app_sys.repositories.admin import PlatformAdminRepository
from miles_admin.app_sys.session_store import revoke_admin_session
from miles_admin.models import PlatformAdmin
from miles_common.exceptions import BadRequestError, ForbiddenError
from miles_common.schema import PageParams, PageResult
from miles_core.security import hash_password

_USERNAME_MIN = 2
_USERNAME_MAX = 64
# bcrypt 拒绝超过 72 字节的密码并抛 ValueError，这里前置映射为 400
_PASSWORD_MAX_BYTES = 72
_EMAIL_MAX = 255
_DISPLAY_NAME_MAX = 128


def _normalize_username(raw: object) -> str:
    username = raw.strip() if isinstance(raw, str) else ""
    if len(username) < _USERNAME_MIN:
        raise BadRequestError(f"用户名至少 {_USERNAME_MIN} 个字符")
    if len(username) > _USERNAME_MAX:
        raise BadRequestError(f"用户名不能超过 {_USERNAME_MAX} 个字符")
    return username


def _validate_password(password: object) -> str:
    if not isinstance(password, str) or not password:
        raise BadRequestError("密码不能为空")
    if len(password.encode("utf-8")) > _PASSWORD_MAX_BYTES:
        raise BadRequestError("密码不能超过 72 字节")
    return password


def _validate_profile_fields(*, email: str | None, display_name: str | None) -> None:
    if email is not None and len(email) > _EMAIL_MAX:
        raise BadRequestError(f"邮箱不能超过 {_EMAIL_MAX} 个字符")
    if display_name is not None and len(display_name) > _DISPLAY_NAME_MAX:
        raise BadRequestError(f"显示名称不能超过 {_DISPLAY_NAME_MAX} 个字符")


class AdminManagementService:
    """平台管理员账号管理：角色白名单校验，禁用/改密后吊销会话。"""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = PlatformAdminRepository(db)

    def _validate_role(self, role: str) -> None:
        if role not in ADMIN_ROLES:
            raise BadRequestError(f"无效角色，可选: {', '.join(sorted(ADMIN_ROLES))}")

    async def list_admins(self, params: PageParams) -> PageResult[PlatformAdminOut]:
        """分页列出管理员（按创建时间倒序）。"""
        page = await self.repo.list_page(
            page=params.page,
            size=params.size,
            order_by=PlatformAdmin.created_at.desc(),
        )
        return PageResult(
            items=[PlatformAdminOut.model_validate(a) for a in page.items],
            total=page.total,
            page=page.page,
            size=page.size,
        )

    async def create_admin(self, body: PlatformAdminCreate) -> PlatformAdminOut:
        """创建管理员；校验角色合法与用户名唯一，密码哈希后入库。"""
        self._validate_role(body.role)
        username = _normalize_username(body.username)
        _validate_password(body.password)
        _validate_profile_fields(email=body.email, display_name=body.display_name)
        if await self.repo.get_by_username(username):
            raise BadRequestError("用户名已存在")
        admin = await self.repo.create(
            username=username,
            email=body.email,
            display_name=body.display_name,
            hashed_password=hash_password(body.password),
            role=body.role,
            is_active=True,
        )
        await self.db.refresh(admin)
        return PlatformAdminOut.model_validate(admin)

    async def update_admin(
        self,
        admin_id: UUID,
        body: PlatformAdminUpdate,
        *,
        actor_id: UUID,
    ) -> PlatformAdminOut:
        """更新管理员资料/角色/启停；禁止禁用当前账号，禁用时吊销其会话。"""
        admin = await self.repo.get_by_id_or_raise(admin_id, label="管理员不存在")
        _validate_profile_fields(email=body.email, display_name=body.display_name)
        if body.role is not None:
            self._validate_role(body.role)
            admin.role = body.role
        if body.email is not None:
            admin.email = body.email
        if body.display_name is not None:
            admin.display_name = body.display_name
        if body.is_active is not None:
            if admin_id == actor_id and not body.is_active:
                raise ForbiddenError("不能禁用当前登录账号")
            admin.is_active = body.is_active
            if not body.is_active:
                await revoke_admin_session(admin_id)
        await self.db.flush()
        return PlatformAdminOut.model_validate(admin)

    async def disable_admin(self, admin_id: UUID, *, actor_id: UUID) -> None:
        """禁用管理员并吊销其会话；不允许禁用当前登录账号。"""
        if admin_id == actor_id:
            raise ForbiddenError("不能禁用当前登录账号")
        admin = await self.repo.get_by_id_or_raise(admin_id, label="管理员不存在")
        admin.is_active = False
        await revoke_admin_session(admin_id)
        await self.db.flush()

    async def reset_password(self, admin_id: UUID, body: AdminResetPasswordRequest) -> None:
        """重置管理员密码并吊销其会话。"""
        admin = await self.repo.get_by_id_or_raise(admin_id, label="管理员不存在")
        _validate_password(body.new_password)
        admin.hashed_password = hash_password(body.new_password)
        await revoke_admin_session(admin_id)
        await self.db.flush()
