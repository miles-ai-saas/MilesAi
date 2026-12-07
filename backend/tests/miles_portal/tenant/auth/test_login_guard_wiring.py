"""登录服务接入防爆破守卫：失败记录、成功清除与阈值前置拒绝。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import RateLimitError, UnauthorizedError
from miles_portal.tenant.auth.services import auth as auth_mod


def _login_body(username: str = "bob", password: str = "wrong") -> SimpleNamespace:
    return SimpleNamespace(username=username, password=password)


async def test_login_records_failure_on_bad_password(monkeypatch) -> None:
    svc = auth_mod.AuthService(AsyncMock())
    svc.users = AsyncMock()
    svc.users.get_by_username = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(auth_mod.login_guard, "record_login_failure", record)

    with pytest.raises(UnauthorizedError):
        await svc.login(_login_body(), ip="1.1.1.1")

    record.assert_awaited_once_with("bob", "1.1.1.1")


async def test_login_clears_failures_on_success(monkeypatch) -> None:
    svc = auth_mod.AuthService(AsyncMock())
    user = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        username="bob",
        is_active=True,
        deleted_at=None,
        hashed_password="h",
    )
    svc.users = AsyncMock()
    svc.users.get_by_username = AsyncMock(return_value=user)
    monkeypatch.setattr(auth_mod, "verify_password", lambda *_: True)
    monkeypatch.setattr(auth_mod, "issue_tokens_for_user", lambda _user: ("access", "refresh"))
    monkeypatch.setattr(auth_mod.session_store, "register_session", AsyncMock())
    monkeypatch.setattr(auth_mod, "write_auth_login_audit", AsyncMock())
    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", AsyncMock())
    clear = AsyncMock()
    monkeypatch.setattr(auth_mod.login_guard, "clear_login_failures", clear)

    tokens = await svc.login(_login_body(password="right"), ip="1.1.1.1")

    assert tokens.access_token == "access"
    clear.assert_awaited_once_with("bob", "1.1.1.1")


async def test_login_rejects_before_querying_when_locked(monkeypatch) -> None:
    """达到阈值应在查库前拒绝，避免撞库把无效尝试放大成数据库压力。"""
    svc = auth_mod.AuthService(AsyncMock())
    svc.users = AsyncMock()
    svc.users.get_by_username = AsyncMock()
    monkeypatch.setattr(
        auth_mod.login_guard,
        "assert_login_allowed",
        AsyncMock(side_effect=RateLimitError("登录失败次数过多，请稍后再试", retry_after=900)),
    )

    with pytest.raises(RateLimitError):
        await svc.login(_login_body(), ip="1.1.1.1")

    svc.users.get_by_username.assert_not_awaited()


async def test_disabled_user_not_counted_as_password_failure(monkeypatch) -> None:
    svc = auth_mod.AuthService(AsyncMock())
    user = SimpleNamespace(id=uuid4(), is_active=False, deleted_at=None, hashed_password="h")
    svc.users = AsyncMock()
    svc.users.get_by_username = AsyncMock(return_value=user)
    monkeypatch.setattr(auth_mod, "verify_password", lambda *_: True)
    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(auth_mod.login_guard, "record_login_failure", record)

    with pytest.raises(UnauthorizedError):
        await svc.login(_login_body(password="right"), ip="1.1.1.1")

    record.assert_not_awaited()
