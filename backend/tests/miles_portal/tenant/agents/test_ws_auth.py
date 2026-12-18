"""Agent WebSocket 握手鉴权（``agents/ws/auth.py``）完整行为测试。

加固点：JWT ``sub`` 原样绑定到 ``User.id`` 查询，非 UUID 会在 asyncpg 层抛
DataError 变成 500；现提前解析并映射 401。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import UnauthorizedError
from miles_portal.tenant.agents.ws import auth as mod


def _ws(*, query: dict | None = None, authorization: str | None = None):
    headers = {}
    if authorization is not None:
        headers["authorization"] = authorization
    return SimpleNamespace(query_params=query or {}, headers=headers)


# ── extract_bearer_token ─────────────────────────────────────


def test_extract_token_from_query_strips_spaces():
    assert mod.extract_bearer_token(_ws(query={"token": "  abc  "})) == "abc"


def test_extract_blank_query_token_falls_back_to_header():
    ws = _ws(query={"token": "   "}, authorization="Bearer header-token")
    assert mod.extract_bearer_token(ws) == "header-token"


def test_extract_header_case_insensitive_and_empty_after_prefix():
    assert mod.extract_bearer_token(_ws(authorization="bearer tok")) == "tok"
    assert mod.extract_bearer_token(_ws(authorization="bearer   ")) is None


def test_extract_returns_none_without_any_token():
    assert mod.extract_bearer_token(_ws()) is None
    assert mod.extract_bearer_token(_ws(authorization="Basic abc")) is None


# ── resolve_tenant_context ───────────────────────────────────


def _db_returning(scalar: object) -> AsyncMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_resolve_rejects_invalid_or_non_access_token(monkeypatch):
    db = _db_returning(None)
    monkeypatch.setattr(mod, "safe_decode_token", lambda _t: None)
    with pytest.raises(UnauthorizedError, match="无效或过期"):
        await mod.resolve_tenant_context(db, "bad")

    monkeypatch.setattr(mod, "safe_decode_token", lambda _t: {"type": "refresh", "sub": str(uuid4())})
    with pytest.raises(UnauthorizedError, match="无效或过期"):
        await mod.resolve_tenant_context(db, "refresh")
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_rejects_missing_or_non_uuid_subject(monkeypatch):
    db = _db_returning(None)

    monkeypatch.setattr(mod, "safe_decode_token", lambda _t: {"type": "access"})
    with pytest.raises(UnauthorizedError, match="无效令牌载荷"):
        await mod.resolve_tenant_context(db, "tok")

    monkeypatch.setattr(mod, "safe_decode_token", lambda _t: {"type": "access", "sub": "not-a-uuid"})
    with pytest.raises(UnauthorizedError, match="无效令牌载荷"):
        await mod.resolve_tenant_context(db, "tok")

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_rejects_missing_user(monkeypatch):
    db = _db_returning(None)
    monkeypatch.setattr(mod, "safe_decode_token", lambda _t: {"type": "access", "sub": str(uuid4())})

    with pytest.raises(UnauthorizedError, match="用户不存在"):
        await mod.resolve_tenant_context(db, "tok")

    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_builds_context_with_role_permissions(monkeypatch):
    user_id, tenant_id = uuid4(), uuid4()
    user = SimpleNamespace(
        id=user_id,
        tenant_id=tenant_id,
        username="alice",
        is_superuser=False,
        roles=[
            SimpleNamespace(
                deleted_at=None,
                permissions=[SimpleNamespace(code="agent:read"), SimpleNamespace(code="agent:write")],
            ),
            SimpleNamespace(
                deleted_at="2026-01-01",
                permissions=[SimpleNamespace(code="admin:all")],
            ),
        ],
    )
    db = _db_returning(user)
    monkeypatch.setattr(mod, "safe_decode_token", lambda _t: {"type": "access", "sub": str(user_id)})

    ctx = await mod.resolve_tenant_context(db, "tok")

    assert ctx.user_id == user_id
    assert ctx.tenant_id == tenant_id
    assert ctx.username == "alice"
    assert ctx.permissions == frozenset({"agent:read", "agent:write"})
