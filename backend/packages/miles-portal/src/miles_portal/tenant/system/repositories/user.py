"""租户用户仓储。"""

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from miles_core.models.platform.role import Role
from miles_core.models.platform.user import User
from miles_core.repository import BaseRepository
from miles_core.soft_delete import not_deleted


class UserRepository(BaseRepository[User]):
    """用户表；登录与 RBAC 预加载 roles。"""

    def __init__(self, db: AsyncSession) -> None:
        super().__init__(db, User)

    _with_roles = [selectinload(User.roles)]

    async def get_with_roles(self, user_id: UUID) -> User | None:
        """按 ID 加载用户及 roles；已软删或不存在返回 None。"""
        stmt = select(User).where(User.id == user_id, not_deleted(User)).options(*self._with_roles)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_by_username(self, username: str) -> User | None:
        """AuthService.login 按用户名查找（含已删用户需上层再判）。"""
        return await self.get_one(User.username == username)

    async def ensure_username_unique(self, username: str) -> None:
        """校验用户名全局唯一，冲突抛 BadRequestError。"""
        await self.ensure_unique(User.username, username, message="用户名已存在")

    async def list_with_roles(self, **kwargs):
        """分页查询用户并预加载 roles。"""
        return await self.list_page(options=self._with_roles, **kwargs)

    async def load_roles(self, role_ids: list[UUID], *, tenant_id: UUID | None = None) -> list[Role]:
        """按 ID 批量加载未软删角色；空输入返回空列表。

        传入 ``tenant_id`` 时仅返回该租户角色或平台级角色（``tenant_id IS NULL``），
        防止租户管理员通过构造 ``role_ids`` 给用户挂上其他租户角色或已删角色。
        """
        if not role_ids:
            return []
        conditions = [Role.id.in_(role_ids), not_deleted(Role)]
        if tenant_id is not None:
            conditions.append(or_(Role.tenant_id == tenant_id, Role.tenant_id.is_(None)))
        result = await self.db.execute(select(Role).where(*conditions))
        return list(result.scalars().all())
