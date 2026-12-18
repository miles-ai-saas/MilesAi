"""租户用户 CRUD 与角色绑定。"""

from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_core.audit import write_tenant_audit_log
from miles_core.models.platform.user import User
from miles_core.security import hash_password
from miles_core.service import BaseService
from miles_core.soft_delete import is_marked_deleted, mark_deleted
from miles_core.tenant import TenantContext, assert_tenant_access, resolve_tenant_id, tenant_filters
from miles_portal.tenant.auth.services.auth import AuthService
from miles_portal.tenant.system.repositories.user import UserRepository
from miles_portal.tenant.system.schemas.user import UserBatchRequest, UserCreate, UserOut, UserUpdate


def to_user_out(user: User) -> UserOut:
    """ORM User（含 roles）转 API 输出。"""
    return UserOut(
        id=user.id,
        username=user.username,
        email=user.email,
        phone=user.phone,
        tenant_id=user.tenant_id,
        is_active=user.is_active,
        is_superuser=user.is_superuser,
        role_codes=[r.code for r in user.roles],
    )


class UserService(BaseService):
    """租户用户管理；create 时 resolve_tenant_id 限制非超管只能建本租户用户。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        super().__init__(db, ctx)
        self.repo = UserRepository(db)

    async def _audit(
        self,
        user: User,
        action: str,
        *,
        request: Request | None,
        detail: dict | None = None,
    ) -> None:
        """写用户域审计：``resource_type``/``resource_id`` 恒由 ``user`` 推导。

        这两项是审计检索依据，散落在 8 个调用点手写容易漂移（漏记或写错类型），
        收敛到一处后各调用点只需给出 ``action`` 与可选 ``detail``。
        """
        await write_tenant_audit_log(
            self.db,
            self.ctx,
            action=action,
            resource_type="user",
            resource_id=str(user.id),
            request=request,
            detail=detail,
        )

    async def list_users(
        self,
        params: PageParams,
        *,
        tenant_id: UUID | None = None,
    ) -> PageResult[UserOut]:
        """分页查询可见租户用户并预加载角色。"""
        filters = tenant_filters(
            self.ctx,
            User.tenant_id,
            requested_tenant_id=tenant_id,
        )
        page = await self.repo.list_with_roles(
            page=params.page,
            size=params.size,
            filters=filters,
            order_by=User.created_at.desc(),
        )
        return PageResult(
            items=[to_user_out(u) for u in page.items],
            total=page.total,
            page=page.page,
            size=page.size,
        )

    async def create_user(self, body: UserCreate, *, request: Request | None = None) -> UserOut:
        """创建用户并绑定角色、写审计；用户名重复抛 BadRequestError。"""
        tenant_id = resolve_tenant_id(self.ctx, body.tenant_id)
        await self.repo.ensure_username_unique(body.username)
        user = await self.repo.create(
            tenant_id=tenant_id,
            username=body.username,
            email=body.email,
            phone=body.phone,
            hashed_password=hash_password(body.password),
        )
        if body.role_ids:
            user.roles = await self.repo.load_roles(body.role_ids, tenant_id=tenant_id)
        await self.db.flush()
        await self.db.refresh(user, ["roles"])
        await self._audit(user, "user.create", request=request, detail={"username": user.username})
        return to_user_out(user)

    async def update_user(self, user_id: UUID, body: UserUpdate, *, request: Request | None = None) -> UserOut:
        """更新用户基础字段与角色，并写审计；跨租户访问抛 ForbiddenError。"""
        user = await self.repo.get_with_roles(user_id)
        if not user or is_marked_deleted(user):
            raise NotFoundError("用户不存在")
        assert_tenant_access(self.ctx, user.tenant_id)

        data = body.model_dump(exclude_unset=True)
        role_ids = data.pop("role_ids", None)
        await self.repo.update_fields(user, data)
        if role_ids is not None:
            # 按目标用户所属租户限制可分配角色，防止跨租户/已软删角色被挂上
            user.roles = await self.repo.load_roles(role_ids, tenant_id=user.tenant_id)
        await self.db.refresh(user, ["roles"])
        await self._audit(
            user,
            "user.update",
            request=request,
            detail={"fields": list(body.model_dump(exclude_unset=True).keys())},
        )
        return to_user_out(user)

    async def reset_password(self, user_id: UUID, password: str, *, request: Request | None = None) -> UserOut:
        """重置密码并吊销该用户全部会话，随后写审计。"""
        user = await self.repo.get_with_roles(user_id)
        if not user or is_marked_deleted(user):
            raise NotFoundError("用户不存在")
        assert_tenant_access(self.ctx, user.tenant_id)
        if len(password) < 6:
            raise BadRequestError("密码至少 6 位")
        user.hashed_password = hash_password(password)
        await self.db.flush()
        await AuthService(self.db, self.ctx).admin_revoke_user_sessions(user.id)
        await self._audit(user, "user.reset_password", request=request)
        await self.db.refresh(user, ["roles"])
        return to_user_out(user)

    async def get_user_or_raise(self, user_id: UUID) -> User:
        """按 ID 取用户并做租户访问校验；不存在或已软删抛 NotFoundError。"""
        user = await self.repo.get_with_roles(user_id)
        if not user or is_marked_deleted(user):
            raise NotFoundError("用户不存在")
        assert_tenant_access(self.ctx, user.tenant_id)
        return user

    async def deactivate_user(self, user_id: UUID, *, request: Request | None = None) -> UserOut:
        """软删用户：改名/改邮箱释放唯一键并吊销会话，写审计；禁止删除当前用户。"""
        user = await self.repo.get_with_roles(user_id)
        if not user or is_marked_deleted(user):
            raise NotFoundError("用户不存在")
        assert_tenant_access(self.ctx, user.tenant_id)
        if user.id == self.ctx.user_id:
            raise BadRequestError("不能删除当前登录用户")
        user.is_active = False
        suffix = user.id.hex[:8]
        user.username = f"{user.username}__deleted__{suffix}"
        user.email = f"deleted+{suffix}+{user.email}"
        await mark_deleted(self.db, user)
        await AuthService(self.db, self.ctx).admin_revoke_user_sessions(user.id)
        await self._audit(user, "user.deactivate", request=request)
        await self.db.refresh(user, ["roles"])
        return to_user_out(user)

    async def batch_deactivate(self, user_ids: list[UUID], *, request: Request | None = None) -> dict:
        """批量软删；跳过当前用户、越权或已删用户，返回成功/跳过计数。"""
        deactivated = 0
        skipped = 0
        for uid in user_ids:
            if uid == self.ctx.user_id:
                skipped += 1
                continue
            user = await self.repo.get_with_roles(uid)
            if not user or is_marked_deleted(user) or not user.is_active:
                skipped += 1
                continue
            try:
                assert_tenant_access(self.ctx, user.tenant_id)
            except ForbiddenError:
                skipped += 1
                continue
            user.is_active = False
            suffix = user.id.hex[:8]
            user.username = f"{user.username}__deleted__{suffix}"
            user.email = f"deleted+{suffix}+{user.email}"
            await mark_deleted(self.db, user)
            await AuthService(self.db, self.ctx).admin_revoke_user_sessions(user.id)
            await self._audit(user, "user.deactivate", request=request, detail={"batch": True})
            deactivated += 1
        return {"deactivated": deactivated, "skipped": skipped}

    async def batch_apply(self, body: UserBatchRequest, *, request: Request | None = None) -> dict:
        """批量启用/禁用、赋角色或软删。"""
        if body.action == "deactivate":
            return await self.batch_deactivate(body.user_ids, request=request)

        processed = 0
        skipped = 0
        roles = None
        if body.action == "assign_roles" and body.role_ids is not None:
            # 非超管仅可分配本租户/平台角色；超管可跨租户批量赋角色
            roles = await self.repo.load_roles(
                body.role_ids,
                tenant_id=None if self.ctx.is_superuser else self.ctx.tenant_id,
            )

        async def audit_user_update(user: User, detail: dict) -> None:
            """enable/disable/assign_roles 三处都是同一动作，只让 detail 分化。"""
            await self._audit(user, "user.update", request=request, detail=detail)

        for uid in body.user_ids:
            if uid == self.ctx.user_id and body.action in ("disable", "deactivate"):
                skipped += 1
                continue
            user = await self.repo.get_with_roles(uid)
            if not user or is_marked_deleted(user):
                skipped += 1
                continue
            try:
                assert_tenant_access(self.ctx, user.tenant_id)
            except ForbiddenError:
                skipped += 1
                continue

            if body.action == "enable":
                if not user.is_active:
                    user.is_active = True
                    await audit_user_update(user, {"batch": True, "is_active": True})
                    processed += 1
                else:
                    skipped += 1
            elif body.action == "disable":
                if user.is_active:
                    user.is_active = False
                    await AuthService(self.db, self.ctx).admin_revoke_user_sessions(user.id)
                    await audit_user_update(user, {"batch": True, "is_active": False})
                    processed += 1
                else:
                    skipped += 1
            elif body.action == "assign_roles" and roles is not None:
                user.roles = list(roles)
                await audit_user_update(user, {"batch": True, "role_ids": [str(r) for r in body.role_ids or []]})
                processed += 1

        await self.db.flush()
        return {"processed": processed, "skipped": skipped, "action": body.action}
