"""监控报表：聚合口径、时间窗边界、租户隔离与 CSV 导出。

重点回归两处时间窗缺陷——``days=1`` 用「当前时刻」当起点会让当天数据全部丢失，
多天时最早那一天也只是残柱。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_core.tenant import TenantContext
from miles_portal.tenant.monitor.services.monitor.report import (
    MonitorReportMixin,
    _range_start,
)

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def result(rows: list[tuple]) -> SimpleNamespace:
    return SimpleNamespace(all=lambda: rows)


@pytest.fixture
def env():
    db = AsyncMock()
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env, ctx: TenantContext | None = None) -> MonitorReportMixin:
    return MonitorReportMixin(env.db, ctx or env.ctx)


# ── 时间窗 ────────────────────────────────────────────────────


def test_range_start_aligns_to_midnight() -> None:
    start = _range_start(1)

    assert start.tzinfo is not None
    assert (start.hour, start.minute, start.second, start.microsecond) == (0, 0, 0, 0)
    assert start.date() == datetime.now(UTC).date()


def test_range_start_spans_full_days() -> None:
    start = _range_start(7)

    # 7 天 = 今天 + 前 6 天，起点必须是第 7 天零点而非「6 天前的此刻」
    assert start.date() == datetime.now(UTC).date() - timedelta(days=6)
    assert (start.hour, start.minute) == (0, 0)


def test_range_start_single_day_includes_whole_day() -> None:
    # 关键回归：days=1 此前 start=now，当天更早的任务/拦截全被过滤
    assert _range_start(1) < datetime.now(UTC)


# ── get_meta ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_needs_no_db(env) -> None:
    out = await service(env).get_meta()

    assert isinstance(out, object)
    env.db.execute.assert_not_awaited()
    env.db.scalar.assert_not_awaited()


# ── report ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_report_aggregates_counts(env) -> None:
    env.db.scalar = AsyncMock(side_effect=[3, 10, 2, 4, 5, 6, 7, 1, 2, 3])
    env.db.execute = AsyncMock(
        side_effect=[
            result([("ready", 8), ("failed", 2)]),
            result([("pending", 1), ("running", 2), ("success", 3), ("failed", 4), ("cancelled", 5)]),
        ]
    )

    report = await service(env).report()

    assert report.stats.knowledge_bases == 3
    assert report.stats.documents == 10
    assert report.stats.agents == 2
    assert report.stats.flows == 4
    assert report.stats.intercept_logs_today == 5
    assert report.stats.pending_documents == 6
    assert report.stats.image_documents == 1
    assert report.stats.audio_documents == 2
    assert report.stats.video_documents == 3
    assert report.marketplace_installs == 7
    assert report.documents_by_status == {"ready": 8, "failed": 2}
    assert report.tasks.total == 15
    assert report.tasks.cancelled == 5


@pytest.mark.asyncio
async def test_report_zero_fills_nulls(env) -> None:
    # 空租户：所有 count 返回 None，接口不能崩也不能返回 null
    env.db.scalar = AsyncMock(side_effect=[None] * 10)
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    report = await service(env).report()

    assert report.stats.knowledge_bases == 0
    assert report.stats.documents == 0
    assert report.marketplace_installs == 0
    assert report.documents_by_status == {}
    assert report.tasks.total == 0


@pytest.mark.asyncio
async def test_report_task_summary_reads_enum_values(env) -> None:
    from miles_core.models.task.task_record import TaskStatus

    env.db.scalar = AsyncMock(side_effect=[0] * 10)
    env.db.execute = AsyncMock(
        side_effect=[
            result([]),
            result([(TaskStatus.SUCCESS, 2), (TaskStatus.FAILED, 1)]),
        ]
    )

    report = await service(env).report()

    assert report.tasks.success == 2
    assert report.tasks.failed == 1
    assert report.tasks.pending == 0


@pytest.mark.asyncio
async def test_stats_delegates_to_report(env) -> None:
    env.db.scalar = AsyncMock(side_effect=[1] * 10)
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    stats = await service(env).stats()

    assert stats.knowledge_bases == 1


@pytest.mark.asyncio
async def test_report_filters_by_tenant(env) -> None:
    env.db.scalar = AsyncMock(side_effect=[0] * 10)
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    await service(env).report()

    for call in env.db.scalar.await_args_list:
        sql = str(call.args[0])
        assert "tenant_id" in sql


# ── CSV 导出 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_export_csv_contains_all_sections(env) -> None:
    env.db.scalar = AsyncMock(side_effect=[3, 10, 1, 2, 3, 2, 4, 5, 6, 7])  # kbs/docs/agents/flows/logs/pending/installs/图/音/视
    env.db.execute = AsyncMock(
        side_effect=[
            result([("ready", 8)]),
            result([("success", 2), ("failed", 1)]),
        ]
    )

    text = await service(env).export_report_csv()
    rows = [line for line in text.splitlines() if line]

    assert rows[0] == "指标,数值"
    assert "知识库,3" in rows
    assert "应用安装数,4" in rows
    assert "任务状态,数量" in rows
    assert "success,2" in rows
    assert "文档状态,数量" in rows
    assert "ready,8" in rows


@pytest.mark.asyncio
async def test_export_csv_escapes_commas(env) -> None:
    env.db.scalar = AsyncMock(side_effect=[0] * 10)
    env.db.execute = AsyncMock(side_effect=[result([("a,b", 1)]), result([])])

    text = await service(env).export_report_csv()

    assert '"a,b",1' in text


# ── health ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_delegates(env, monkeypatch) -> None:
    import miles_portal.tenant.monitor.services.monitor.report as mod

    monkeypatch.setattr(mod, "collect_health_status", AsyncMock(return_value={"db": "ok"}))

    assert await service(env).health() == {"db": "ok"}


# ── trends ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_trends_buckets_by_day_and_status(env) -> None:
    d1 = datetime(2026, 12, 1, tzinfo=UTC).date()
    d2 = datetime(2026, 12, 2, tzinfo=UTC).date()
    env.db.execute = AsyncMock(
        side_effect=[
            result(
                [
                    (d1, "success", 2),
                    (d1, "failed", 1),
                    (d2, "pending", 3),
                    (d2, "running", 1),
                    (d2, "success", 4),
                    (d2, "cancelled", 1),
                    (d2, "unknown_status", 1),
                ]
            ),
            result([(d1, 5)]),
        ]
    )

    trends = await service(env).trends(days=7)

    assert [p.date for p in trends.task_by_day] == ["2026-12-01", "2026-12-02"]
    first, second = trends.task_by_day
    assert (first.total, first.success, first.failed) == (3, 2, 1)
    assert (second.total, second.pending, second.running, second.success, second.cancelled) == (10, 3, 1, 4, 1)
    assert trends.intercept_by_day == [{"date": "2026-12-01", "count": 5}]


@pytest.mark.asyncio
async def test_trends_reads_enum_status(env) -> None:
    from miles_core.models.task.task_record import TaskStatus

    day = datetime(2026, 12, 3, tzinfo=UTC).date()
    env.db.execute = AsyncMock(side_effect=[result([(day, TaskStatus.SUCCESS, 2)]), result([])])

    trends = await service(env).trends()

    assert trends.task_by_day[0].success == 2


@pytest.mark.asyncio
async def test_trends_clamps_days(env) -> None:
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    await service(env).trends(days=999)

    stmt = env.db.execute.await_args_list[0].args[0]
    # 上限 30 天：起点必须落在 29 天前的零点
    start = next(p for p in stmt.compile().params.values() if isinstance(p, datetime))
    assert start.date() == datetime.now(UTC).date() - timedelta(days=29)


@pytest.mark.asyncio
async def test_trends_days_one_covers_today(env) -> None:
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    await service(env).trends(days=1)

    stmt = env.db.execute.await_args_list[0].args[0]
    start = next(p for p in stmt.compile().params.values() if isinstance(p, datetime))
    # 关键回归：days=1 的起点必须是今天 00:00，而不是「现在」
    assert start.date() == datetime.now(UTC).date()
    assert (start.hour, start.minute, start.second) == (0, 0, 0)


@pytest.mark.asyncio
async def test_trends_days_zero_clamped_to_one(env) -> None:
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    await service(env).trends(days=0)

    stmt = env.db.execute.await_args_list[0].args[0]
    start = next(p for p in stmt.compile().params.values() if isinstance(p, datetime))
    assert start.date() == datetime.now(UTC).date()


@pytest.mark.asyncio
async def test_trends_filters_tenant(env) -> None:
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    await service(env).trends()

    for call in env.db.execute.await_args_list:
        assert "tenant_id" in str(call.args[0])


@pytest.mark.asyncio
async def test_trends_empty(env) -> None:
    env.db.execute = AsyncMock(side_effect=[result([]), result([])])

    trends = await service(env).trends()

    assert trends.task_by_day == []
    assert trends.intercept_by_day == []


# ── model_usage ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_model_usage_aggregates(env) -> None:
    mid = uuid4()
    env.db.execute = AsyncMock(
        return_value=result(
            [
                (mid, "gpt-x", 3, 100, 50, 150),
                (None, None, 1, None, None, None),
            ]
        )
    )

    out = await service(env).model_usage(days=7)

    assert out.days == 7
    assert out.total_tokens == 150
    assert out.rows[0].model_name == "gpt-x"
    assert out.rows[0].call_count == 3
    second = out.rows[1]
    assert second.model_name == "未知模型"
    assert (second.call_count, second.total_tokens) == (1, 0)


@pytest.mark.asyncio
async def test_model_usage_days_one_covers_today(env) -> None:
    env.db.execute = AsyncMock(return_value=result([]))

    await service(env).model_usage(days=1)

    stmt = env.db.execute.await_args.args[0]
    start = next(p for p in stmt.compile().params.values() if isinstance(p, datetime))
    assert start.date() == datetime.now(UTC).date()
    assert (start.hour, start.minute) == (0, 0)


@pytest.mark.asyncio
async def test_model_usage_clamps_days(env) -> None:
    env.db.execute = AsyncMock(return_value=result([]))

    out = await service(env).model_usage(days=100)

    assert out.days == 30
    assert out.rows == []


@pytest.mark.asyncio
async def test_model_usage_filters_tenant(env) -> None:
    env.db.execute = AsyncMock(return_value=result([]))

    await service(env).model_usage()

    assert "tenant_id" in str(env.db.execute.await_args.args[0])
