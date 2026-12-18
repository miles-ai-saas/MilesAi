"""平台管理员认证视图（``app_sys/views/auth.py``）路由分发与覆盖测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_admin.app_sys.deps import AdminContext
from miles_admin.app_sys.schemas.auth import AdminLoginRequest, PasswordChangeRequest
from miles_admin.app_sys.views import auth as views
from miles_common.exceptions import ForbiddenError


@pytest.fixture
def auth_service(monkeypatch):
    svc = AsyncMock()
    monkeypatch.setattr(views, "AdminAuthService", lambda db: svc)
    monkeypatch.setattr(views, "write_audit_log", AsyncMock())
    return svc


def _request(headers=None, client_host="9.9.9.9"):
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=client_host) if client_host else None,
    )


def _ctx(role="ops", admin_id=None):
    return AdminContext(admin_id=admin_id or uuid4(), username="ops1", role=role)


@pytest.mark.asyncio
async def test_admin_login_uses_forwarded_ip(auth_service):
    auth_service.login = AsyncMock(return_value={"access_token": "t"})
    request = _request(headers={"x-forwarded-for": " 1.2.3.4 , 5.6.7.8"})

    resp = await views.admin_login(AdminLoginRequest(username="ops1", password="secret"), request, db=AsyncMock())

    assert resp.data == {"access_token": "t"}
    assert auth_service.login.await_args.kwargs["ip"] == "1.2.3.4"


@pytest.mark.asyncio
async def test_admin_login_falls_back_to_client_host(auth_service):
    auth_service.login = AsyncMock(return_value={"access_token": "t"})

    await views.admin_login(AdminLoginRequest(username="ops1", password="secret"), _request(client_host="8.8.8.8"), db=AsyncMock())

    assert auth_service.login.await_args.kwargs["ip"] == "8.8.8.8"


@pytest.mark.asyncio
async def test_admin_login_without_client_ip(auth_service):
    auth_service.login = AsyncMock(return_value={"access_token": "t"})

    await views.admin_login(AdminLoginRequest(username="ops1", password="secret"), _request(client_host=None), db=AsyncMock())

    assert auth_service.login.await_args.kwargs["ip"] is None


@pytest.mark.asyncio
async def test_admin_logout_revokes_and_audits(auth_service):
    auth_service.logout = AsyncMock()
    ctx = _ctx()

    resp = await views.admin_logout(request=_request(), ctx=ctx, db=AsyncMock())

    auth_service.logout.assert_awaited_once_with(ctx.admin_id)
    views.write_audit_log.assert_awaited_once()
    assert resp.message == "已登出"


@pytest.mark.asyncio
async def test_admin_me_returns_info(auth_service):
    auth_service.get_me = AsyncMock(return_value={"username": "ops1"})

    resp = await views.admin_me(ctx=_ctx(), db=AsyncMock())

    assert resp.data == {"username": "ops1"}


@pytest.mark.asyncio
async def test_change_password_audits(auth_service):
    auth_service.change_password = AsyncMock()
    ctx = _ctx()

    resp = await views.change_password(PasswordChangeRequest(old_password="old", new_password="new123"), _request(), ctx=ctx, db=AsyncMock())

    auth_service.change_password.assert_awaited_once()
    views.write_audit_log.assert_awaited_once()
    assert "密码已更新" in resp.message


@pytest.mark.asyncio
async def test_list_sessions_marks_current(auth_service):
    ctx = _ctx()
    auth_service.list_sessions = AsyncMock(return_value=[{"admin_id": str(ctx.admin_id)}])

    resp = await views.list_sessions(ctx=ctx, db=AsyncMock())

    auth_service.list_sessions.assert_awaited_once_with(current_admin_id=ctx.admin_id)
    assert len(resp.data) == 1


@pytest.mark.asyncio
async def test_revoke_own_session_allowed(auth_service):
    auth_service.revoke_session = AsyncMock()
    ctx = _ctx()

    await views.revoke_session(ctx.admin_id, request=_request(), ctx=ctx, db=AsyncMock())

    auth_service.revoke_session.assert_awaited_once_with(ctx.admin_id)
    views.write_audit_log.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoke_other_requires_super_admin(auth_service):
    ctx = _ctx(role="ops")

    with pytest.raises(ForbiddenError, match="仅超级管理员"):
        await views.revoke_session(uuid4(), request=_request(), ctx=ctx, db=AsyncMock())

    auth_service.revoke_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_super_admin_can_revoke_other_session(auth_service):
    target = uuid4()
    ctx = _ctx(role="super_admin")

    await views.revoke_session(target, request=_request(), ctx=ctx, db=AsyncMock())

    auth_service.revoke_session.assert_awaited_once_with(target)
    audit_kwargs = views.write_audit_log.await_args.kwargs
    assert audit_kwargs["detail"] == {"target_admin_id": str(target)}
    assert audit_kwargs["action"] == "admin.revoke_session"
