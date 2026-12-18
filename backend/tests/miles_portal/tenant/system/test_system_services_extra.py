"""系统域仓储、配额与基础设施服务分支测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import ConflictError, ForbiddenError
from miles_portal.tenant.audit_log.repositories.audit_log import TenantAuditLogRepository
from miles_portal.tenant.system.repositories.role import RoleRepository
from miles_portal.tenant.system.repositories.user import UserRepository
from miles_portal.tenant.system.services import infra as infra_mod
from miles_portal.tenant.system.services import quota as quota_mod
from miles_portal.tenant.system.services.quota import (
    assert_can_create_agent,
    assert_can_create_flow,
    assert_tokens_monthly,
    count_agents,
    count_flows,
    get_tenant_quota_out,
)

# --------------------------------------------------------------------------- #
# 仓储
# --------------------------------------------------------------------------- #


class _Result:
    def __init__(self, *, scalar=None, scalar_one=None, scalars=None):
        self._scalar = scalar
        self._scalar_one = scalar_one
        self._rows = list(scalars or [])

    def scalar(self):
        return self._scalar

    def scalar_one_or_none(self):
        return self._scalar_one

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._rows))


class _FakeDB:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.stmts: list[object] = []

    async def execute(self, stmt, *args):
        self.stmts.append(stmt)
        return self.results.pop(0) if self.results else _Result()

    async def scalar(self, stmt):
        self.stmts.append(stmt)
        return None


async def test_user_repository_get_with_roles_filters_soft_deleted():
    user = SimpleNamespace(id=uuid4())
    db = _FakeDB([_Result(scalar_one=user)])

    got = await UserRepository(db).get_with_roles(user.id)

    assert got is user
    sql = " ".join(str(db.stmts[0]).split())
    assert "sys_users.id = " in sql
    assert "sys_users.deleted_at IS NULL" in sql


async def test_user_repository_get_by_username_and_ensure_unique():
    user = SimpleNamespace(id=uuid4(), username="alice")
    db = _FakeDB([_Result(scalar_one=user)])

    found = await UserRepository(db).get_by_username("alice")

    assert found is user
    sql = " ".join(str(db.stmts[0]).split())
    assert "sys_users.username = " in sql
    assert "sys_users.deleted_at IS NULL" in sql

    db_conflict = _FakeDB([_Result(scalar=True)])
    with pytest.raises(ConflictError, match="用户名已存在"):
        await UserRepository(db_conflict).ensure_username_unique("alice")

    db_ok = _FakeDB([_Result(scalar=False)])
    await UserRepository(db_ok).ensure_username_unique("bob")
    sql = " ".join(str(db_ok.stmts[0]).split())
    assert "sys_users.deleted_at IS NULL" in sql


async def test_user_repository_list_with_roles_delegates_to_list_page():
    repo = UserRepository(_FakeDB())
    captured = {}

    async def fake_list_page(**kwargs):
        captured.update(kwargs)
        return {"items": [], "total": 0}

    repo.list_page = fake_list_page  # type: ignore[method-assign]

    await repo.list_with_roles(page=2, size=5, filters=["f"])

    assert captured["page"] == 2
    assert captured["options"]


async def test_user_repository_load_roles_empty_and_scoped_query():
    db = _FakeDB()
    repo = UserRepository(db)

    assert await repo.load_roles([]) == []
    assert db.stmts == []

    role = SimpleNamespace(id=uuid4())
    tenant_id = uuid4()
    db2 = _FakeDB([_Result(scalars=[role])])
    got = await UserRepository(db2).load_roles([role.id], tenant_id=tenant_id)

    assert got == [role]
    sql = " ".join(str(db2.stmts[0]).split())
    assert "sys_roles.id IN" in sql
    assert "sys_roles.deleted_at IS NULL" in sql
    assert "sys_roles.tenant_id IS NULL" in sql

    db3 = _FakeDB([_Result(scalars=[role])])
    await UserRepository(db3).load_roles([role.id])
    sql = " ".join(str(db3.stmts[0]).split())
    assert "sys_roles.tenant_id IS NULL" not in sql


async def test_role_repository_get_with_permissions_and_load_permissions():
    role = SimpleNamespace(id=uuid4())
    db = _FakeDB([_Result(scalar_one=role)])
    repo = RoleRepository(db)

    got = await repo.get_with_permissions(role.id)

    assert got is role
    sql = " ".join(str(db.stmts[0]).split())
    assert "sys_roles.deleted_at IS NULL" in sql

    assert await repo.load_permissions([]) == []
    assert len(db.stmts) == 1

    perm = SimpleNamespace(id=uuid4())
    db2 = _FakeDB([_Result(scalars=[perm])])
    got_perms = await RoleRepository(db2).load_permissions([perm.id])

    assert got_perms == [perm]
    sql = " ".join(str(db2.stmts[0]).split())
    assert "sys_permissions.deleted_at IS NULL" in sql


async def test_audit_log_repository_list_by_tenant_applies_optional_filters():
    repo = TenantAuditLogRepository(_FakeDB())
    captured = {}

    async def fake_list_page(**kwargs):
        captured.update(kwargs)
        return kwargs

    repo.list_page = fake_list_page  # type: ignore[method-assign]

    tenant_id = uuid4()
    await repo.list_by_tenant(tenant_id)
    assert len(captured["filters"]) == 1
    assert captured["page"] == 1 and captured["size"] == 20

    uid = uuid4()
    await repo.list_by_tenant(
        tenant_id,
        page=3,
        size=5,
        user_id=uid,
        action="user.create",
        resource_type="user",
    )
    sql = " AND ".join(str(f) for f in captured["filters"])
    assert ".tenant_id" in sql
    assert ".user_id" in sql
    assert ".action" in sql
    assert ".resource_type" in sql
    assert captured["page"] == 3 and captured["size"] == 5


# --------------------------------------------------------------------------- #
# system quota service
# --------------------------------------------------------------------------- #


def _tenant(**over):
    base = dict(
        max_agents=2,
        max_flows=3,
        max_tokens_monthly=1000,
        tokens_used_month=10,
        max_knowledge_bases=5,
        max_storage_mb=100,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _quota_db(tenant=None):
    db = AsyncMock()
    db.get = AsyncMock(return_value=tenant)
    return db


async def test_count_agents_and_flows_handle_none_scalar():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)

    assert await count_agents(db, uuid4()) == 0
    assert await count_flows(db, uuid4()) == 0


async def test_quota_load_tenant_missing_raises_forbidden():
    db = _quota_db(None)

    with pytest.raises(ForbiddenError, match="租户不存在"):
        await assert_can_create_agent(db, uuid4())
    with pytest.raises(ForbiddenError, match="租户不存在"):
        await assert_can_create_flow(db, uuid4())
    with pytest.raises(ForbiddenError, match="租户不存在"):
        await assert_tokens_monthly(db, uuid4())
    with pytest.raises(ForbiddenError, match="租户不存在"):
        await get_tenant_quota_out(db, uuid4())


async def test_quota_agent_and_flow_limit_branches():
    tenant_id = uuid4()
    db = _quota_db(_tenant())

    with patch.object(quota_mod, "count_agents", AsyncMock(return_value=1)):
        await assert_can_create_agent(db, tenant_id)
    with patch.object(quota_mod, "count_agents", AsyncMock(return_value=2)):
        with pytest.raises(ForbiddenError, match="智能体数量已达上限"):
            await assert_can_create_agent(db, tenant_id)

    with patch.object(quota_mod, "count_flows", AsyncMock(return_value=2)):
        await assert_can_create_flow(db, tenant_id)
    with patch.object(quota_mod, "count_flows", AsyncMock(return_value=3)):
        with pytest.raises(ForbiddenError, match="流程数量已达上限"):
            await assert_can_create_flow(db, tenant_id)


async def test_assert_tokens_monthly_unlimited_and_exceeded():
    tenant_id = uuid4()

    await assert_tokens_monthly(_quota_db(_tenant(max_tokens_monthly=0)), tenant_id)
    await assert_tokens_monthly(_quota_db(_tenant(max_tokens_monthly=-1)), tenant_id)
    await assert_tokens_monthly(_quota_db(_tenant(max_tokens_monthly=100, tokens_used_month=99)), tenant_id)

    with pytest.raises(ForbiddenError, match="本月 Token 已达上限"):
        await assert_tokens_monthly(_quota_db(_tenant(max_tokens_monthly=100, tokens_used_month=100)), tenant_id)


async def test_get_tenant_quota_out_assembles_metrics():
    tenant_id = uuid4()
    tenant = _tenant()
    kb = {
        "used_knowledge_bases": 2,
        "max_knowledge_bases": 5,
        "used_storage_mb": 3,
        "max_storage_mb": 100,
    }
    with (
        patch.object(quota_mod, "get_kb_quota_out", AsyncMock(return_value=kb)),
        patch.object(quota_mod, "count_agents", AsyncMock(return_value=1)),
        patch.object(quota_mod, "count_flows", AsyncMock(return_value=2)),
        patch.object(quota_mod, "get_generative_daily_limit", AsyncMock(return_value=50)),
        patch.object(quota_mod, "count_generative_today", AsyncMock(return_value=7)),
    ):
        out = await get_tenant_quota_out(_quota_db(tenant), tenant_id)

    assert out.knowledge_bases.used == 2
    assert out.storage_mb.unit == "MB"
    assert out.agents.used == 1 and out.agents.max == 2
    assert out.flows.used == 2 and out.flows.max == 3
    assert out.tokens_monthly.used == 10 and out.tokens_monthly.max == 1000
    assert out.generative_daily.used == 7 and out.generative_daily.max == 50
    assert out.generative_daily.unit == "次/日"


# --------------------------------------------------------------------------- #
# system infra service
# --------------------------------------------------------------------------- #


async def test_infra_get_status_builds_model():
    payload = {
        "healthy": False,
        "status": "degraded",
        "components": [
            {"id": "postgres", "label": "PostgreSQL", "status": "ok"},
            {"id": "redis", "label": "Redis", "status": "unavailable", "message": "down"},
        ],
        "settings_preview": {"env": "test"},
    }
    with patch.object(infra_mod, "collect_infra_status", AsyncMock(return_value=payload)):
        out = await infra_mod.InfraService(None).get_status()

    assert out.healthy is False
    assert out.status == "degraded"
    assert [c.id for c in out.components] == ["postgres", "redis"]
    assert out.settings_preview == {"env": "test"}


async def test_infra_test_connection_defaults_filters_unknown_and_marks_skipped():
    probed = [{"id": "postgres", "label": "PostgreSQL", "status": "ok"}]

    async def fake_probe(ids):  # noqa: ANN001
        return [r for r in probed if r["id"] in ids]

    with patch.object(infra_mod, "probe_components", fake_probe):
        svc = infra_mod.InfraService(None)
        default_out = await svc.test_connection(None)
        explicit_out = await svc.test_connection(["postgres", "ghost"])

    assert [r.id for r in default_out.results] == ["postgres"]
    assert [r.id for r in explicit_out.results] == ["postgres", "ghost"]
    assert explicit_out.results[1].status == "skipped"
    assert explicit_out.results[1].message == "未知组件"
