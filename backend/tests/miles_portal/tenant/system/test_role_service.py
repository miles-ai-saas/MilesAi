"""角色管理：权限分组、系统角色保护、非空列与软删语义。

关键回归：
1. ``update_role`` 把 ``{"name": null}`` 直接 setattr，``sys_roles.name`` 是 NOT NULL，
   要到 flush 才炸成 500；空白名同样会落库。
2. ``create_role`` 只 ``strip`` 不校验，``"   "`` 的 name/code 会存成空串
   （``code`` 是权限判定的锚点，空编码角色毫无意义）。
3. 软删角色的权限必须立刻失效 —— 否则「删除角色」等于没删（聚合逻辑见
   ``miles_core.tenant.collect_permission_codes``）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.platform.role import Permission, Role
from miles_core.tenant import TenantContext, collect_permission_codes
from miles_portal.tenant.system.schemas.role import RoleCreate, RoleUpdate
from miles_portal.tenant.system.services.role import RoleService

TENANT = uuid4()


def make_ctx(*, tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def make_role(**over) -> Role:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "运营",
        "code": "ops",
        "description": None,
        "is_system": False,
        "created_at": now,
        "updated_at": now,
    }
    data.update(over)
    role = Role(**data)
    role.permissions = over.get("permissions", [])
    return role


def make_perm(code: str, module: str = "flow") -> Permission:
    """真实 Permission ORM 实例：``role.permissions`` 是关系属性，替身对象会触发
    SQLAlchemy 的 backref 事件而报缺少 ``_sa_instance_state``。"""
    now = datetime(2026, 12, 9, tzinfo=UTC)
    return Permission(
        id=uuid4(),
        code=code,
        name=code,
        module=module,
        description=None,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def env():
    return SimpleNamespace(db=AsyncMock(), ctx=make_ctx(), added=[])


def service(env) -> RoleService:
    svc = RoleService(env.db, env.ctx)
    env.db.get = AsyncMock(return_value=None)
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    env.db.refresh = AsyncMock()
    env.db.add = MagicMock(side_effect=lambda row: env.added.append(row))

    async def _flush() -> None:
        # 主键/时间戳默认值由 flush 填充；mock 掉 flush 后手工补齐，否则出参校验失败。
        now = datetime(2026, 12, 9, tzinfo=UTC)
        for row in env.added:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            for attr in ("created_at", "updated_at"):
                if getattr(row, attr, None) is None:
                    setattr(row, attr, now)

    env.db.flush = AsyncMock(side_effect=_flush)
    svc.repo.get_with_permissions = AsyncMock(return_value=None)
    svc.repo.load_permissions = AsyncMock(return_value=[])
    return svc


# ── 权限目录 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_permissions_groups_by_module(env) -> None:
    rows = [make_perm("flow:read", "flow"), make_perm("flow:write", "flow"), make_perm("kb:read", "kb")]
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows)))

    out = await svc.list_permissions()

    assert [g.module for g in out] == ["flow", "kb"]
    assert len(out[0].permissions) == 2


@pytest.mark.asyncio
async def test_list_permissions_empty(env) -> None:
    assert await service(env).list_permissions() == []


# ── 列表 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_roles(env) -> None:
    role = make_role(permissions=[make_perm("flow:read")])
    svc = service(env)
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [role])))

    out = await svc.list_roles(PageParams(page=1, size=20))

    assert out.total == 1
    assert out.items[0].permission_codes == ["flow:read"]


@pytest.mark.asyncio
async def test_list_roles_total_none_is_zero(env) -> None:
    assert (await service(env).list_roles(PageParams(page=1, size=20))).total == 0


@pytest.mark.asyncio
async def test_list_assignable_roles_includes_global(env) -> None:
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [make_role(tenant_id=None, code="admin")])))

    out = await svc.list_assignable_roles()

    assert out[0].code == "admin"


# ── 加载校验 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_role_missing(env) -> None:
    with pytest.raises(NotFoundError, match="角色不存在"):
        await service(env)._get_role_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_role_deleted(env) -> None:
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=make_role())

    with (
        patch("miles_portal.tenant.system.services.role.is_marked_deleted", return_value=True),
        pytest.raises(NotFoundError),
    ):
        await svc._get_role_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_role_other_tenant(env) -> None:
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=make_role(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await svc._get_role_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_role_allows_global(env) -> None:
    role = make_role(tenant_id=None)
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    # 平台级角色对谁都可读，写操作另有拦截
    assert await svc._get_role_or_raise(role.id) is role


# ── 创建 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_rejects_blank_code(env) -> None:
    with pytest.raises(BadRequestError, match="编码不能为空"):
        await service(env).create_role(RoleCreate(name="运营", code="   "))


@pytest.mark.asyncio
async def test_create_rejects_blank_name(env) -> None:
    with pytest.raises(BadRequestError, match="名称不能为空"):
        await service(env).create_role(RoleCreate(name="   ", code="ops"))


@pytest.mark.asyncio
async def test_create_rejects_duplicate_code(env) -> None:
    svc = service(env)
    env.db.scalar = AsyncMock(return_value=make_role())

    with pytest.raises(BadRequestError, match="角色编码已存在"):
        await svc.create_role(RoleCreate(name="运营", code="ops"))


@pytest.mark.asyncio
async def test_create_strips_and_attaches_permissions(env) -> None:
    perm_id = uuid4()
    perm = make_perm("flow:read")
    svc = service(env)
    svc.repo.load_permissions = AsyncMock(return_value=[perm])

    out = await svc.create_role(RoleCreate(name="  运营  ", code="  ops  ", permission_ids=[perm_id]))

    role = env.added[0]
    assert role.name == "运营"
    assert role.code == "ops"
    assert role.tenant_id == TENANT
    assert role.permissions == [perm]
    assert out.permission_codes == ["flow:read"]
    svc.repo.load_permissions.assert_awaited_once_with([perm_id])


@pytest.mark.asyncio
async def test_create_without_permissions(env) -> None:
    svc = service(env)

    await svc.create_role(RoleCreate(name="运营", code="ops"))

    # 没有权限列表时不该白跑一次权限加载
    svc.repo.load_permissions.assert_not_awaited()


# ── 更新 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_rejects_system_role(env) -> None:
    role = make_role(is_system=True)
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    with pytest.raises(BadRequestError, match="系统内置角色不可修改"):
        await svc.update_role(role.id, RoleUpdate(name="新名"))


@pytest.mark.asyncio
async def test_update_rejects_global_role(env) -> None:
    role = make_role(tenant_id=None)
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    with pytest.raises(BadRequestError, match="系统内置角色不可修改"):
        await svc.update_role(role.id, RoleUpdate(name="新名"))


@pytest.mark.asyncio
async def test_update_rejects_other_tenant_when_readable(env) -> None:
    role = make_role(tenant_id=uuid4())
    svc = service(env)
    # 绕过读取时的租户校验，直击 update 自身的归属判断
    svc._get_role_or_raise = AsyncMock(return_value=role)

    with pytest.raises(BadRequestError, match="无权修改该角色"):
        await svc.update_role(role.id, RoleUpdate(name="新名"))


@pytest.mark.asyncio
async def test_update_rejects_null_name(env) -> None:
    # 关键回归：name 是 NOT NULL，透传 null 会到 flush 才 500
    role = make_role()
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    with pytest.raises(BadRequestError, match="名称不能为空"):
        await svc.update_role(role.id, RoleUpdate(name=None))

    env.db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_rejects_blank_name(env) -> None:
    role = make_role()
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    with pytest.raises(BadRequestError, match="名称不能为空"):
        await svc.update_role(role.id, RoleUpdate(name="  "))


@pytest.mark.asyncio
async def test_update_strips_name(env) -> None:
    role = make_role()
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    out = await svc.update_role(role.id, RoleUpdate(name="  新运营  "))

    assert role.name == "新运营"
    assert out.name == "新运营"


@pytest.mark.asyncio
async def test_update_replaces_permissions(env) -> None:
    role = make_role()
    perm = make_perm("kb:read")
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)
    svc.repo.load_permissions = AsyncMock(return_value=[perm])

    out = await svc.update_role(role.id, RoleUpdate(permission_ids=[perm.id]))

    assert role.permissions == [perm]
    assert out.permission_codes == ["kb:read"]


@pytest.mark.asyncio
async def test_update_keeps_permissions_when_omitted(env) -> None:
    role = make_role(permissions=[make_perm("flow:read")])
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    await svc.update_role(role.id, RoleUpdate(description="说明"))

    # 不传 permission_ids 表示不动权限，不能被当成「清空」
    svc.repo.load_permissions.assert_not_awaited()
    assert role.description == "说明"


@pytest.mark.asyncio
async def test_update_can_clear_permissions(env) -> None:
    role = make_role(permissions=[make_perm("flow:read")])
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)
    svc.repo.load_permissions = AsyncMock(return_value=[])

    await svc.update_role(role.id, RoleUpdate(permission_ids=[]))

    svc.repo.load_permissions.assert_awaited_once_with([])


# ── 删除 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_rejects_system_role(env) -> None:
    role = make_role(is_system=True)
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    with (
        patch("miles_portal.tenant.system.services.role.mark_deleted", AsyncMock()) as mock_mark,
        pytest.raises(BadRequestError, match="系统内置角色不可删除"),
    ):
        await svc.delete_role(role.id)

    mock_mark.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_rejects_other_tenant(env) -> None:
    role = make_role(tenant_id=uuid4())
    svc = service(env)
    svc._get_role_or_raise = AsyncMock(return_value=role)

    with pytest.raises(BadRequestError, match="无权删除该角色"):
        await svc.delete_role(role.id)


@pytest.mark.asyncio
async def test_delete_soft_deletes_tenant_role(env) -> None:
    role = make_role()
    svc = service(env)
    svc.repo.get_with_permissions = AsyncMock(return_value=role)

    with patch("miles_portal.tenant.system.services.role.mark_deleted", AsyncMock()) as mock_mark:
        await svc.delete_role(role.id)

    mock_mark.assert_awaited_once_with(env.db, role)


# ── 权限聚合（软删角色必须失效） ────────────────────────────


def test_collect_permission_codes_skips_deleted_role() -> None:
    live = SimpleNamespace(deleted_at=None, permissions=[make_perm("flow:read")])
    gone = SimpleNamespace(deleted_at=datetime(2026, 12, 9, tzinfo=UTC), permissions=[make_perm("kb:write")])
    user = SimpleNamespace(roles=[live, gone])

    # 关键回归：不过滤软删角色 = 「删了角色但权限还在」
    assert collect_permission_codes(user) == frozenset({"flow:read"})


def test_collect_permission_codes_dedupes_across_roles() -> None:
    user = SimpleNamespace(
        roles=[
            SimpleNamespace(deleted_at=None, permissions=[make_perm("flow:read")]),
            SimpleNamespace(deleted_at=None, permissions=[make_perm("flow:read"), make_perm("kb:read")]),
        ]
    )

    assert collect_permission_codes(user) == frozenset({"flow:read", "kb:read"})


@pytest.mark.parametrize("user", [SimpleNamespace(roles=None), SimpleNamespace(), SimpleNamespace(roles=[])])
def test_collect_permission_codes_tolerates_missing_roles(user) -> None:
    assert collect_permission_codes(user) == frozenset()


def test_collect_permission_codes_skips_blank_code() -> None:
    perm = SimpleNamespace(code="", name="空", module="x", id=uuid4())
    user = SimpleNamespace(roles=[SimpleNamespace(deleted_at=None, permissions=[perm])])

    assert collect_permission_codes(user) == frozenset()
