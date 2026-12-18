"""系统配置/健康检查/基础设施/配额视图路由分发测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_portal.tenant.system.schemas.config import SystemConfigUpsert
from miles_portal.tenant.system.schemas.infra import InfraTestConnectionIn
from miles_portal.tenant.system.views import configs as config_views
from miles_portal.tenant.system.views import health as health_views
from miles_portal.tenant.system.views import infra as infra_views
from miles_portal.tenant.system.views import quota as quota_views

CTX = SimpleNamespace(tenant_id=uuid4())
DB = object()


# ── configs ──────────────────────────────────────────────────


@pytest.fixture
def config_cls(monkeypatch):
    created: list[SimpleNamespace] = []

    class _Fake:
        def __init__(self, db, ctx):
            self.list_definitions = AsyncMock(return_value="defs")
            self.runtime_info = AsyncMock(return_value="runtime")
            self.list_configs = AsyncMock(return_value="configs")
            self.upsert_config = AsyncMock(return_value="upserted")
            created.append(self)

    monkeypatch.setattr(config_views, "SystemConfigService", _Fake)
    return created


@pytest.mark.asyncio
async def test_config_routes(config_cls):
    assert (await config_views.list_config_definitions(ctx=CTX, db=DB)).data == "defs"
    assert (await config_views.get_runtime_info(ctx=CTX, db=DB)).data == "runtime"
    assert (await config_views.list_configs(ctx=CTX, db=DB)).data == "configs"

    body = SystemConfigUpsert(value={"value": 10})
    assert (await config_views.upsert_config("ingest.max_file_mb", body, ctx=CTX, db=DB)).data == "upserted"
    config_cls[-1].upsert_config.assert_awaited_once_with("ingest.max_file_mb", body)


# ── health ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_check_delegates(monkeypatch):
    check = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(health_views.HealthService, "check", check)

    assert await health_views.health() == {"status": "ok"}
    check.assert_awaited_once()


# ── infra ────────────────────────────────────────────────────


@pytest.fixture
def infra_svc(monkeypatch):
    fake = SimpleNamespace(
        get_status=AsyncMock(return_value="status"),
        test_connection=AsyncMock(return_value="tested"),
    )
    monkeypatch.setattr(infra_views, "_svc", lambda db, ctx: fake)
    return fake


def test_infra_svc_factory_builds_service():
    from miles_portal.tenant.system.services.infra import InfraService

    assert isinstance(infra_views._svc(DB, CTX), InfraService)


@pytest.mark.asyncio
async def test_infra_status_and_test_connection(infra_svc):
    assert (await infra_views.get_infra_status(ctx=CTX, db=DB)).data == "status"
    infra_svc.get_status.assert_awaited_once()

    assert (await infra_views.test_infra_connection(None, ctx=CTX, db=DB)).data == "tested"
    infra_svc.test_connection.assert_awaited_with(None)

    body = InfraTestConnectionIn(components=["db", "redis"])
    await infra_views.test_infra_connection(body, ctx=CTX, db=DB)
    infra_svc.test_connection.assert_awaited_with(["db", "redis"])

    body_empty = InfraTestConnectionIn(components=[])
    await infra_views.test_infra_connection(body_empty, ctx=CTX, db=DB)
    infra_svc.test_connection.assert_awaited_with(None)


@pytest.mark.asyncio
async def test_infra_redis_and_worker_info(monkeypatch):
    redis_info = AsyncMock(return_value={"connected": True})
    worker_info = AsyncMock(return_value={"workers": 1})
    monkeypatch.setattr(infra_views, "get_redis_info", redis_info)
    monkeypatch.setattr(infra_views, "get_worker_info", worker_info)

    assert (await infra_views.get_redis_cache_info(ctx=CTX)).data == {"connected": True}
    assert (await infra_views.get_celery_worker_info(ctx=CTX)).data == {"workers": 1}


# ── quota ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_system_quota_delegates(monkeypatch):
    quota = AsyncMock(return_value="quota")
    monkeypatch.setattr(quota_views, "get_tenant_quota_out", quota)

    assert (await quota_views.get_system_quota(ctx=CTX, db=DB)).data == "quota"
    quota.assert_awaited_once_with(DB, CTX.tenant_id)
