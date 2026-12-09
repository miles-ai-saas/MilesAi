"""应用升级：安装校验、diff 采集、快照与版本写入。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.marketplace.models import MarketplaceAppStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import upgrade as upgrade_mod
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def fake_app(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "name": "报表助手",
        "version": "2.0.0",
        "status": MarketplaceAppStatus.PUBLISHED.value,
        "manifest": {},
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_install(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "app_id": uuid4(),
        "tenant_id": TENANT,
        "installed_version": "1.0.0",
        "flow_id": None,
        "agent_id": None,
        "kb_id": None,
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "app": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock()
    monkeypatch.setattr(upgrade_mod, "apply_resources_to_install", AsyncMock())
    flow_svc = SimpleNamespace(repo=SimpleNamespace(get_version=AsyncMock(return_value=None)))
    monkeypatch.setattr(upgrade_mod, "FlowService", lambda db, ctx: flow_svc)
    return SimpleNamespace(db=db, ctx=make_ctx(), mod=upgrade_mod, flow_svc=flow_svc)


def service(env, ctx: TenantContext | None = None) -> MarketplaceService:
    return MarketplaceService(env.db, ctx or env.ctx)


def one(value) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(scalar_one_or_none=lambda: value)


# ── 安装校验 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upgrade_requires_install(env) -> None:
    env.db.execute = AsyncMock(return_value=one(None))

    with pytest.raises(BadRequestError, match="未安装该应用"):
        await service(env)._get_install_for_upgrade(uuid4())


@pytest.mark.asyncio
async def test_upgrade_requires_published(env) -> None:
    install = fake_install(app=fake_app(status=MarketplaceAppStatus.ARCHIVED.value))
    env.db.execute = AsyncMock(return_value=one(install))

    with pytest.raises(BadRequestError, match="应用未发布"):
        await service(env)._get_install_for_upgrade(install.app_id)


@pytest.mark.asyncio
async def test_upgrade_loads_app_when_relation_missing(env) -> None:
    install = fake_install(app=None)
    app = fake_app()
    env.db.execute = AsyncMock(return_value=one(install))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    got_install, got_app = await svc._get_install_for_upgrade(install.app_id)

    assert got_install is install
    assert got_app is app


@pytest.mark.asyncio
async def test_upgrade_filters_tenant(env) -> None:
    install = fake_install(app=fake_app())
    env.db.execute = AsyncMock(return_value=one(install))

    await service(env)._get_install_for_upgrade(install.app_id)

    assert str(TENANT) in str(env.db.execute.await_args.args[0].compile().params.values())


# ── diff 采集 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_collect_diffs_all_resources(env) -> None:
    kb = SimpleNamespace(name="库", description="kd")
    flow = SimpleNamespace(id=uuid4(), name="流", description="fd", current_version=3)
    agent = SimpleNamespace(name="助手", description="ad", system_prompt="你是助手")
    install = fake_install(kb_id=uuid4(), flow_id=uuid4(), agent_id=uuid4())
    app = fake_app(
        manifest={
            "resources": {
                "knowledge_base": {"name": "新库", "description": "kd"},
                "flow": {"name": "流", "graph_json": {"nodes": [{"id": "n2"}], "edges": []}},
                "agent": {"name": "助手", "system_prompt": "新提示"},
            }
        }
    )
    install = SimpleNamespace(**{**install.__dict__, "flow_id": flow.id})
    env.db.get = AsyncMock(side_effect=[kb, flow, agent])
    env.flow_svc.repo.get_version = AsyncMock(return_value=SimpleNamespace(graph_json={"nodes": [], "edges": []}))
    svc = service(env)

    diffs = await svc._collect_upgrade_diffs(install, app)

    assert [d.resource_id for d in diffs] == [install.kb_id, install.flow_id, install.agent_id]
    assert any(d.has_changes for d in diffs)


@pytest.mark.asyncio
async def test_collect_diffs_skips_resources_not_installed(env) -> None:
    install = fake_install(kb_id=None, flow_id=None, agent_id=None)
    app = fake_app(manifest={"resources": {"knowledge_base": {"name": "库"}, "flow": {"name": "流"}, "agent": {}}})

    assert await service(env)._collect_upgrade_diffs(install, app) == []


@pytest.mark.asyncio
async def test_collect_diffs_handles_deleted_entities(env) -> None:
    install = fake_install(kb_id=uuid4(), flow_id=uuid4(), agent_id=uuid4())
    app = fake_app(
        manifest={
            "resources": {
                "knowledge_base": {"name": "库"},
                "flow": {"name": "流", "graph_json": {"nodes": [], "edges": []}},
                "agent": {"name": "助手"},
            }
        }
    )
    env.db.get = AsyncMock(return_value=None)
    svc = service(env)

    diffs = await svc._collect_upgrade_diffs(install, app)

    assert len(diffs) == 3
    assert all(d.resource_id for d in diffs)


@pytest.mark.asyncio
async def test_collect_diffs_non_dict_manifest(env) -> None:
    # manifest 形状不可信：字符串 manifest 不能把升级预览打成 500
    install = fake_install(kb_id=uuid4())
    app = fake_app(manifest="bad")

    assert await service(env)._collect_upgrade_diffs(install, app) == []


@pytest.mark.asyncio
async def test_collect_diffs_non_dict_spec(env) -> None:
    install = fake_install(kb_id=uuid4())
    app = fake_app(manifest={"resources": {"knowledge_base": True}})

    assert await service(env)._collect_upgrade_diffs(install, app) == []


# ── 预览 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_upgrade(env) -> None:
    install = fake_install(installed_version="1.0.0")
    app = fake_app(version="2.0.0")
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, app))
    svc._collect_upgrade_diffs = AsyncMock(return_value=[])

    preview = await svc.preview_upgrade(app.id)

    assert preview.installed_version == "1.0.0"
    assert preview.target_version == "2.0.0"
    assert preview.resources == []


# ── 执行 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upgrade_rejects_same_version(env) -> None:
    install = fake_install(installed_version="2.0.0")
    app = fake_app(version="2.0.0")
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, app))

    with pytest.raises(BadRequestError, match="已是最新版本"):
        await svc.upgrade_app(app.id)


@pytest.mark.asyncio
async def test_upgrade_takes_snapshot_and_applies(env) -> None:
    install = fake_install(installed_version="1.0.0")
    app = fake_app(
        version="2.0.0",
        manifest={"resources": {"knowledge_base": {"name": "新库"}}},
    )
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, app))
    svc._save_install_snapshot = AsyncMock()

    result = await svc.upgrade_app(app.id)

    # 升级前必须留快照，否则无法回滚
    svc._save_install_snapshot.assert_awaited_once_with(install, version="1.0.0")
    assert install.installed_version == "2.0.0"
    assert result.previous_version == "1.0.0"
    assert result.new_version == "2.0.0"
    assert "1.0.0" in result.message and "2.0.0" in result.message
    env.mod.apply_resources_to_install.assert_awaited_once()
    assert env.mod.apply_resources_to_install.await_args.args[3] == {"knowledge_base": {"name": "新库"}}


@pytest.mark.asyncio
async def test_upgrade_with_bad_manifest_still_versions(env) -> None:
    install = fake_install(installed_version="1.0.0")
    app = fake_app(version="2.0.0", manifest=None)
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, app))
    svc._save_install_snapshot = AsyncMock()

    await svc.upgrade_app(app.id)

    env.mod.apply_resources_to_install.assert_awaited_once()
    assert env.mod.apply_resources_to_install.await_args.args[3] == {}
    assert install.installed_version == "2.0.0"
