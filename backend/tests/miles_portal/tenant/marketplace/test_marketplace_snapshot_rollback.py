"""安装快照、回滚与资源采集/写回（``snapshot.py`` + ``rollback.py`` + ``util/install_resources.py``）。

回滚链路是整个市场域最危险的一段：它会覆盖租户现有的 KB / Flow / Agent。
边界关注点：
- 没有快照时必须 400，而不是回滚成空对象；
- 快照按 install 隔离且带租户条件（跨租户读到别人的快照等于数据泄漏）；
- 每安装最多保留 10 条快照，否则表会无限增长；
- manifest 里的 ``graph_json`` 可能是字符串/空 dict，必须回落模板，不能冒 500；
- 采集时 Flow 版本号 0（未发布）不应去查不存在的版本行。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.marketplace.models import MarketplaceAppStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService
from miles_portal.tenant.marketplace.util import install_resources as res_mod

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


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
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_snapshot(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "install_id": uuid4(),
        "tenant_id": TENANT,
        "app_id": uuid4(),
        "version": "1.0.0",
        "resources": {},
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env():  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.delete = AsyncMock()
    db.refresh = AsyncMock()
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env) -> MarketplaceService:  # noqa: ANN001
    return MarketplaceService(env.db, env.ctx)


def rows(values: list) -> SimpleNamespace:
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: values))


def one(value) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(scalar_one_or_none=lambda: value)


# --------------------------------------------------------------------------- #
# _save_install_snapshot / _trim_install_snapshots
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_save_snapshot_writes_captured_resources(env, monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.marketplace.services.marketplace import snapshot as snap_mod

    captured = {"agent": {"name": "助手"}}
    monkeypatch.setattr(snap_mod, "capture_install_resources", AsyncMock(return_value=captured))
    env.db.execute = AsyncMock(return_value=rows([]))
    install = fake_install()
    svc = service(env)

    await svc._save_install_snapshot(install, version="1.0.0")

    snap = env.db.add.call_args.args[0]
    assert snap.install_id == install.id
    assert snap.tenant_id == TENANT, "快照必须带租户：回滚查询按租户过滤"
    assert snap.app_id == install.app_id
    assert snap.version == "1.0.0"
    assert snap.resources == captured


@pytest.mark.asyncio
async def test_save_snapshot_trims_old_rows(env, monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.marketplace.services.marketplace import snapshot as snap_mod

    monkeypatch.setattr(snap_mod, "capture_install_resources", AsyncMock(return_value={}))
    extras = [fake_snapshot() for _ in range(3)]
    existing = [fake_snapshot() for _ in range(snap_mod._MAX_SNAPSHOTS_PER_INSTALL)]
    env.db.execute = AsyncMock(return_value=rows([*existing, *extras]))
    svc = service(env)

    await svc._save_install_snapshot(fake_install(), version="2.0.0")

    deleted = [c.args[0] for c in env.db.delete.await_args_list]
    assert deleted == extras, "只删除超出上限的旧快照，且是最近 N 条之外的那批"


@pytest.mark.asyncio
async def test_trim_keeps_all_when_under_limit(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(return_value=rows([fake_snapshot() for _ in range(3)]))

    await service(env)._trim_install_snapshots(uuid4())

    env.db.delete.assert_not_awaited()


# --------------------------------------------------------------------------- #
# _get_latest_snapshot / _restore_latest_snapshot
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_latest_snapshot_filters_install_and_tenant(env) -> None:  # noqa: ANN001
    install_id = uuid4()
    env.db.execute = AsyncMock(return_value=one(None))

    await service(env)._get_latest_snapshot(install_id)

    stmt = env.db.execute.await_args.args[0]
    params = stmt.compile().params.values()
    assert install_id in params
    assert TENANT in params, "缺租户条件会读到别的租户的快照"


@pytest.mark.asyncio
async def test_restore_without_snapshot_is_400(env) -> None:  # noqa: ANN001
    svc = service(env)
    svc._get_latest_snapshot = AsyncMock(return_value=None)

    with pytest.raises(BadRequestError, match="没有可回滚的历史版本"):
        await svc._restore_latest_snapshot(fake_install())


@pytest.mark.asyncio
async def test_restore_applies_resources_and_consumes_snapshot(env, monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.marketplace.services.marketplace import snapshot as snap_mod

    applied: dict = {}

    async def fake_apply(db, ctx, install, resources, *, remark=""):  # noqa: ANN001, ANN202
        applied.update(resources=resources, remark=remark)

    monkeypatch.setattr(snap_mod, "apply_resources_to_install", fake_apply)
    snap = fake_snapshot(version="0.9.0", resources={"agent": {"name": "旧助手"}})
    install = fake_install(installed_version="1.0.0")
    svc = service(env)
    svc._get_latest_snapshot = AsyncMock(return_value=snap)

    out = await svc._restore_latest_snapshot(install)

    assert out is snap
    assert install.installed_version == "0.9.0"
    assert applied["resources"] == {"agent": {"name": "旧助手"}}
    assert "0.9.0" in applied["remark"]
    env.db.delete.assert_awaited_once_with(snap), "回滚后该快照应消费掉，避免重复回滚"


@pytest.mark.asyncio
async def test_restore_tolerates_null_resources(env, monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.marketplace.services.marketplace import snapshot as snap_mod

    monkeypatch.setattr(snap_mod, "apply_resources_to_install", AsyncMock())
    snap = fake_snapshot(resources=None)
    svc = service(env)
    svc._get_latest_snapshot = AsyncMock(return_value=snap)

    await svc._restore_latest_snapshot(fake_install())

    assert snap_mod.apply_resources_to_install.await_args.args[3] == {}


# --------------------------------------------------------------------------- #
# preview_rollback
# --------------------------------------------------------------------------- #


def _install_with_all_resources(**over) -> SimpleNamespace:
    return fake_install(kb_id=uuid4(), flow_id=uuid4(), agent_id=uuid4(), **over)


@pytest.mark.asyncio
async def test_preview_rollback_requires_snapshot(env) -> None:  # noqa: ANN001
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(fake_install(), SimpleNamespace(id=uuid4(), name="A")))
    svc._get_latest_snapshot = AsyncMock(return_value=None)

    with pytest.raises(BadRequestError, match="没有可回滚的历史版本"):
        await svc.preview_rollback(uuid4())


@pytest.mark.asyncio
async def test_preview_rollback_builds_all_resource_diffs(env, monkeypatch) -> None:  # noqa: ANN001
    install = _install_with_all_resources()
    resources = {
        "knowledge_base": {"name": "旧库"},
        "flow": {"name": "旧流", "graph_json": {"nodes": [], "edges": []}},
        "agent": {"name": "旧助手", "system_prompt": "旧提示"},
    }
    env.db.get = AsyncMock(
        side_effect=[
            SimpleNamespace(name="新库", description="d1"),
            SimpleNamespace(id=install.flow_id, name="新流", description="d2", current_version=2),
            SimpleNamespace(name="新助手", description="d3", system_prompt="新提示"),
        ]
    )
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, SimpleNamespace(id=uuid4(), name="报表助手", version="2.0.0")))
    svc._get_latest_snapshot = AsyncMock(return_value=fake_snapshot(version="0.9.0", resources=resources))
    monkeypatch.setattr(
        "miles_portal.tenant.flows.services.flow.FlowService",
        lambda db, ctx: SimpleNamespace(repo=SimpleNamespace(get_version=AsyncMock(return_value=SimpleNamespace(graph_json={"nodes": []})))),
    )

    preview = await svc.preview_rollback(uuid4())

    assert preview.can_rollback is True
    assert preview.current_version == "1.0.0"
    assert preview.target_version == "0.9.0"
    assert {r.resource_type for r in preview.resources} == {"knowledge_base", "flow", "agent"}
    assert "0.9.0" in preview.message


@pytest.mark.asyncio
async def test_preview_rollback_handles_deleted_entities(env) -> None:  # noqa: ANN001
    install = _install_with_all_resources()
    env.db.get = AsyncMock(return_value=None)
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, SimpleNamespace(id=uuid4(), name="报表助手", version="2.0.0")))
    svc._get_latest_snapshot = AsyncMock(
        return_value=fake_snapshot(
            resources={
                "knowledge_base": {"name": "库"},
                "flow": {"name": "流", "graph_json": {"nodes": []}},
                "agent": {"name": "助手"},
            }
        )
    )

    preview = await svc.preview_rollback(uuid4())

    assert len(preview.resources) == 3, "实体被删除也要给出 diff（否则用户看不到会重建什么）"


@pytest.mark.asyncio
async def test_preview_rollback_skips_missing_keys(env) -> None:  # noqa: ANN001
    install = _install_with_all_resources()
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, SimpleNamespace(id=uuid4(), name="A", version="2.0.0")))
    svc._get_latest_snapshot = AsyncMock(return_value=fake_snapshot(resources={}))

    preview = await svc.preview_rollback(uuid4())

    assert preview.resources == []
    env.db.get.assert_not_called()


# --------------------------------------------------------------------------- #
# rollback_app
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rollback_reports_versions(env) -> None:  # noqa: ANN001
    install = fake_install(installed_version="2.0.0")
    app = SimpleNamespace(id=uuid4(), name="报表助手", version="2.0.0")
    snap = fake_snapshot(version="1.0.0")
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, app))

    async def restore(target):  # noqa: ANN001, ANN202
        target.installed_version = "1.0.0"
        return snap

    svc._restore_latest_snapshot = restore

    result = await svc.rollback_app(app.id)

    assert result.previous_version == "2.0.0"
    assert result.restored_version == "1.0.0"
    assert "2.0.0" in result.message and "1.0.0" in result.message
    assert result.install.installed_version == "1.0.0"


# --------------------------------------------------------------------------- #
# capture_install_resources
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_capture_collects_kb_flow_agent(env, monkeypatch) -> None:  # noqa: ANN001
    flow_repo_stub = SimpleNamespace(get_version=AsyncMock(return_value=SimpleNamespace(graph_json={"nodes": [1]})))
    monkeypatch.setattr(res_mod, "FlowService", lambda db, ctx: SimpleNamespace(repo=flow_repo_stub))
    install = _install_with_all_resources()
    env.db.get = AsyncMock(
        side_effect=[
            SimpleNamespace(name="库", description="kd"),
            SimpleNamespace(id=install.flow_id, name="流", description="fd", current_version=2),
            SimpleNamespace(name="助手", description="ad", system_prompt="提示"),
        ]
    )

    out = await res_mod.capture_install_resources(env.db, env.ctx, install)

    assert out["knowledge_base"] == {"name": "库", "description": "kd"}
    assert out["flow"]["graph_json"] == {"nodes": [1]}
    assert out["agent"]["system_prompt"] == "提示"


@pytest.mark.asyncio
async def test_capture_skips_unpublished_flow_version(env, monkeypatch) -> None:  # noqa: ANN001
    """``current_version == 0`` 表示从未发布，去查版本行只会拿到 None。"""

    def get_version(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("未发布流程不应查询版本行")

    monkeypatch.setattr(res_mod, "FlowService", lambda db, ctx: SimpleNamespace(repo=SimpleNamespace(get_version=get_version)))
    install = fake_install(flow_id=uuid4())
    env.db.get = AsyncMock(return_value=SimpleNamespace(id=install.flow_id, name="流", description=None, current_version=0))

    out = await res_mod.capture_install_resources(env.db, env.ctx, install)
    assert isinstance(out["flow"]["graph_json"], dict), "无历史版本时回落模板画布"


@pytest.mark.asyncio
async def test_capture_skips_deleted_entities(env) -> None:  # noqa: ANN001
    install = _install_with_all_resources()
    env.db.get = AsyncMock(return_value=None)

    out = await res_mod.capture_install_resources(env.db, env.ctx, install)

    assert out == {}


@pytest.mark.asyncio
async def test_capture_empty_install(env) -> None:  # noqa: ANN001
    out = await res_mod.capture_install_resources(env.db, env.ctx, fake_install())

    assert out == {}
    env.db.get.assert_not_called()


# --------------------------------------------------------------------------- #
# apply_resources_to_install
# --------------------------------------------------------------------------- #


class _SpyServices:
    def __init__(self) -> None:
        self.kb: list = []
        self.flow: list = []
        self.graph: list = []
        self.agent: list = []

    async def update_kb(self, kb_id, body):  # noqa: ANN001
        self.kb.append((kb_id, body))

    async def update_flow(self, flow_id, body):  # noqa: ANN001
        self.flow.append((flow_id, body))

    async def save_graph(self, flow_id, body):  # noqa: ANN001
        self.graph.append((flow_id, body))

    async def update_agent(self, agent_id, body):  # noqa: ANN001
        self.agent.append((agent_id, body))


@pytest.fixture
def spy(monkeypatch):  # noqa: ANN001
    spy = _SpyServices()
    monkeypatch.setattr(res_mod, "KnowledgeBaseService", lambda db, ctx: spy)
    monkeypatch.setattr(res_mod, "FlowService", lambda db, ctx: spy)
    monkeypatch.setattr(res_mod, "AgentService", lambda db, ctx: spy)
    return spy


@pytest.mark.asyncio
async def test_apply_writes_all_resources(env, spy) -> None:  # noqa: ANN001
    install = _install_with_all_resources()
    resources = {
        "knowledge_base": {"name": "库", "description": "kd"},
        "flow": {"name": "流", "description": "fd", "graph_json": {"nodes": [1], "edges": []}},
        "agent": {"name": "助手", "description": "ad", "system_prompt": "提示"},
    }

    await res_mod.apply_resources_to_install(env.db, env.ctx, install, resources, remark="市场回滚 v1")

    assert spy.kb[0][0] == install.kb_id
    assert spy.flow[0][1].name == "流"
    assert spy.graph[0][1].graph_json == {"nodes": [1], "edges": []}
    assert spy.graph[0][1].remark == "市场回滚 v1"
    assert spy.agent[0][1].system_prompt == "提示"


@pytest.mark.asyncio
async def test_apply_string_graph_falls_back_to_template(env, spy) -> None:  # noqa: ANN001
    """manifest 由发布方上传：``graph_json: "abc"`` 直接进 FlowSaveGraph 会 500。"""
    install = fake_install(flow_id=uuid4())

    await res_mod.apply_resources_to_install(env.db, env.ctx, install, {"flow": {"graph_json": "abc"}})

    assert isinstance(spy.graph[0][1].graph_json, dict)


@pytest.mark.asyncio
async def test_apply_empty_graph_falls_back_to_template(env, spy) -> None:  # noqa: ANN001
    install = fake_install(flow_id=uuid4())

    await res_mod.apply_resources_to_install(env.db, env.ctx, install, {"flow": {"graph_json": {}}})

    assert isinstance(spy.graph[0][1].graph_json, dict)


@pytest.mark.asyncio
async def test_apply_ignores_non_dict_specs(env, spy) -> None:  # noqa: ANN001
    """``{"agent": true}`` 之类此前 ``.get`` 会 AttributeError → 500。"""
    install = _install_with_all_resources()

    await res_mod.apply_resources_to_install(env.db, env.ctx, install, {"knowledge_base": True, "flow": [], "agent": "str"})

    assert (spy.kb, spy.flow, spy.graph, spy.agent) == ([], [], [], [])


@pytest.mark.asyncio
async def test_apply_skips_resources_not_installed(env, spy) -> None:  # noqa: ANN001
    await res_mod.apply_resources_to_install(
        env.db,
        env.ctx,
        fake_install(),
        {
            "knowledge_base": {"name": "库"},
            "flow": {"graph_json": {"nodes": []}},
            "agent": {"name": "助手"},
        },
    )

    assert (spy.kb, spy.flow, spy.graph, spy.agent) == ([], [], [], [])


@pytest.mark.asyncio
async def test_apply_non_dict_resources_is_noop(env, spy) -> None:  # noqa: ANN001
    await res_mod.apply_resources_to_install(env.db, env.ctx, _install_with_all_resources(), "bad")  # type: ignore[arg-type]

    assert (spy.kb, spy.flow, spy.graph, spy.agent) == ([], [], [], [])


@pytest.mark.asyncio
async def test_rollback_uses_market_status_message(env, monkeypatch) -> None:  # noqa: ANN001
    """回滚不改应用状态：已归档应用仍能回滚到旧资源。"""
    install = fake_install(installed_version="2.0.0")
    app = SimpleNamespace(id=uuid4(), name="报表助手", version="2.0.0", status=MarketplaceAppStatus.ARCHIVED.value)
    svc = service(env)
    svc._get_install_for_upgrade = AsyncMock(return_value=(install, app))
    svc._restore_latest_snapshot = AsyncMock(return_value=fake_snapshot(version="1.0.0"))

    result = await svc.rollback_app(app.id)

    assert result.restored_version == "1.0.0"
    assert app.status == MarketplaceAppStatus.ARCHIVED.value
