"""运营后台登录接入防爆破守卫：与租户登录共用同一套「用户名 + IP」计数。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from miles_admin.app_sys.services import auth as auth_mod
from miles_common.exceptions import RateLimitError, UnauthorizedError


def _login_body(username: str = "admin", password: str = "wrong") -> SimpleNamespace:
    return SimpleNamespace(username=username, password=password)


def _admin(**overrides) -> SimpleNamespace:
    base = dict(
        id=MagicMock(),
        username="admin",
        is_active=True,
        hashed_password="h",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


async def test_admin_login_records_failure_on_bad_password(monkeypatch) -> None:
    svc = auth_mod.AdminAuthService(AsyncMock())
    svc.repo = AsyncMock()
    svc.repo.get_by_username = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(auth_mod.login_guard, "record_login_failure", record)

    with pytest.raises(UnauthorizedError):
        await svc.login(_login_body(), ip="1.1.1.1")

    record.assert_awaited_once_with("admin", "1.1.1.1")


async def test_admin_login_locked_before_querying(monkeypatch) -> None:
    svc = auth_mod.AdminAuthService(AsyncMock())
    svc.repo = AsyncMock()
    svc.repo.get_by_username = AsyncMock()
    monkeypatch.setattr(
        auth_mod.login_guard,
        "assert_login_allowed",
        AsyncMock(side_effect=RateLimitError("登录失败次数过多，请稍后再试", retry_after=900)),
    )

    with pytest.raises(RateLimitError):
        await svc.login(_login_body(), ip="1.1.1.1")

    svc.repo.get_by_username.assert_not_awaited()


async def test_admin_disabled_not_counted_as_password_failure(monkeypatch) -> None:
    svc = auth_mod.AdminAuthService(AsyncMock())
    svc.repo = AsyncMock()
    svc.repo.get_by_username = AsyncMock(return_value=_admin(is_active=False))
    monkeypatch.setattr(auth_mod, "verify_password", lambda *_: True)
    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(auth_mod.login_guard, "record_login_failure", record)

    with pytest.raises(UnauthorizedError):
        await svc.login(_login_body(password="right"), ip="1.1.1.1")

    record.assert_not_awaited()


async def test_admin_login_clears_failures_on_success(monkeypatch) -> None:
    svc = auth_mod.AdminAuthService(AsyncMock())
    svc.repo = AsyncMock()
    svc.repo.get_by_username = AsyncMock(return_value=_admin())
    monkeypatch.setattr(auth_mod, "verify_password", lambda *_: True)
    monkeypatch.setattr(auth_mod, "create_admin_access_token", lambda _admin: "token")
    monkeypatch.setattr(auth_mod.jose_jwt, "decode", lambda *a, **kw: {"jti": "jti-1"})
    redis = MagicMock()
    redis.setex = AsyncMock()
    monkeypatch.setattr(auth_mod, "get_redis", lambda: redis)
    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", AsyncMock())
    clear = AsyncMock()
    monkeypatch.setattr(auth_mod.login_guard, "clear_login_failures", clear)

    tokens = await svc.login(_login_body(password="right"), ip="1.1.1.1")

    assert tokens.access_token == "token"
    clear.assert_awaited_once_with("admin", "1.1.1.1")
    redis.setex.assert_awaited_once()
