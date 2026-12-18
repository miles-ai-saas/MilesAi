"""租户认证视图（``auth/views/auth.py``）路由分发与客户端元数据提取测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_portal.tenant.auth.schemas.auth import LoginRequest, RefreshRequest
from miles_portal.tenant.auth.views import auth as views


def _request(headers=None, client_host="9.9.9.9"):
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=client_host) if client_host else None,
    )


def _ctx():
    return SimpleNamespace(user_id=uuid4(), token_jti="jti-current")


def _svc():
    return SimpleNamespace(
        login=AsyncMock(return_value={"access_token": "a"}),
        logout=AsyncMock(),
        get_me=AsyncMock(return_value={"username": "u"}),
        refresh=AsyncMock(return_value={"access_token": "b"}),
        list_sessions=AsyncMock(return_value=[{"jti": "jti-current"}]),
        revoke_session=AsyncMock(),
        revoke_other_sessions=AsyncMock(return_value=3),
    )


def test_auth_svc_factory_builds_service():
    from miles_portal.tenant.auth.services.auth import AuthService

    assert isinstance(views._auth_svc(db=object()), AuthService)


@pytest.mark.asyncio
async def test_client_meta_extracts_forwarded_user_agent_and_ip():
    ua, ip = views._client_meta(_request(headers={"user-agent": "UA", "x-forwarded-for": " 1.2.3.4 , 5.6.7.8"}))

    assert ua == "UA" and ip == "1.2.3.4"


@pytest.mark.asyncio
async def test_client_meta_falls_back_to_client_host_and_none():
    assert views._client_meta(_request(client_host="8.8.8.8"))[1] == "8.8.8.8"
    assert views._client_meta(_request(client_host=None)) == (None, None)


@pytest.mark.asyncio
async def test_login_passes_client_meta_positionally():
    svc = _svc()
    request = _request(headers={"user-agent": "UA", "x-forwarded-for": "1.1.1.1"})
    body = LoginRequest(username="u", password="p")

    resp = await views.login(body, request, svc=svc)

    svc.login.assert_awaited_once_with(body, user_agent="UA", ip="1.1.1.1")
    assert resp.data == {"access_token": "a"}


@pytest.mark.asyncio
async def test_refresh_passes_client_meta():
    svc = _svc()
    request = _request(headers={"user-agent": "UA"}, client_host="2.2.2.2")
    body = RefreshRequest(refresh_token="r")

    resp = await views.refresh_token(body, request, svc=svc)

    svc.refresh.assert_awaited_once_with("r", user_agent="UA", ip="2.2.2.2")
    assert resp.data == {"access_token": "b"}


@pytest.mark.asyncio
async def test_logout_with_and_without_credentials():
    svc = _svc()
    ctx = _ctx()

    await views.logout(ctx=ctx, credentials=SimpleNamespace(credentials="tok"), svc=svc)
    svc.logout.assert_awaited_once_with(ctx.user_id, access_token="tok", current_jti=ctx.token_jti)

    svc.logout.reset_mock()
    await views.logout(ctx=ctx, credentials=None, svc=svc)
    svc.logout.assert_awaited_once_with(ctx.user_id, access_token=None, current_jti=ctx.token_jti)


@pytest.mark.asyncio
async def test_me_and_sessions():
    svc = _svc()
    ctx = _ctx()

    assert (await views.me(ctx=ctx, svc=svc)).data == {"username": "u"}
    svc.get_me.assert_awaited_once_with(ctx)

    assert (await views.list_my_sessions(ctx=ctx, svc=svc)).data == [{"jti": "jti-current"}]
    svc.list_sessions.assert_awaited_once_with(ctx.user_id, current_jti=ctx.token_jti)


@pytest.mark.asyncio
async def test_revoke_single_and_other_sessions():
    svc = _svc()
    ctx = _ctx()

    resp = await views.revoke_my_session("jti-x", ctx=ctx, svc=svc)
    svc.revoke_session.assert_awaited_once_with(ctx.user_id, "jti-x", current_jti=ctx.token_jti)
    assert "已强制下线" in resp.message

    resp2 = await views.revoke_other_sessions(ctx=ctx, svc=svc)
    svc.revoke_other_sessions.assert_awaited_once_with(ctx.user_id, keep_jti=ctx.token_jti)
    assert resp2.data == {"revoked": 3}
