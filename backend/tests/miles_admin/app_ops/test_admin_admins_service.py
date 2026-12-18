"""平台管理员治理服务（``AdminManagementService``）边界与覆盖测试。

加固点：
1. 创建管理员先清洗用户名再查重（原实现用未清洗名查重，存库却写清洗名，
   带空格的重复用户名可绕过查重直接撞唯一约束 500）；用户名长度 2..64。
2. 密码超过 bcrypt 72 字节上限会抛 ValueError 500，现前置映射为 400；
   email/display_name 按列宽校验。
3. 禁用当前账号（update/disable）403，禁用/改密后吊销会话。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.schemas.admin import (
    AdminResetPasswordRequest,
    PlatformAdminCreate,
    PlatformAdminUpdate,
)
from miles_admin.app_ops.services import admins as admins_mod
from miles_admin.app_ops.services.admins import AdminManagementService
from miles_common.exceptions import BadRequestError, ForbiddenError
from miles_common.schema import PageParams, PageResult


def _admin(**over):
    data = {
        "id": uuid4(),
        "username": "ops1",
        "email": None,
        "display_name": None,
        "role": "ops",
        "is_active": True,
        "hashed_password": "hashed",
    }
    data.update(over)
    return SimpleNamespace(**data)


def _service():
    db = AsyncMock()
    svc = AdminManagementService(db)
    svc.repo = AsyncMock()
    return svc, db


@pytest.fixture
def hash_mock(monkeypatch):
    mock = MagicMock(return_value="hashed-value")
    monkeypatch.setattr(admins_mod, "hash_password", mock)
    return mock


@pytest.fixture
def revoke_mock(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(admins_mod, "revoke_admin_session", mock)
    return mock


@pytest.mark.asyncio
async def test_list_admins_maps_page():
    svc, _ = _service()
    admin = _admin()
    svc.repo.list_page = AsyncMock(return_value=PageResult(items=[admin], total=1, page=1, size=10))

    out = await svc.list_admins(PageParams(page=1, size=10))

    assert out.total == 1 and out.items[0].username == "ops1"


@pytest.mark.asyncio
async def test_create_admin_normalizes_username_and_hashes_password(hash_mock):
    svc, db = _service()
    svc.repo.get_by_username = AsyncMock(return_value=None)
    admin = _admin(username="ops1")
    svc.repo.create = AsyncMock(return_value=admin)
    db.refresh = AsyncMock()

    out = await svc.create_admin(PlatformAdminCreate(username="  ops1  ", password="secret123", email="a@b.c", display_name="运维", role="ops"))

    svc.repo.get_by_username.assert_awaited_once_with("ops1")
    kwargs = svc.repo.create.await_args.kwargs
    assert kwargs["username"] == "ops1"
    assert kwargs["hashed_password"] == "hashed-value"
    hash_mock.assert_called_once_with("secret123")
    assert out.username == "ops1"
    db.refresh.assert_awaited_once_with(admin)


@pytest.mark.asyncio
async def test_create_admin_rejects_invalid_role():
    svc, _ = _service()
    svc.repo.get_by_username = AsyncMock()

    with pytest.raises(BadRequestError, match="无效角色"):
        await svc.create_admin(PlatformAdminCreate(username="ops1", password="secret123", role="root"))

    svc.repo.get_by_username.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "password", "email", "display_name", "match"),
    [
        (" a ", "secret123", None, None, "用户名至少"),
        ("x" * 65, "secret123", None, None, "用户名不能超过"),
        ("ops1", "密" * 25, None, None, "密码不能超过 72 字节"),
        ("ops1", "secret123", "e" * 256, None, "邮箱不能超过"),
        ("ops1", "secret123", None, "名" * 129, "显示名称不能超过"),
    ],
)
async def test_create_admin_rejects_invalid_fields(username, password, email, display_name, match):
    svc, _ = _service()
    svc.repo.get_by_username = AsyncMock()
    body = PlatformAdminCreate.model_construct(
        username=username,
        password=password,
        email=email,
        display_name=display_name,
        role="ops",
    )

    with pytest.raises(BadRequestError, match=match):
        await svc.create_admin(body)

    svc.repo.get_by_username.assert_not_awaited()


def test_validate_password_rejects_empty_or_non_string():
    with pytest.raises(BadRequestError, match="密码不能为空"):
        admins_mod._validate_password("")
    with pytest.raises(BadRequestError, match="密码不能为空"):
        admins_mod._validate_password(None)


@pytest.mark.asyncio
async def test_create_admin_duplicate_username_rejected(hash_mock):
    svc, _ = _service()
    svc.repo.get_by_username = AsyncMock(return_value=_admin())
    svc.repo.create = AsyncMock()

    with pytest.raises(BadRequestError, match="用户名已存在"):
        await svc.create_admin(PlatformAdminCreate(username=" ops1 ", password="secret123"))

    svc.repo.get_by_username.assert_awaited_once_with("ops1")
    svc.repo.create.assert_not_awaited()
    hash_mock.assert_not_called()


@pytest.mark.asyncio
async def test_update_admin_updates_fields_and_flushes(revoke_mock):
    svc, db = _service()
    admin = _admin()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)

    out = await svc.update_admin(
        admin.id,
        PlatformAdminUpdate(email="new@x.com", display_name="新名字", role="billing", is_active=True),
        actor_id=uuid4(),
    )

    assert admin.email == "new@x.com"
    assert admin.display_name == "新名字"
    assert admin.role == "billing"
    assert out.role == "billing"
    db.flush.assert_awaited_once()
    revoke_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_admin_rejects_self_disable():
    svc, _ = _service()
    admin = _admin()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)

    with pytest.raises(ForbiddenError, match="不能禁用当前登录账号"):
        await svc.update_admin(admin.id, PlatformAdminUpdate(is_active=False), actor_id=admin.id)

    assert admin.is_active is True


@pytest.mark.asyncio
async def test_update_admin_disable_other_revokes_session(revoke_mock):
    svc, db = _service()
    admin = _admin()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)

    out = await svc.update_admin(admin.id, PlatformAdminUpdate(is_active=False), actor_id=uuid4())

    assert admin.is_active is False and out.is_active is False
    revoke_mock.assert_awaited_once_with(admin.id)
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_admin_validates_role_and_profile_lengths():
    svc, _ = _service()
    admin = _admin()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)
    svc.repo.update_backend = None

    with pytest.raises(BadRequestError, match="无效角色"):
        await svc.update_admin(admin.id, PlatformAdminUpdate(role="root"), actor_id=uuid4())

    with pytest.raises(BadRequestError, match="邮箱不能超过"):
        await svc.update_admin(admin.id, PlatformAdminUpdate(email="e" * 256), actor_id=uuid4())

    with pytest.raises(BadRequestError, match="显示名称不能超过"):
        await svc.update_admin(admin.id, PlatformAdminUpdate(display_name="d" * 129), actor_id=uuid4())


@pytest.mark.asyncio
async def test_update_admin_missing_raises():
    svc, _ = _service()
    svc.repo.get_by_id_or_raise = AsyncMock(side_effect=BadRequestError("管理员不存在"))

    with pytest.raises(BadRequestError):
        await svc.update_admin(uuid4(), PlatformAdminUpdate(email="a@b.c"), actor_id=uuid4())


@pytest.mark.asyncio
async def test_disable_admin_rejects_self(revoke_mock):
    svc, _ = _service()
    actor_id = uuid4()

    with pytest.raises(ForbiddenError, match="不能禁用当前登录账号"):
        await svc.disable_admin(actor_id, actor_id=actor_id)

    revoke_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_disable_admin_revokes_and_flushes(revoke_mock):
    svc, db = _service()
    admin = _admin()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)

    await svc.disable_admin(admin.id, actor_id=uuid4())

    assert admin.is_active is False
    revoke_mock.assert_awaited_once_with(admin.id)
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_reset_password_hashes_and_revokes(hash_mock, revoke_mock):
    svc, db = _service()
    admin = _admin(hashed_password="old")
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)

    await svc.reset_password(admin.id, AdminResetPasswordRequest(new_password="new-secret"))

    hash_mock.assert_called_once_with("new-secret")
    assert admin.hashed_password == "hashed-value"
    revoke_mock.assert_awaited_once_with(admin.id)
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_reset_password_rejects_overlong_password(hash_mock):
    svc, _ = _service()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=_admin())
    body = AdminResetPasswordRequest.model_construct(new_password="密" * 25)

    with pytest.raises(BadRequestError, match="密码不能超过 72 字节"):
        await svc.reset_password(uuid4(), body)

    hash_mock.assert_not_called()


@pytest.mark.asyncio
async def test_reset_password_missing_raises():
    svc, _ = _service()
    svc.repo.get_by_id_or_raise = AsyncMock(side_effect=BadRequestError("管理员不存在"))

    with pytest.raises(BadRequestError):
        await svc.reset_password(uuid4(), AdminResetPasswordRequest(new_password="secret123"))
