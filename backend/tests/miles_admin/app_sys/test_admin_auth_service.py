"""运营认证服务、会话校验、JWT 签发与注册测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from jose import jwt as jose_jwt

from miles_admin.app_sys import security as security_mod
from miles_admin.app_sys import session_store
from miles_admin.app_sys.schemas.auth import AdminLoginRequest, PasswordChangeRequest
from miles_admin.app_sys.services import auth as auth_mod
from miles_admin.app_sys.services.auth import AdminAuthService
from miles_admin.registration import register_admin
from miles_common.exceptions import BadRequestError, NotFoundError, UnauthorizedError
from miles_core.config import get_settings


def _admin(**over):
    base = dict(
        id=uuid4(),
        username="ops1",
        email="ops@example.com",
        display_name="Ops",
        role="ops",
        is_active=True,
        hashed_password="hashed",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _fake_redis():
    redis = MagicMock()
    redis.setex = AsyncMock()
    redis.delete = AsyncMock()
    return redis


# ── login ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_login_success_sets_session(monkeypatch):
    admin = _admin()
    db = AsyncMock()
    svc = AdminAuthService(db)
    svc.repo = MagicMock()
    svc.repo.get_by_username = AsyncMock(return_value=admin)
    redis = _fake_redis()
    guard = SimpleNamespace(
        assert_login_allowed=AsyncMock(),
        record_login_failure=AsyncMock(),
        clear_login_failures=AsyncMock(),
    )
    monkeypatch.setattr(auth_mod, "login_guard", guard)
    monkeypatch.setattr(auth_mod, "verify_password", lambda pw, hashed: pw == "secret")
    monkeypatch.setattr(auth_mod, "get_redis", lambda: redis)

    resp = await svc.login(AdminLoginRequest(username="ops1", password="secret"), ip="1.1.1.1")

    assert resp.access_token
    payload = jose_jwt.decode(
        resp.access_token,
        get_settings().secret_key,
        algorithms=[get_settings().jwt_algorithm],
    )
    assert payload["type"] == "admin_access"
    assert payload["sub"] == str(admin.id)
    assert payload["username"] == "ops1"
    assert payload["role"] == "ops"
    guard.clear_login_failures.assert_awaited_once_with("ops1", "1.1.1.1")
    redis.setex.assert_awaited_once()
    key, ttl, stored = redis.setex.await_args.args
    assert key.endswith(str(admin.id))
    assert ttl == 60 * 60 * 24 * 7
    assert stored == payload["jti"]


@pytest.mark.asyncio
async def test_login_wrong_password_and_unknown_user_record_failure(monkeypatch):
    db = AsyncMock()
    svc = AdminAuthService(db)
    svc.repo = MagicMock()
    guard = SimpleNamespace(
        assert_login_allowed=AsyncMock(),
        record_login_failure=AsyncMock(),
        clear_login_failures=AsyncMock(),
    )
    monkeypatch.setattr(auth_mod, "login_guard", guard)
    monkeypatch.setattr(auth_mod, "verify_password", lambda pw, hashed: False)

    svc.repo.get_by_username = AsyncMock(return_value=_admin())
    with pytest.raises(UnauthorizedError, match="用户名或密码错误"):
        await svc.login(AdminLoginRequest(username="ops1", password="bad"), ip="2.2.2.2")
    guard.record_login_failure.assert_awaited_once_with("ops1", "2.2.2.2")

    guard.record_login_failure.reset_mock()
    svc.repo.get_by_username = AsyncMock(return_value=None)
    with pytest.raises(UnauthorizedError, match="用户名或密码错误"):
        await svc.login(AdminLoginRequest(username="ghost", password="x"))
    guard.record_login_failure.assert_awaited_once_with("ghost", None)
    guard.clear_login_failures.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_disabled_admin_does_not_record_failure(monkeypatch):
    admin = _admin(is_active=False)
    svc = AdminAuthService(AsyncMock())
    svc.repo = MagicMock()
    svc.repo.get_by_username = AsyncMock(return_value=admin)
    guard = SimpleNamespace(
        assert_login_allowed=AsyncMock(),
        record_login_failure=AsyncMock(),
        clear_login_failures=AsyncMock(),
    )
    monkeypatch.setattr(auth_mod, "login_guard", guard)
    monkeypatch.setattr(auth_mod, "verify_password", lambda pw, hashed: True)

    with pytest.raises(UnauthorizedError, match="管理员已禁用"):
        await svc.login(AdminLoginRequest(username="ops1", password="secret"))

    guard.record_login_failure.assert_not_awaited()
    guard.clear_login_failures.assert_not_awaited()


# ── logout / get_me / change_password / revoke_session ───────


@pytest.mark.asyncio
async def test_logout_revokes_session(monkeypatch):
    revoke = AsyncMock()
    monkeypatch.setattr(auth_mod, "revoke_admin_session", revoke)
    admin_id = uuid4()

    await AdminAuthService(AsyncMock()).logout(admin_id)

    revoke.assert_awaited_once_with(admin_id)


@pytest.mark.asyncio
async def test_get_me_returns_info_and_raises_when_missing():
    admin = _admin()
    svc = AdminAuthService(AsyncMock())
    svc.repo = MagicMock()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)

    info = await svc.get_me(admin.id)
    assert info.username == "ops1"
    assert info.role == "ops"

    svc.repo.get_by_id_or_raise = AsyncMock(side_effect=NotFoundError("管理员不存在"))
    with pytest.raises(NotFoundError):
        await svc.get_me(uuid4())


@pytest.mark.asyncio
async def test_change_password_rejects_wrong_old_password(monkeypatch):
    admin = _admin()
    db = AsyncMock()
    svc = AdminAuthService(db)
    svc.repo = MagicMock()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=admin)
    monkeypatch.setattr(auth_mod, "verify_password", lambda pw, hashed: False)

    with pytest.raises(BadRequestError, match="原密码错误"):
        await svc.change_password(admin.id, PasswordChangeRequest(old_password="wrong", new_password="new123"))
    db.flush.assert_not_awaited()


# ── list_sessions / revoke_session ───────────────────────────


@pytest.mark.asyncio
async def test_list_sessions_scans_bytes_and_str_keys(monkeypatch):
    a1, a2 = _admin(username="u1"), _admin(username="u2")
    invalid_key = "admin:session:not-a-uuid"

    async def scan_iter(match):  # noqa: ANN001
        for key in (
            f"admin:session:{a1.id}".encode(),
            f"admin:session:{a2.id}",
            invalid_key.encode(),
            f"admin:session:{uuid4()}",  # 查不到管理员
        ):
            yield key

    redis = MagicMock()
    redis.scan_iter = MagicMock(side_effect=lambda match: scan_iter(match))
    svc = AdminAuthService(AsyncMock())
    svc.repo = MagicMock()

    async def get_by_id(uid):  # noqa: ANN001
        if uid == a1.id:
            return a1
        if uid == a2.id:
            return a2
        return None

    svc.repo.get_by_id = get_by_id
    monkeypatch.setattr(auth_mod, "get_redis", lambda: redis)

    sessions = await svc.list_sessions(current_admin_id=a1.id)

    assert [(s.username, s.is_current) for s in sessions] == [("u1", True), ("u2", False)]

    sessions_no_current = await svc.list_sessions()
    assert all(s.is_current is False for s in sessions_no_current)


@pytest.mark.asyncio
async def test_revoke_session_delegates(monkeypatch):
    revoke = AsyncMock()
    monkeypatch.setattr(auth_mod, "revoke_admin_session", revoke)
    admin_id = uuid4()

    await AdminAuthService(AsyncMock()).revoke_session(admin_id)

    revoke.assert_awaited_once_with(admin_id)


# ── security / session_store ─────────────────────────────────


def test_create_admin_access_token_claims():
    admin = _admin()

    token = security_mod.create_admin_access_token(admin)

    payload = jose_jwt.decode(
        token,
        get_settings().secret_key,
        algorithms=[get_settings().jwt_algorithm],
    )
    assert payload["sub"] == str(admin.id)
    assert payload["type"] == "admin_access"
    assert payload["username"] == admin.username
    assert payload["role"] == admin.role
    assert payload["jti"]


@pytest.mark.asyncio
async def test_validate_admin_session_edge_cases(monkeypatch):
    redis = MagicMock()
    monkeypatch.setattr(session_store, "get_redis", lambda: redis)

    assert await session_store.validate_admin_session(uuid4(), None) is False
    assert await session_store.validate_admin_session(uuid4(), "") is False
    redis.get.assert_not_called()

    redis.get = AsyncMock(return_value=None)
    assert await session_store.validate_admin_session(uuid4(), "jti") is False

    redis.get = AsyncMock(return_value=b"jti-bytes")
    assert await session_store.validate_admin_session(uuid4(), "jti-bytes") is True

    redis.get = AsyncMock(return_value=12345)
    assert await session_store.validate_admin_session(uuid4(), "12345") is True


@pytest.mark.asyncio
async def test_revoke_admin_session_deletes_key(monkeypatch):
    redis = MagicMock()
    redis.delete = AsyncMock()
    monkeypatch.setattr(session_store, "get_redis", lambda: redis)
    admin_id = uuid4()

    await session_store.revoke_admin_session(admin_id)

    redis.delete.assert_awaited_once()
    assert str(admin_id) in redis.delete.await_args.args[0]


# ── registration ─────────────────────────────────────────────


def test_register_admin_includes_router():
    app = MagicMock()

    register_admin(app)

    app.include_router.assert_called_once()
