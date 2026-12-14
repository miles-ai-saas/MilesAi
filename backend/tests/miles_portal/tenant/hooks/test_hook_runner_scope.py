"""``HookRunner`` 门面与市场安装 App scope 解析。

``HookRunner.run_resource`` 的顺序是**契约**：``before`` / ``error`` 阶段先跑 APP
再跑资源，``after`` 阶段反过来 —— 顺序反了会让「应用级改写」在资源级钩子之后
才生效，等于改写被丢弃（或反过来覆盖资源级结论）。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from miles_core.models.hook.models import HookScope, HookTrigger
from miles_core.models.marketplace.models import AppInstall
from miles_portal.tenant.hooks.services import app_scope
from miles_portal.tenant.hooks.services import runner as runner_mod
from miles_portal.tenant.hooks.services.result import HookRunResult


def _stub_executor(monkeypatch, calls: list[tuple[HookScope, UUID | None, dict]]):  # noqa: ANN001
    """把 HookExecutor.run 换成记录器：每次调用把 payload 加一层标记。"""

    async def _run(self, *, trigger, scope, target_id, payload):  # noqa: ANN001
        calls.append((scope, target_id, dict(payload)))
        marker = f"{scope.value}"
        return HookRunResult(results=[{"hook": marker, "status": "ok"}], payload={**payload, "marks": [*payload.get("marks", []), marker]})

    monkeypatch.setattr(runner_mod.HookExecutor, "run", _run, raising=True)


async def test_runner_delegates_single_run(monkeypatch):
    calls: list = []
    _stub_executor(monkeypatch, calls)
    runner = runner_mod.HookRunner(SimpleNamespace(), uuid4())
    target = uuid4()

    out = await runner.run(HookTrigger.BEFORE_CALL, HookScope.AGENT, target, {"q": 1})

    assert calls == [(HookScope.AGENT, target, {"q": 1})]
    assert out.payload == {"q": 1, "marks": ["agent"]}


async def test_run_resource_before_runs_app_then_resource(monkeypatch):
    calls: list = []
    _stub_executor(monkeypatch, calls)
    runner = runner_mod.HookRunner(SimpleNamespace(), uuid4())
    agent_id, app_id = uuid4(), uuid4()

    out = await runner.run_resource(HookTrigger.BEFORE_CALL, HookScope.AGENT, agent_id, {}, app_id=app_id, phase="before")

    assert [c[0] for c in calls] == [HookScope.APP, HookScope.AGENT]
    assert [c[1] for c in calls] == [app_id, agent_id]
    assert out.payload["marks"] == ["app", "agent"]
    assert [r["hook"] for r in out.results] == ["app", "agent"]


async def test_run_resource_after_runs_resource_then_app(monkeypatch):
    calls: list = []
    _stub_executor(monkeypatch, calls)
    runner = runner_mod.HookRunner(SimpleNamespace(), uuid4())
    agent_id, app_id = uuid4(), uuid4()

    out = await runner.run_resource(HookTrigger.AFTER_CALL, HookScope.AGENT, agent_id, {}, app_id=app_id, phase="after")

    assert [c[0] for c in calls] == [HookScope.AGENT, HookScope.APP]
    assert out.payload["marks"] == ["agent", "app"]


async def test_run_resource_error_phase_behaves_like_before(monkeypatch):
    calls: list = []
    _stub_executor(monkeypatch, calls)
    runner = runner_mod.HookRunner(SimpleNamespace(), uuid4())

    await runner.run_resource(HookTrigger.ON_ERROR, HookScope.FLOW, uuid4(), {}, app_id=uuid4(), phase="error")

    assert [c[0] for c in calls] == [HookScope.APP, HookScope.FLOW]


async def test_run_resource_without_app_id_skips_app_scope(monkeypatch):
    calls: list = []
    _stub_executor(monkeypatch, calls)
    runner = runner_mod.HookRunner(SimpleNamespace(), uuid4())
    agent_id = uuid4()

    out = await runner.run_resource(HookTrigger.BEFORE_CALL, HookScope.AGENT, agent_id, {})

    assert [c[0] for c in calls] == [HookScope.AGENT]
    assert out.payload["marks"] == ["agent"]


async def test_run_resource_app_id_without_app_scope_still_wraps(monkeypatch):
    """APP 钩子缺省时只是空跑一次；资源级结果不得丢。"""
    calls: list = []
    _stub_executor(monkeypatch, calls)
    runner = runner_mod.HookRunner(SimpleNamespace(), uuid4())

    out = await runner.run_resource(HookTrigger.AFTER_CALL, HookScope.AGENT, uuid4(), {}, app_id=uuid4())

    assert out.results


# --------------------------------------------------------------------------- #
# resolve_install_app_id
# --------------------------------------------------------------------------- #


class _ScalarDB:
    def __init__(self, value) -> None:  # noqa: ANN001
        self.value = value
        self.stmts: list = []

    async def scalar(self, stmt):  # noqa: ANN001
        self.stmts.append(stmt)
        return self.value


async def test_resolve_install_returns_none_without_any_resource():
    db = _ScalarDB(uuid4())

    assert await app_scope.resolve_install_app_id(db, uuid4()) is None
    assert db.stmts == []


async def test_resolve_install_prefers_agent_id():
    app_id = uuid4()
    db = _ScalarDB(app_id)
    agent_id, flow_id = uuid4(), uuid4()

    assert await app_scope.resolve_install_app_id(db, uuid4(), agent_id=agent_id, flow_id=flow_id) == app_id

    where = str(db.stmts[0])
    assert "agent_id" in where
    assert "flow_id" not in where.replace("agent_id", "")


async def test_resolve_install_uses_flow_id_when_no_agent():
    app_id = uuid4()
    db = _ScalarDB(app_id)

    assert await app_scope.resolve_install_app_id(db, uuid4(), flow_id=uuid4()) == app_id

    where = str(db.stmts[0])
    assert "flow_id" in where


async def test_resolve_install_always_scopes_by_tenant():
    tenant, app_id = uuid4(), uuid4()
    db = _ScalarDB(app_id)

    await app_scope.resolve_install_app_id(db, tenant, agent_id=uuid4())

    assert tenant in db.stmts[0].compile().params.values()


@pytest.mark.parametrize("value", [None])
async def test_resolve_install_none_result_passes_through(value):
    db = _ScalarDB(value)

    assert await app_scope.resolve_install_app_id(db, uuid4(), agent_id=uuid4()) is None


def test_app_install_model_exposes_ids_used_by_resolver():
    """取名写进 SQL，改名后此处先红（而非线上静默变成「永远非市场安装」）。"""
    assert hasattr(AppInstall, "app_id")
    assert hasattr(AppInstall, "agent_id")
    assert hasattr(AppInstall, "flow_id")
