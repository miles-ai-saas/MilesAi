"""Agent SLA 聚合报告（``monitor/services/agent_sla.py``）。

覆盖：
- ``normalize_sla_days`` 的边界（预设值、下界回退 7、上界截断 30）
- ``percentile`` 插值与 q 越界夹取
- ``build_metrics`` 的 None / 0 兜底
- ``_base_filters`` 租户过滤与 agent 过滤
- ``report`` 汇总、按路由 / 按智能体 / 按日聚合，及传 agent_id 时不返回 by_agent
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_core.tenant import TenantContext
from miles_portal.tenant.monitor.services.agent_sla import (
    ALLOWED_DAYS,
    AgentSlaService,
    build_metrics,
    normalize_sla_days,
    percentile,
    success_rate,
)

TENANT = uuid4()


class _Result:
    def __init__(self, *, one=None, rows=None):
        self._one = one
        self._rows = list(rows or [])

    def one(self):
        return self._one

    def all(self):
        return list(self._rows)


class _DB:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def execute(self, stmt):
        self.calls.append(stmt)
        return self.results.pop(0)


def _ctx(*, is_superuser=False):
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def _metric_row(**over):
    data = {
        "call_count": 4,
        "success_count": 3,
        "failed_count": 1,
        "blocked_count": 0,
        "latency_avg": 120.5,
        "latency_p50": 100.0,
        "latency_p95": 300.2,
        "tokens_avg": 50.25,
        "total_tokens": 201,
    }
    data.update(over)
    return SimpleNamespace(**data)


# ------------------------------------------------------------- 纯函数边界


def test_normalize_sla_days_presets_and_bounds():
    for d in ALLOWED_DAYS:
        assert normalize_sla_days(d) == d
    assert normalize_sla_days(1) == 7
    assert normalize_sla_days(6) == 7
    assert normalize_sla_days(8) == 8
    assert normalize_sla_days(30) == 30
    assert normalize_sla_days(31) == 30
    assert normalize_sla_days(100) == 30


def test_success_rate_and_percentile_edges():
    assert success_rate(0, 0) == 0.0
    assert success_rate(0, -1) == 0.0
    assert success_rate(2, 3) == 66.67
    assert percentile([], 0.5) == 0.0
    assert percentile([5], 0.0) == 5.0
    assert percentile([10, 20], 0.25) == 12.5
    # q 越界被夹到 [0, 1]
    assert percentile([10, 20, 30], -1.0) == 10.0
    assert percentile([10, 20, 30], 2.0) == 30.0


def test_build_metrics_none_values_fall_back():
    m = build_metrics(
        call_count=0,
        success_count=0,
        failed_count=0,
        blocked_count=0,
        latency_avg_ms=None,  # type: ignore[arg-type]
        latency_p50_ms=None,  # type: ignore[arg-type]
        latency_p95_ms=None,  # type: ignore[arg-type]
        tokens_per_call_avg=None,  # type: ignore[arg-type]
        total_tokens=None,  # type: ignore[arg-type]
    )

    assert m.success_rate == 0.0
    assert m.latency_avg_ms == 0.0 and m.latency_p50_ms == 0.0 and m.latency_p95_ms == 0.0
    assert m.tokens_per_call_avg == 0.0 and m.total_tokens == 0


# ------------------------------------------------------------- 过滤与转换


def test_window_start_and_filters(monkeypatch):
    fixed = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "miles_portal.tenant.monitor.services.agent_sla.datetime",
        SimpleNamespace(now=lambda _tz: fixed),
    )
    svc = AgentSlaService(SimpleNamespace(), _ctx())

    assert svc._window_start(7) == fixed - timedelta(days=6)
    assert svc._window_start(1) == fixed

    filters = svc._base_filters(7, None)
    assert len(filters) == 2, "租户过滤 + 时间窗口"
    agent_id = uuid4()
    assert len(svc._base_filters(7, agent_id)) == 3


def test_base_filters_skip_tenant_filter_for_superuser():
    svc = AgentSlaService(SimpleNamespace(), _ctx(is_superuser=True))

    filters = svc._base_filters(7, None)

    assert len(filters) == 1, "超管 tenant_filters 返回空，仅剩时间窗口"


def test_row_to_metrics_handles_none_percentiles_and_zero_fields():
    m = AgentSlaService._row_to_metrics(_metric_row(latency_p50=None, latency_p95=None, call_count=None))

    assert m.call_count == 0
    assert m.latency_p50_ms == 0.0 and m.latency_p95_ms == 0.0
    # call_count 为 0 时成功率兜底 0，不除零
    assert m.success_rate == 0.0
    assert m.latency_avg_ms == 120.5
    assert m.total_tokens == 201


# ---------------------------------------------------------------- report


@pytest.mark.asyncio
async def test_report_aggregates_overview_route_agent_and_day():
    agent_id = uuid4()
    day = date(2026, 12, 16)
    db = _DB(
        [
            _Result(one=_metric_row()),
            _Result(
                rows=[
                    _metric_row(route="rag"),
                    _metric_row(route=None, call_count=1, success_count=0, failed_count=1),
                ]
            ),
            _Result(
                rows=[
                    SimpleNamespace(agent_id=agent_id, agent_name="客服助手", **_metric_row().__dict__),
                    SimpleNamespace(agent_id=uuid4(), agent_name=None, **_metric_row().__dict__),
                ]
            ),
            _Result(
                rows=[
                    SimpleNamespace(day=day, call_count=3, success_count=2, latency_avg=88.888),
                    SimpleNamespace(day="2026-12-15", call_count=1, success_count=1, latency_avg=None),
                ]
            ),
        ]
    )
    svc = AgentSlaService(db, _ctx())

    report = await svc.report(days=7)

    assert report.days == 7 and report.agent_id is None
    assert report.overview.call_count == 4 and report.overview.success_rate == 75.0
    assert [r.route for r in report.by_route] == ["rag", "unknown"]
    assert report.by_route[1].call_count == 1
    assert [a.agent_name for a in report.by_agent] == ["客服助手", None]
    assert report.by_agent[0].agent_id == agent_id
    assert [d.date for d in report.by_day] == ["2026-12-16", "2026-12-15"]
    assert report.by_day[0].success_rate == 66.67
    assert report.by_day[0].latency_avg_ms == 88.89
    assert report.by_day[1].latency_avg_ms == 0.0
    assert len(db.calls) == 4

    # 首条为总览：应带租户过滤
    assert "agt_agent_chat_calls.tenant_id =" in str(db.calls[0])
    # 按智能体聚合限定 Top N
    assert "LIMIT" in str(db.calls[2]).upper()


@pytest.mark.asyncio
async def test_report_with_agent_id_skips_by_agent_query():
    target = uuid4()
    db = _DB(
        [
            _Result(one=_metric_row()),
            _Result(rows=[]),
            _Result(rows=[]),
        ]
    )
    svc = AgentSlaService(db, _ctx())

    report = await svc.report(days=45, agent_id=target)

    assert report.days == 30, "45 天截断到 30"
    assert report.agent_id == target
    assert report.by_agent == []
    assert report.by_route == [] and report.by_day == []
    assert len(db.calls) == 3, "传 agent_id 时不查 by_agent"
    stmts = " ".join(str(c) for c in db.calls)
    assert "agt_agent_chat_calls.agent_id =" in stmts


@pytest.mark.asyncio
async def test_report_superuser_does_not_filter_tenant():
    db = _DB(
        [
            _Result(one=_metric_row()),
            _Result(rows=[]),
            _Result(rows=[]),
            _Result(rows=[]),
        ]
    )
    svc = AgentSlaService(db, _ctx(is_superuser=True))

    report = await svc.report(days=3)

    assert report.days == 3
    assert "agt_agent_chat_calls.tenant_id =" not in str(db.calls[0])


@pytest.mark.asyncio
async def test_report_days_out_of_range_falls_back_to_default():
    db = _DB(
        [
            _Result(one=_metric_row()),
            _Result(rows=[]),
            _Result(rows=[]),
            _Result(rows=[]),
        ]
    )
    svc = AgentSlaService(db, _ctx())

    report = await svc.report(days=2)

    assert report.days == 7
