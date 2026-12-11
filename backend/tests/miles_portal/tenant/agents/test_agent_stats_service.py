"""智能体统计：日桶聚合与脏行容错。

统计接口的故障都是静默的：日桶键类型不对会 500，窗口边界算错会让「最近 7 天」
串到前一天，session 分母为 0 会让平均轮次变成 inf。故逐条锁定。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import ForbiddenError, NotFoundError
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.services.stats import (
    ALLOWED_DAYS,
    AgentStatsService,
    _day_key,
    _grouped_counts,
    _normalize_days,
)

TENANT = uuid4()
AGENT_ID = uuid4()


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


class _Row:
    """模拟 SQLAlchemy Row：既有 ``.day`` 也有下标访问。"""

    def __init__(self, day: object, count: object) -> None:
        self.day = day
        self._count = count

    def __getitem__(self, idx: int) -> object:
        return self.day if idx == 0 else self._count


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_service(*, agent=None, scalars=None, day_rows=None) -> SimpleNamespace:
    db = AsyncMock()
    db.scalar = AsyncMock(side_effect=scalars or [0, 0, 0])
    db.execute = AsyncMock(side_effect=[_Rows(rows) for rows in (day_rows or [[], [], []])])
    svc = AgentStatsService(db, make_ctx())
    svc._repo = SimpleNamespace(
        get_detail=AsyncMock(return_value=agent or SimpleNamespace(id=AGENT_ID, tenant_id=TENANT, deleted_at=None)),
    )
    return SimpleNamespace(svc=svc, db=db)


# ── 纯函数 ────────────────────────────────────────────────────


def test_normalize_days_keeps_presets_and_clamps_out_of_range() -> None:
    for preset in ALLOWED_DAYS:
        assert _normalize_days(preset) == preset
    assert _normalize_days(0) == 7
    assert _normalize_days(-30) == 7
    assert _normalize_days(1000) == 90


def test_day_key_accepts_date_str_and_none() -> None:
    assert _day_key(date(2026, 5, 25)) == "2026-05-25"
    assert _day_key("2026-05-25") == "2026-05-25"
    assert _day_key("2026-05-25T00:00:00") == "2026-05-25"
    assert _day_key("") is None
    assert _day_key(None) is None
    assert _day_key(123) is None


def test_grouped_counts_skips_dirty_rows_and_sums_duplicates() -> None:
    rows = [
        _Row(date(2026, 5, 25), 2),
        _Row("2026-05-25", "3"),
        _Row(None, 9),
        (date(2026, 5, 26), 1),
    ]
    assert _grouped_counts(rows) == {"2026-05-25": 5, "2026-05-26": 1}


def test_window_bounds_is_half_open_utc() -> None:
    labels, start, end = make_service().svc._window_bounds(3)
    assert len(labels) == 3
    assert start.tzinfo is UTC
    assert end - start == timedelta(days=3)
    assert start.date().isoformat() == labels[0]
    assert (end - timedelta(days=1)).date().isoformat() == labels[-1]


# ── 鉴权 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_overview_rejects_missing_agent() -> None:
    holder = make_service(agent=None)
    holder.svc._repo.get_detail = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await holder.svc.overview(AGENT_ID, days=7)


@pytest.mark.asyncio
async def test_overview_rejects_soft_deleted_and_foreign_tenant() -> None:
    holder = make_service(agent=SimpleNamespace(id=AGENT_ID, tenant_id=TENANT, deleted_at=datetime.now(UTC)))
    with pytest.raises(NotFoundError):
        await holder.svc.overview(AGENT_ID, days=7)

    holder = make_service(agent=SimpleNamespace(id=AGENT_ID, tenant_id=uuid4(), deleted_at=None))
    with pytest.raises(ForbiddenError):
        await holder.svc.overview(AGENT_ID, days=7)


# ── 聚合 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_overview_builds_series_and_avg_rounds() -> None:
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    holder = make_service(
        scalars=[10, 4, 2],
        day_rows=[
            [_Row(today, 6), _Row(yesterday, 4)],
            [_Row(today, 3), _Row(yesterday, 1)],
            [_Row(today, 2), _Row(yesterday, 1)],
        ],
    )

    out = await holder.svc.overview(AGENT_ID, days=7)

    assert out.days == 7
    assert out.messages_total == 10
    assert out.sessions_total == 4
    assert out.active_users_total == 2
    assert out.avg_rounds_total == 2.5
    assert [p.date for p in out.messages_by_day][-2:] == [yesterday.isoformat(), today.isoformat()]
    assert out.messages_by_day[-1].value == 6.0
    assert out.sessions_by_day[-1].value == 3.0
    assert out.active_users_by_day[-1].value == 2.0
    assert out.avg_rounds_by_day[-1].value == 2.0


@pytest.mark.asyncio
async def test_overview_zero_sessions_does_not_divide() -> None:
    holder = make_service(scalars=[0, 0, 0], day_rows=[[], [], []])
    out = await holder.svc.overview(AGENT_ID, days=3)
    assert out.avg_rounds_total == 0.0
    assert all(p.value == 0 for p in out.avg_rounds_by_day)
    # 窗口外日期不出现
    assert len(out.messages_by_day) == 3


@pytest.mark.asyncio
async def test_overview_survives_string_day_and_none_scalar() -> None:
    """回归：驱动把日桶回成字符串时 ``row.day.isoformat()`` 曾 AttributeError。"""
    today = datetime.now(UTC).date()
    holder = make_service(
        scalars=[None, None, None],
        day_rows=[[_Row(today.isoformat(), 5)], [], []],
    )

    out = await holder.svc.overview(AGENT_ID, days=3)

    assert out.messages_total == 0
    # 字符串日桶被正确归类到当天，而不是抛 AttributeError
    assert out.messages_by_day[-1].value == 5.0
    assert out.messages_by_day[-2].value == 0


@pytest.mark.asyncio
async def test_overview_normalizes_days_and_filters_tenant() -> None:
    holder = make_service()
    out = await holder.svc.overview(AGENT_ID, days=1000)
    assert out.days == 90

    stmt = holder.db.scalar.await_args_list[0].args[0]
    compiled = stmt.compile()
    # 总量查询带租户与时间窗过滤
    assert TENANT in compiled.params.values()
    assert AGENT_ID in compiled.params.values()
    assert len([v for v in compiled.params.values() if isinstance(v, datetime)]) == 2


@pytest.mark.asyncio
async def test_overview_filters_conversation_and_actor() -> None:
    """会话数只看有 conversation_id 的行，活跃用户数只看有 actor_user_id 的行。"""
    holder = make_service()
    await holder.svc.overview(AGENT_ID, days=7)

    session_stmt = holder.db.scalar.await_args_list[1].args[0]
    session_sql = str(session_stmt.compile(compile_kwargs={"literal_binds": False}))
    assert "DISTINCT" in session_sql.upper()
    assert "conversation_id" in session_sql

    user_stmt = holder.db.scalar.await_args_list[2].args[0]
    user_sql = str(user_stmt.compile())
    assert "actor_user_id" in user_sql


def test_stats_service_builds_filters_without_error() -> None:
    """服务可实例化（BaseService 需要 ctx）且窗口命中当天。"""
    holder = make_service()
    labels, start, end = holder.svc._window_bounds(7)
    assert len(labels) == 7
    assert start < end
