"""智能体对话入口鉴权：X-API-Key 通道、JWT 通道与权限收集。

回归背景（这条链路是**对外**接口，两类问题都是「静默放行」）：

1. JWT 通道曾手写两层循环收集 permission，与 ``get_tenant_context`` 分叉 ——
   ``User.roles`` 关系不带 ``deleted_at`` 条件，删掉的角色照样把 permission 带进 ctx。
   租户管理员在后台删了角色，以为收回了 ``agent:read``，实际这条对话入口仍放行。
2. ``X-API-Key`` 通道里「密钥租户 ≠ 创建者租户」只是脏数据，但若直接放行，
   ``ctx.tenant_id`` 会指向别人的租户 —— 后续所有查询都按该租户过滤。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import ForbiddenError, UnauthorizedError
from miles_core.security import create_access_token
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents import deps_api_auth

AGENT_ID = uuid4()


def _user(**over):
    data = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "username": "u",
        "is_superuser": False,
        "roles": [],
    }
    data.update(over)
    return SimpleNamespace(**data)


def _role(*codes, deleted=False):
    return SimpleNamespace(
        deleted_at=datetime.now(UTC) if deleted else None,
        permissions=[SimpleNamespace(code=c) for c in codes],
    )


def _request():
    request = MagicMock()
    request.state = SimpleNamespace(access_jti="jti-1")
    return request


async def _chat_auth(*, user, x_api_key=None, token_payload=None, token=None):
    creds = None
    if token is not None:
        from fastapi.security import HTTPAuthorizationCredentials

        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    with patch.object(deps_api_auth, "get_current_user", new_callable=AsyncMock, return_value=user):
        return await deps_api_auth.require_agent_chat_auth(
            agent_id=AGENT_ID,
            request=_request(),
            x_api_key=x_api_key,
            credentials=creds,
            db=AsyncMock(),
        )


# ── X-API-Key 通道 ───────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [None, "", "   "])
async def test_api_key_route_rejects_missing_header(raw):
    with pytest.raises(UnauthorizedError, match="缺少 X-API-Key"):
        await deps_api_auth.require_agent_api_key(agent_id=AGENT_ID, x_api_key=raw, db=AsyncMock())


@pytest.mark.asyncio
async def test_api_key_route_delegates_with_stripped_key():
    with patch.object(
        deps_api_auth,
        "_ctx_from_api_key",
        new_callable=AsyncMock,
        return_value=TenantContext(user_id=uuid4(), tenant_id=uuid4(), username="k", is_superuser=False, permissions=frozenset()),
    ) as ctx_from_key:
        ctx = await deps_api_auth.require_agent_api_key(
            agent_id=AGENT_ID,
            x_api_key="  mil_test_key  ",
            db=AsyncMock(),
        )

    ctx_from_key.assert_awaited_once()
    assert ctx_from_key.await_args.kwargs["api_key"] == "  mil_test_key  "
    assert ctx.username == "k"


@pytest.mark.asyncio
async def test_chat_prefers_api_key_over_jwt():
    """同时带 X-API-Key 与 JWT 时用 Key 通道（脚本调用不该受会话过期影响）。"""
    with patch.object(
        deps_api_auth,
        "_ctx_from_api_key",
        new_callable=AsyncMock,
        return_value=TenantContext(user_id=uuid4(), tenant_id=uuid4(), username="k", is_superuser=False, permissions=frozenset()),
    ) as ctx_from_key:
        ctx = await deps_api_auth.require_agent_chat_auth(
            agent_id=AGENT_ID,
            request=_request(),
            x_api_key="mil_test_key",
            credentials=None,
            db=AsyncMock(),
        )

    ctx_from_key.assert_awaited_once()
    assert ctx.username == "k"


@pytest.mark.asyncio
async def test_api_key_blank_whitespace_falls_through_to_jwt():
    user = _user(roles=[_role("agent:read")])
    ctx = await _chat_auth(user=user, x_api_key="   ")
    assert ctx.auth_via == "workbench"


@pytest.mark.asyncio
async def test_key_creator_tenant_mismatch_is_unauthorized():
    """密钥行租户与创建者租户不一致：不能拿别人的 tenant_id 继续跑。"""
    plain = "mil_abcdefgh_" + "x" * 40
    tenant_a, tenant_b = uuid4(), uuid4()
    row = SimpleNamespace(
        id=uuid4(),
        revoked_at=None,
        agent_id=AGENT_ID,
        tenant_id=tenant_a,
        created_by=uuid4(),
    )
    user = _user(tenant_id=tenant_b)

    with (
        patch.object(
            deps_api_auth.AgentApiKeyRepository,
            "get_by_hash",
            new_callable=AsyncMock,
            return_value=row,
        ),
        patch.object(
            deps_api_auth,
            "hash_agent_api_key",
            return_value="digest",
        ),
        patch.object(deps_api_auth, "AgentApiKeyRepository", autospec=True) as repo_cls,
    ):
        repo = MagicMock()
        repo.get_by_hash = AsyncMock(return_value=row)
        repo_cls.return_value = repo
        db = AsyncMock()
        db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: user))
        with pytest.raises(UnauthorizedError, match="密钥租户不一致"):
            await deps_api_auth._ctx_from_api_key(api_key=plain, agent_id=AGENT_ID, db=db)


@pytest.mark.asyncio
async def test_key_creator_missing_is_unauthorized():
    plain = "mil_abcdefgh_" + "x" * 40
    row = SimpleNamespace(id=uuid4(), revoked_at=None, agent_id=AGENT_ID, tenant_id=uuid4(), created_by=uuid4())

    with patch.object(deps_api_auth, "AgentApiKeyRepository", autospec=True) as repo_cls:
        repo = MagicMock()
        repo.get_by_hash = AsyncMock(return_value=row)
        repo_cls.return_value = repo
        db = AsyncMock()
        db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
        with pytest.raises(UnauthorizedError, match="密钥创建者不可用"):
            await deps_api_auth._ctx_from_api_key(api_key=plain, agent_id=AGENT_ID, db=db)


@pytest.mark.asyncio
async def test_unknown_key_is_unauthorized():
    plain = "mil_abcdefgh_" + "x" * 40
    with patch.object(deps_api_auth, "AgentApiKeyRepository", autospec=True) as repo_cls:
        repo = MagicMock()
        repo.get_by_hash = AsyncMock(return_value=None)
        repo_cls.return_value = repo
        with pytest.raises(UnauthorizedError, match="无效或已吊销"):
            await deps_api_auth._ctx_from_api_key(api_key=plain, agent_id=AGENT_ID, db=AsyncMock())


# ── JWT 通道：权限收集 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_jwt_collects_permissions_from_active_roles():
    ctx = await _chat_auth(user=_user(roles=[_role("agent:read", "kb:read")]))
    assert ctx.permissions == frozenset({"agent:read", "kb:read"})
    assert ctx.token_jti == "jti-1"


@pytest.mark.asyncio
async def test_jwt_ignores_soft_deleted_role():
    """删掉的角色不能再授予 agent:read —— 否则「收回权限」只是一句空话。"""
    user = _user(roles=[_role("agent:read", deleted=True)])
    with pytest.raises(ForbiddenError, match="agent:read"):
        await _chat_auth(user=user)


@pytest.mark.asyncio
async def test_jwt_keeps_live_role_alongside_deleted_one():
    user = _user(roles=[_role("agent:read"), _role("admin:all", deleted=True)])
    ctx = await _chat_auth(user=user)
    assert ctx.permissions == frozenset({"agent:read"})


@pytest.mark.asyncio
async def test_jwt_without_agent_read_is_forbidden():
    with pytest.raises(ForbiddenError, match="agent:read"):
        await _chat_auth(user=_user(roles=[_role("kb:read")]))


@pytest.mark.asyncio
async def test_superuser_bypasses_permission_check():
    ctx = await _chat_auth(user=_user(is_superuser=True))
    assert ctx.is_superuser is True


@pytest.mark.asyncio
async def test_jwt_auth_via_workbench_without_credentials():
    ctx = await _chat_auth(user=_user(roles=[_role("agent:read")]))
    assert ctx.auth_via == "workbench"


@pytest.mark.asyncio
async def test_jwt_auth_via_debug_token_detected_from_purpose():
    token = create_access_token(str(uuid4()), {"tenant_id": str(uuid4()), "purpose": "agent_api_debug"})
    ctx = await _chat_auth(user=_user(roles=[_role("agent:read")]), token=token)
    assert ctx.auth_via == "debug_token"


@pytest.mark.asyncio
async def test_jwt_regular_token_is_not_debug():
    token = create_access_token(str(uuid4()), {"tenant_id": str(uuid4())})
    ctx = await _chat_auth(user=_user(roles=[_role("agent:read")]), token=token)
    assert ctx.auth_via == "workbench"


@pytest.mark.asyncio
async def test_jwt_with_malformed_token_is_not_debug():
    """token 无法解码时 ``safe_decode_token`` 返回 None：仍按工作台处理，不崩。"""
    ctx = await _chat_auth(user=_user(roles=[_role("agent:read")]), token="not-a-jwt")
    assert ctx.auth_via == "workbench"
