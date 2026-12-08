"""不变式：用户被软删后，三条鉴权入口都不得再放行。

HTTP（JWT）、Agent API Key、WebSocket 各自独立查 ``sys_users``。若三处都只看
``is_active``，任何一条「只写 ``deleted_at``、不置 ``is_active=False``」的删除路径
都会让 access token 继续用满有效期（默认 60 分钟）。这里锁住三处查询都带
``deleted_at IS NULL``，而不依赖删除方额外记得禁用账号。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials

from miles_common.exceptions import UnauthorizedError
from miles_core import deps
from miles_core.security import create_access_token
from miles_portal.tenant.agents import deps_api_auth
from miles_portal.tenant.agents.repositories.api_key import AgentApiKeyRepository
from miles_portal.tenant.agents.ws import auth as ws_auth


def _assert_query_filters_soft_deleted(stmt: object) -> None:
    sql = " ".join(str(stmt).split())
    assert "sys_users.deleted_at IS NULL" in sql, f"鉴权查询未排除软删用户：{sql}"


def _db_returning(scalar: object) -> AsyncMock:
    """``db.execute(...).scalar_one_or_none()`` 返回给定值（None 即未命中）。"""
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_http_auth_excludes_soft_deleted_users() -> None:
    creds = HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=create_access_token(str(uuid4()), {"tenant_id": str(uuid4())}),
    )
    db = _db_returning(None)

    with patch.object(deps.session_store, "is_token_blacklisted", AsyncMock(return_value=False)), pytest.raises(UnauthorizedError):
        await deps.get_current_user(credentials=creds, db=db, request=MagicMock(spec=Request))

    _assert_query_filters_soft_deleted(db.execute.await_args.args[0])


@pytest.mark.asyncio
async def test_websocket_auth_excludes_soft_deleted_users() -> None:
    token = create_access_token(str(uuid4()), {"tenant_id": str(uuid4())})
    db = _db_returning(None)

    with pytest.raises(UnauthorizedError):
        await ws_auth.resolve_tenant_context(db, token)

    _assert_query_filters_soft_deleted(db.execute.await_args.args[0])


@pytest.mark.asyncio
async def test_agent_api_key_auth_excludes_soft_deleted_creator() -> None:
    agent_id, tenant_id = uuid4(), uuid4()
    row = MagicMock()
    row.agent_id = agent_id
    row.tenant_id = tenant_id
    row.created_by = uuid4()
    row.revoked_at = None

    db = _db_returning(None)

    with patch.object(AgentApiKeyRepository, "get_by_hash", AsyncMock(return_value=row)), pytest.raises(UnauthorizedError):
        await deps_api_auth._ctx_from_api_key(api_key="mk_test", agent_id=agent_id, db=db)

    _assert_query_filters_soft_deleted(db.execute.await_args.args[0])
