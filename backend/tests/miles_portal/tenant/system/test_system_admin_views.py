"""角色/租户存储/租户/用户视图路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.system.schemas.role import RoleCreate, RoleUpdate
from miles_portal.tenant.system.schemas.tenant import TenantCreate, TenantUpdate
from miles_portal.tenant.system.schemas.tenant_storage import TenantObjectStorageUpsert
from miles_portal.tenant.system.schemas.user import (
    UserBatchDeactivate,
    UserBatchRequest,
    UserCreate,
    UserResetPassword,
    UserUpdate,
)
from miles_portal.tenant.system.views import roles as role_views
from miles_portal.tenant.system.views import tenant_storage as storage_views
from miles_portal.tenant.system.views import tenants as tenant_views
from miles_portal.tenant.system.views import users as user_views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()
REQUEST = object()


def _page(items):
    return PageResult(items=items, total=len(items), page=2, size=5)


# ── roles ────────────────────────────────────────────────────


@pytest.fixture
def role_svc(monkeypatch):
    fake = SimpleNamespace(
        list_permissions=AsyncMock(return_value=["p"]),
        list_assignable_roles=AsyncMock(return_value=["r0"]),
        list_roles=AsyncMock(return_value=_page(["r"])),
        create_role=AsyncMock(return_value="created"),
        update_role=AsyncMock(return_value="updated"),
        delete_role=AsyncMock(),
    )
    monkeypatch.setattr(role_views, "_svc", lambda db, ctx: fake)
    return fake


def test_role_svc_factory_builds_service():
    from miles_portal.tenant.system.services.role import RoleService

    assert isinstance(role_views._svc(DB, CTX), RoleService)


@pytest.mark.asyncio
async def test_role_routes(role_svc):
    role_id = uuid4()

    assert (await role_views.list_permissions(ctx=CTX, db=DB)).data == ["p"]
    assert (await role_views.list_assignable_roles(ctx=CTX, db=DB)).data == ["r0"]

    resp = await role_views.list_roles(params=PAGE, ctx=CTX, db=DB)
    role_svc.list_roles.assert_awaited_once_with(PAGE)
    assert resp.data.items == ["r"] and resp.data.page == 2 and resp.data.size == 5

    create = RoleCreate(name="管理员", code="admin")
    assert (await role_views.create_role(create, ctx=CTX, db=DB)).data == "created"
    role_svc.create_role.assert_awaited_once_with(create)

    update = RoleUpdate(name="超级管理员")
    assert (await role_views.update_role(role_id, update, ctx=CTX, db=DB)).data == "updated"
    role_svc.update_role.assert_awaited_once_with(role_id, update)

    del_resp = await role_views.delete_role(role_id, ctx=CTX, db=DB)
    role_svc.delete_role.assert_awaited_once_with(role_id)
    assert del_resp.message == "已删除"


# ── tenant_storage ───────────────────────────────────────────


@pytest.fixture
def storage_cls(monkeypatch):
    created: list[SimpleNamespace] = []

    class _Fake:
        def __init__(self, db, ctx):
            self.get_config = AsyncMock(return_value="cfg")
            self.upsert_config = AsyncMock(return_value="upserted")
            self.test_connection = AsyncMock(return_value="tested")
            created.append(self)

    monkeypatch.setattr(storage_views, "TenantObjectStorageService", _Fake)
    return created


@pytest.mark.asyncio
async def test_tenant_storage_routes(storage_cls):
    body = TenantObjectStorageUpsert(is_enabled=True, endpoint="https://oss.example.com", bucket="b")

    assert (await storage_views.get_tenant_object_storage(ctx=CTX, db=DB)).data == "cfg"
    assert (await storage_views.upsert_tenant_object_storage(body, REQUEST, ctx=CTX, db=DB)).data == "upserted"
    storage_cls[-1].upsert_config.assert_awaited_once_with(body, request=REQUEST)

    assert (await storage_views.test_tenant_object_storage(body, ctx=CTX, db=DB)).data == "tested"
    storage_cls[-1].test_connection.assert_awaited_once_with(body)

    await storage_views.test_tenant_object_storage(None, ctx=CTX, db=DB)
    storage_cls[-1].test_connection.assert_awaited_once_with(None)


# ── tenants ──────────────────────────────────────────────────


@pytest.fixture
def tenant_cls(monkeypatch):
    created: list[SimpleNamespace] = []

    class _Fake:
        def __init__(self, db, ctx):
            self.list_tenants = AsyncMock(return_value=_page(["t"]))
            self.create_tenant = AsyncMock(return_value="created")
            self.get_tenant = AsyncMock(return_value="tenant")
            self.update_tenant = AsyncMock(return_value="updated")
            created.append(self)

    monkeypatch.setattr(tenant_views, "TenantService", _Fake)
    return created


@pytest.mark.asyncio
async def test_tenant_routes(tenant_cls):
    tenant_id = uuid4()

    resp = await tenant_views.list_tenants(params=PAGE, ctx=CTX, db=DB)
    assert resp.data.items == ["t"] and resp.data.page == 2 and resp.data.size == 5

    create = TenantCreate(name="租户A")
    assert (await tenant_views.create_tenant(create, ctx=CTX, db=DB)).data == "created"
    tenant_cls[-1].create_tenant.assert_awaited_once_with(create)

    assert (await tenant_views.get_tenant(tenant_id, ctx=CTX, db=DB)).data == "tenant"
    tenant_cls[-1].get_tenant.assert_awaited_once_with(tenant_id)

    update = TenantUpdate(name="租户B")
    assert (await tenant_views.update_tenant(tenant_id, update, ctx=CTX, db=DB)).data == "updated"
    tenant_cls[-1].update_tenant.assert_awaited_once_with(tenant_id, update)


# ── users ────────────────────────────────────────────────────


@pytest.fixture
def user_env(monkeypatch):
    users: list[SimpleNamespace] = []
    auths: list[SimpleNamespace] = []

    class _User:
        def __init__(self, db, ctx):
            self.list_users = AsyncMock(return_value=_page(["u"]))
            self.create_user = AsyncMock(return_value="created")
            self.batch_apply = AsyncMock(return_value={"affected": 2})
            self.batch_deactivate = AsyncMock(return_value={"deactivated": 2})
            self.update_user = AsyncMock(return_value="updated")
            self.reset_password = AsyncMock(return_value="reset")
            self.deactivate_user = AsyncMock(return_value="deactivated")
            self.get_user_or_raise = AsyncMock(return_value="user")
            users.append(self)

    class _Auth:
        def __init__(self, db, ctx):
            self.list_sessions = AsyncMock(return_value=["s1"])
            self.admin_revoke_user_sessions = AsyncMock(return_value=3)
            auths.append(self)

    monkeypatch.setattr(user_views, "UserService", _User)
    monkeypatch.setattr(user_views, "AuthService", _Auth)
    return SimpleNamespace(users=users, auths=auths)


@pytest.mark.asyncio
async def test_user_list_and_create(user_env):
    tenant_id = uuid4()

    resp = await user_views.list_users(params=PAGE, tenant_id=tenant_id, ctx=CTX, db=DB)
    user_env.users[-1].list_users.assert_awaited_once_with(PAGE, tenant_id=tenant_id)
    assert resp.data.items == ["u"] and resp.data.page == 2

    body = UserCreate(username="alice", email="alice@example.com", password="secret1")
    assert (await user_views.create_user(body, REQUEST, ctx=CTX, db=DB)).data == "created"
    user_env.users[-1].create_user.assert_awaited_once_with(body, request=REQUEST)


@pytest.mark.asyncio
async def test_user_batch_routes(user_env):
    uid = uuid4()
    batch = UserBatchRequest(user_ids=[uid], action="enable")

    assert (await user_views.batch_users(batch, REQUEST, ctx=CTX, db=DB)).data == {"affected": 2}
    user_env.users[-1].batch_apply.assert_awaited_once_with(batch, request=REQUEST)

    deactivate = UserBatchDeactivate(user_ids=[uid])
    assert (await user_views.batch_deactivate_users(deactivate, REQUEST, ctx=CTX, db=DB)).data == {"deactivated": 2}
    user_env.users[-1].batch_deactivate.assert_awaited_once_with([uid], request=REQUEST)


@pytest.mark.asyncio
async def test_user_update_password_deactivate(user_env):
    uid = uuid4()
    update = UserUpdate(is_active=False)

    assert (await user_views.update_user(uid, update, REQUEST, ctx=CTX, db=DB)).data == "updated"
    user_env.users[-1].update_user.assert_awaited_once_with(uid, update, request=REQUEST)

    reset = UserResetPassword(password="newpass1")
    assert (await user_views.reset_user_password(uid, reset, REQUEST, ctx=CTX, db=DB)).data == "reset"
    user_env.users[-1].reset_password.assert_awaited_once_with(uid, "newpass1", request=REQUEST)

    assert (await user_views.deactivate_user(uid, REQUEST, ctx=CTX, db=DB)).data == "deactivated"
    user_env.users[-1].deactivate_user.assert_awaited_once_with(uid, request=REQUEST)


@pytest.mark.asyncio
async def test_user_session_routes(user_env):
    uid = uuid4()

    assert (await user_views.list_user_sessions(uid, ctx=CTX, db=DB)).data == ["s1"]
    user_env.users[-1].get_user_or_raise.assert_awaited_once_with(uid)
    user_env.auths[-1].list_sessions.assert_awaited_once_with(uid)

    resp = await user_views.revoke_all_user_sessions(uid, ctx=CTX, db=DB)
    user_env.users[-1].get_user_or_raise.assert_awaited_with(uid)
    user_env.auths[-1].admin_revoke_user_sessions.assert_awaited_once_with(uid)
    assert resp.data == {"revoked": 3}
