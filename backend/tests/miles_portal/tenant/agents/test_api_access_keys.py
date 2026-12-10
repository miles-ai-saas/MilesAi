"""智能体 API Key CRUD：命名校验、上限、吊销幂等与租户隔离。

回归背景：

1. ``AgentApiKeyCreate.name`` 的 ``min_length=1`` 拦不住纯空白。``create_api_key``
   直接 ``body.name.strip()`` 落库，于是能建出「无名」密钥 —— 列表里显示为空，
   运维无法区分用途，吊销时容易选错对象；
2. 吊销必须幂等（已吊销再调不报错、也不重复写时间戳），且跨智能体/跨租户的
   ``key_id`` 只能得到 404/403，不能靠「顺手查到了就改」泄露存在性。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.api_access import (
    MAX_ACTIVE_AGENT_API_KEYS,
    AgentApiKeyCreate,
)
from miles_portal.tenant.agents.services.api_access import AgentApiAccessService

TENANT = uuid4()


def make_ctx(*, tenant_id=TENANT) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=False,
        permissions=frozenset({"agent:write"}),
    )


def make_agent(*, tenant_id=TENANT):
    return SimpleNamespace(id=uuid4(), tenant_id=tenant_id)


def make_key_row(*, agent_id, tenant_id=TENANT, revoked=False):
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_id,
        agent_id=agent_id,
        name="生产密钥",
        key_prefix="abcd1234",
        revoked_at=datetime.now(UTC) if revoked else None,
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
        last_used_at=None,
    )


def make_service(*, agent=None, ctx=None):
    agent = agent or make_agent()
    svc = AgentApiAccessService(AsyncMock(), ctx or make_ctx())
    svc.repo = MagicMock()
    svc.repo.get_by_id = AsyncMock(return_value=agent)
    svc.keys = MagicMock()
    svc.keys.count_active = AsyncMock(return_value=0)
    svc.keys.list_by_agent = AsyncMock(return_value=[])
    svc.keys.get_by_id = AsyncMock(return_value=None)
    created = make_key_row(agent_id=agent.id)
    svc.keys.create = AsyncMock(return_value=created)
    svc.agent = agent
    svc.created = created
    return svc


# ── create_api_key ───────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["   ", "\t\n", " \u3000 "])
async def test_create_rejects_blank_name(name):
    svc = make_service()
    with pytest.raises(BadRequestError, match="密钥名称不能为空"):
        await svc.create_api_key(svc.agent.id, AgentApiKeyCreate(name=name))
    svc.keys.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_strips_name_before_persisting():
    svc = make_service()
    await svc.create_api_key(svc.agent.id, AgentApiKeyCreate(name="  生产密钥  "))
    assert svc.keys.create.await_args.kwargs["name"] == "生产密钥"


@pytest.mark.asyncio
async def test_create_enforces_active_limit():
    svc = make_service()
    svc.keys.count_active = AsyncMock(return_value=MAX_ACTIVE_AGENT_API_KEYS)
    with pytest.raises(BadRequestError, match=f"最多 {MAX_ACTIVE_AGENT_API_KEYS} 个"):
        await svc.create_api_key(svc.agent.id, AgentApiKeyCreate(name="k"))
    svc.keys.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_returns_secret_once_with_active_status():
    svc = make_service()
    out = await svc.create_api_key(svc.agent.id, AgentApiKeyCreate(name="k"))

    assert out.secret.startswith("mil_")
    assert out.status == "active"
    assert out.warning
    # 明文只出现在创建响应；元数据里不应有 secret 字段泄漏路径
    assert "secret" not in svc.created.__dict__


@pytest.mark.asyncio
async def test_create_rejects_unknown_agent():
    svc = make_service()
    svc.repo.get_by_id = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError, match="智能体不存在"):
        await svc.create_api_key(uuid4(), AgentApiKeyCreate(name="k"))


@pytest.mark.asyncio
async def test_create_rejects_cross_tenant_agent():
    svc = make_service(agent=make_agent(tenant_id=uuid4()))
    with pytest.raises(ForbiddenError):
        await svc.create_api_key(svc.agent.id, AgentApiKeyCreate(name="k"))


# ── list_api_keys ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_defaults_to_active_only():
    svc = make_service()
    active = make_key_row(agent_id=svc.agent.id)
    svc.keys.list_by_agent = AsyncMock(return_value=[active])

    out = await svc.list_api_keys(svc.agent.id)

    assert svc.keys.list_by_agent.await_args.kwargs["include_revoked"] is False
    assert [k.status for k in out] == ["active"]


@pytest.mark.asyncio
async def test_list_can_include_revoked():
    svc = make_service()
    revoked = make_key_row(agent_id=svc.agent.id, revoked=True)
    svc.keys.list_by_agent = AsyncMock(return_value=[revoked])

    out = await svc.list_api_keys(svc.agent.id, include_revoked=True)

    assert svc.keys.list_by_agent.await_args.kwargs["include_revoked"] is True
    assert out[0].status == "revoked"


# ── revoke_api_key ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_revoke_sets_timestamp_and_flushes():
    svc = make_service()
    row = make_key_row(agent_id=svc.agent.id)
    svc.keys.get_by_id = AsyncMock(return_value=row)

    out = await svc.revoke_api_key(svc.agent.id, row.id)

    assert out.status == "revoked"
    assert row.revoked_at is not None
    svc.db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoke_is_idempotent():
    """重复吊销不报错，也不覆盖首次吊销时间（审计要看真实吊销时刻）。"""
    svc = make_service()
    revoked_at = datetime(2026, 1, 1, tzinfo=UTC)
    row = make_key_row(agent_id=svc.agent.id, revoked=True)
    row.revoked_at = revoked_at
    svc.keys.get_by_id = AsyncMock(return_value=row)

    out = await svc.revoke_api_key(svc.agent.id, row.id)

    assert row.revoked_at == revoked_at
    svc.db.flush.assert_not_awaited()
    assert out.revoked_at == revoked_at


@pytest.mark.asyncio
async def test_revoke_rejects_key_of_other_agent():
    svc = make_service()
    svc.keys.get_by_id = AsyncMock(return_value=make_key_row(agent_id=uuid4()))
    with pytest.raises(NotFoundError, match="密钥不存在"):
        await svc.revoke_api_key(svc.agent.id, uuid4())


@pytest.mark.asyncio
async def test_revoke_rejects_missing_key():
    svc = make_service()
    with pytest.raises(NotFoundError):
        await svc.revoke_api_key(svc.agent.id, uuid4())


@pytest.mark.asyncio
async def test_revoke_rejects_cross_tenant_key_row():
    """key_id 属于本智能体但记录跨租户（脏数据）：不能改。"""
    svc = make_service()
    row = make_key_row(agent_id=svc.agent.id, tenant_id=uuid4())
    svc.keys.get_by_id = AsyncMock(return_value=row)
    with pytest.raises(ForbiddenError):
        await svc.revoke_api_key(svc.agent.id, row.id)


# ── create_debug_token ──────────────────────────────────────


@pytest.mark.asyncio
async def test_debug_token_rejects_unknown_agent():
    svc = make_service()
    svc.repo.get_by_id = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.create_debug_token(uuid4())


@pytest.mark.asyncio
async def test_debug_token_rejects_cross_tenant_agent():
    svc = make_service(agent=make_agent(tenant_id=uuid4()))
    with pytest.raises(ForbiddenError):
        await svc.create_debug_token(svc.agent.id)


@pytest.mark.asyncio
async def test_debug_token_registers_session_with_provided_metadata():
    svc = make_service()
    with patch(
        "miles_portal.tenant.agents.services.api_access.session_store.register_session",
        new_callable=AsyncMock,
    ) as reg:
        out = await svc.create_debug_token(svc.agent.id, user_agent="pytest", ip="10.0.0.1")

    kwargs = reg.await_args.kwargs
    assert kwargs["user_agent"] == "pytest"
    assert kwargs["ip"] == "10.0.0.1"
    assert out.agent_id == svc.agent.id
    assert out.expires_in > 0
    assert out.warning


@pytest.mark.asyncio
async def test_debug_token_defaults_user_agent():
    svc = make_service()
    with patch(
        "miles_portal.tenant.agents.services.api_access.session_store.register_session",
        new_callable=AsyncMock,
    ) as reg:
        await svc.create_debug_token(svc.agent.id)

    assert reg.await_args.kwargs["user_agent"] == "agent-api-debug"
    assert reg.await_args.kwargs["ip"] is None
