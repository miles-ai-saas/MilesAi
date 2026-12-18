"""平台管理员认证依赖（``app_sys/deps.py``）边界与覆盖测试。

加固点：令牌载荷 ``sub`` 缺失或非 UUID 时应 401，而不是 ``UUID()`` 抛
``ValueError`` 变成 500。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_admin.app_sys import deps as deps_mod
from miles_admin.app_sys.deps import AdminContext, get_platform_admin, require_admin_role
from miles_common.exceptions import ForbiddenError, UnauthorizedError


def _request():
    state = SimpleNamespace()
    return SimpleNamespace(state=state)


def _credentials(token="tok"):
    return SimpleNamespace(credentials=token)


def _admin(**over):
    data = {
        "id": uuid4(),
        "username": "ops1",
        "role": "ops",
        "is_active": True,
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.mark.asyncio
async def test_missing_credentials_unauthorized():
    with pytest.raises(UnauthorizedError, match="未提供管理员令牌"):
        await get_platform_admin(_request(), credentials=None, db=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, {}, {"type": "access"}, {"type": "admin_access"}])
async def test_invalid_token_or_payload_unauthorized(monkeypatch, payload):
    monkeypatch.setattr(deps_mod, "safe_decode_token", lambda token: payload)

    with pytest.raises(UnauthorizedError, match="无效"):
        await get_platform_admin(_request(), credentials=_credentials(), db=AsyncMock())


@pytest.mark.asyncio
async def test_non_uuid_sub_returns_unauthorized_instead_of_500(monkeypatch):
    """回归：sub 非 UUID 此前触发 ValueError → 500。"""
    monkeypatch.setattr(deps_mod, "safe_decode_token", lambda token: {"type": "admin_access", "sub": "not-a-uuid"})

    with pytest.raises(UnauthorizedError, match="无效令牌载荷"):
        await get_platform_admin(_request(), credentials=_credentials(), db=AsyncMock())


@pytest.mark.asyncio
async def test_session_revoked_unauthorized(monkeypatch):
    admin_id = uuid4()
    monkeypatch.setattr(deps_mod, "safe_decode_token", lambda token: {"type": "admin_access", "sub": str(admin_id), "jti": "j1"})
    validate = AsyncMock(return_value=False)
    monkeypatch.setattr(deps_mod, "validate_admin_session", validate)

    with pytest.raises(UnauthorizedError, match="会话已失效"):
        await get_platform_admin(_request(), credentials=_credentials(), db=AsyncMock())

    validate.assert_awaited_once_with(admin_id, "j1")


@pytest.mark.asyncio
async def test_session_without_jti_uses_none(monkeypatch):
    admin_id = uuid4()
    monkeypatch.setattr(deps_mod, "safe_decode_token", lambda token: {"type": "admin_access", "sub": str(admin_id)})
    validate = AsyncMock(return_value=True)
    monkeypatch.setattr(deps_mod, "validate_admin_session", validate)
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=_admin(id=admin_id))

    ctx = await get_platform_admin(_request(), credentials=_credentials(), db=db)

    validate.assert_awaited_once_with(admin_id, None)
    assert isinstance(ctx, AdminContext) and ctx.admin_id == admin_id


@pytest.mark.asyncio
async def test_missing_or_disabled_admin_unauthorized(monkeypatch):
    admin_id = uuid4()
    monkeypatch.setattr(deps_mod, "safe_decode_token", lambda token: {"type": "admin_access", "sub": str(admin_id), "jti": "j1"})
    monkeypatch.setattr(deps_mod, "validate_admin_session", AsyncMock(return_value=True))
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)

    with pytest.raises(UnauthorizedError, match="管理员不存在或已禁用"):
        await get_platform_admin(_request(), credentials=_credentials(), db=db)


@pytest.mark.asyncio
async def test_valid_admin_sets_request_state(monkeypatch):
    admin = _admin(username="ops1", role="ops")
    monkeypatch.setattr(deps_mod, "safe_decode_token", lambda token: {"type": "admin_access", "sub": str(admin.id), "jti": "j1"})
    monkeypatch.setattr(deps_mod, "validate_admin_session", AsyncMock(return_value=True))
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=admin)
    request = _request()

    ctx = await get_platform_admin(request, credentials=_credentials(), db=db)

    assert request.state.admin_ctx is ctx
    assert ctx == AdminContext(admin_id=admin.id, username="ops1", role="ops")


@pytest.mark.asyncio
async def test_require_admin_role_allows_super_admin_and_matching_role():
    ctx = AdminContext(admin_id=uuid4(), username="u", role="ops")
    checker = require_admin_role("ops")
    assert await checker(ctx=ctx) == ctx

    sa = AdminContext(admin_id=uuid4(), username="sa", role="super_admin")
    assert await checker(ctx=sa) == sa


@pytest.mark.asyncio
async def test_require_admin_role_denies_other_role():
    ctx = AdminContext(admin_id=uuid4(), username="u", role="viewer")
    checker = require_admin_role("ops", "billing")

    with pytest.raises(ForbiddenError, match="需要角色: ops, billing"):
        await checker(ctx=ctx)


@pytest.mark.asyncio
async def test_require_admin_role_without_roles_allows_any():
    ctx = AdminContext(admin_id=uuid4(), username="u", role="viewer")
    checker = require_admin_role()

    assert await checker(ctx=ctx) == ctx
