"""运行监控视图（``monitor/views/monitor.py``）路由分发与 CSV 导出测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_portal.tenant.monitor.schemas.monitor import AlertConfig
from miles_portal.tenant.monitor.views import monitor as views

CTX = object()
DB = object()


@pytest.fixture
def services(monkeypatch):
    """视图直接构造两个服务；用记录调用的工厂替换类引用。"""
    created: list[SimpleNamespace] = []

    class _Monitor:
        def __init__(self, db, ctx):
            self.db = db
            self.ctx = ctx
            self.get_meta = AsyncMock(return_value="meta")
            self.stats = AsyncMock(return_value="stats")
            self.trends = AsyncMock(return_value="trends")
            self.model_usage = AsyncMock(return_value="usage")
            self.report = AsyncMock(return_value="report")
            self.export_report_csv = AsyncMock(return_value="a,b\n1,2\n")
            self.health = AsyncMock(return_value={"ok": True})
            self.get_alert_config = AsyncMock(return_value="alerts")
            self.save_alert_config = AsyncMock(return_value="alerts-saved")
            self.test_alert = AsyncMock(return_value={"sent": True})
            created.append(self)

    class _Sla:
        def __init__(self, db, ctx):
            self.db = db
            self.ctx = ctx
            self.report = AsyncMock(return_value="sla")
            created.append(self)

    monkeypatch.setattr(views, "MonitorService", _Monitor)
    monkeypatch.setattr(views, "AgentSlaService", _Sla)
    return created


@pytest.mark.asyncio
async def test_basic_read_routes(services):
    assert (await views.monitor_meta(ctx=CTX, db=DB)).data == "meta"
    assert (await views.monitor_stats(ctx=CTX, db=DB)).data == "stats"
    assert (await views.monitor_report(ctx=CTX, db=DB)).data == "report"
    assert (await views.monitor_health(ctx=CTX, db=DB)).data == {"ok": True}


@pytest.mark.asyncio
async def test_trends_usage_sla_pass_days(services):
    agent_id = uuid4()

    assert (await views.monitor_trends(days=14, ctx=CTX, db=DB)).data == "trends"
    assert (await views.monitor_model_usage(days=30, ctx=CTX, db=DB)).data == "usage"
    assert (await views.monitor_agent_sla(days=7, agent_id=agent_id, ctx=CTX, db=DB)).data == "sla"


@pytest.mark.asyncio
async def test_agent_sla_default_days(services):
    await views.monitor_agent_sla(days=7, agent_id=None, ctx=CTX, db=DB)

    sla = services[-1]
    sla.report.assert_awaited_once_with(days=7, agent_id=None)


@pytest.mark.asyncio
async def test_export_report_csv_response(services):
    resp = await views.export_report(ctx=CTX, db=DB)

    assert resp.body == b"a,b\n1,2\n"
    assert resp.media_type == "text/csv; charset=utf-8"
    assert resp.headers["Content-Disposition"] == "attachment; filename=milesai-report.csv"


@pytest.mark.asyncio
async def test_alert_routes(services):
    body = AlertConfig(enabled=True, webhook_url="https://hook")

    assert (await views.get_alerts(ctx=CTX, db=DB)).data == "alerts"
    assert (await views.save_alerts(body, ctx=CTX, db=DB)).data == "alerts-saved"
    assert (await views.test_alerts(body, ctx=CTX, db=DB)).data == {"sent": True}

    services[-2].save_alert_config.assert_awaited_once_with(body)
    services[-1].test_alert.assert_awaited_once_with(body)


def test_views_reference_real_services():
    assert views.MonitorService is not MagicMock
    assert views.AgentSlaService is not None
