"""定时任务 CRUD：Cron 失效、空白内容、下次执行时间的重算时机。

这些路径出错时用户看到的是「建任务 500」「只改文案却漏跑一次」「一条脏 Cron
把列表整页打挂」，都属静默故障，故逐条锁定。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.agent.schedule import AgentSchedule
from miles_core.models.agent.schedule_run import AgentScheduleRun, AgentScheduleRunStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.schedule import (
    AgentScheduleCreate,
    AgentScheduleOut,
    AgentScheduleUpdate,
)
from miles_portal.tenant.agents.services.schedule import AgentScheduleService

TENANT = uuid4()
AGENT_ID = uuid4()
NOW = datetime(2026, 5, 25, 7, 30, tzinfo=UTC)


class _Scalars:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Scalars:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_schedule(**kw) -> AgentSchedule:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "agent_id": AGENT_ID,
        "content": "每天汇总昨日订单",
        "cron": "0 8 * * *",
        "enabled": True,
        "last_run_at": None,
        "next_run_at": NOW,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return AgentSchedule(**{**defaults, **kw})


def make_service(*, schedule=None, total=0, rows=None) -> SimpleNamespace:
    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(return_value=schedule)
    db.scalar = AsyncMock(return_value=total)
    db.execute = AsyncMock(return_value=_Scalars(rows or []))

    async def _refresh(entity) -> None:
        # 真实 flush/refresh 会填上服务端默认值；mock 里补上，避免 schema 校验拿到 None。
        if getattr(entity, "id", None) is None:
            entity.id = uuid4()
        if getattr(entity, "created_at", None) is None:
            entity.created_at = NOW
        if getattr(entity, "updated_at", None) is None:
            entity.updated_at = NOW

    db.refresh = AsyncMock(side_effect=_refresh)
    svc = AgentScheduleService(db, make_ctx())
    svc._agents = SimpleNamespace(
        get_agent_or_raise=AsyncMock(return_value=SimpleNamespace(id=AGENT_ID, tenant_id=TENANT)),
    )
    return SimpleNamespace(svc=svc, db=db)


# ── _get_schedule_or_raise ────────────────────────────────────


@pytest.mark.asyncio
async def test_get_schedule_rejects_soft_deleted_and_foreign_agent() -> None:
    svc = make_service(schedule=make_schedule(deleted_at=NOW)).svc
    with pytest.raises(NotFoundError, match="定时任务不存在"):
        await svc._get_schedule_or_raise(AGENT_ID, uuid4())

    svc = make_service(schedule=make_schedule(agent_id=uuid4())).svc
    with pytest.raises(NotFoundError, match="定时任务不存在"):
        await svc._get_schedule_or_raise(AGENT_ID, uuid4())

    svc = make_service(schedule=None).svc
    with pytest.raises(NotFoundError, match="定时任务不存在"):
        await svc._get_schedule_or_raise(AGENT_ID, uuid4())


@pytest.mark.asyncio
async def test_get_schedule_rejects_another_tenant() -> None:
    from miles_common.exceptions import ForbiddenError

    svc = make_service(schedule=make_schedule(tenant_id=uuid4())).svc
    with pytest.raises(ForbiddenError):
        await svc._get_schedule_or_raise(AGENT_ID, uuid4())


# ── 列表 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_schedules_uses_offset_and_exposes_description() -> None:
    rows = [make_schedule(cron="0 8 * * 1-5")]
    holder = make_service(total=3, rows=rows)
    page = await holder.svc.list_schedules(AGENT_ID, PageParams(page=2, size=10))

    assert page.total == 3
    assert page.items[0].cron_description == "工作日 08:00 执行"
    stmt = holder.db.execute.await_args.args[0]
    assert 10 in stmt.compile().params.values()  # offset = (2-1)*10


@pytest.mark.asyncio
async def test_list_schedules_survives_legacy_bad_cron() -> None:
    """一条脏 Cron 不能让列表接口整体 500。"""
    rows = [make_schedule(cron="0 0 31 2 *"), make_schedule(cron="0 8 * * *")]
    page = await make_service(rows=rows).svc.list_schedules(AGENT_ID, PageParams())
    assert page.items[0].cron_description == "Cron: 0 0 31 2 *"
    assert page.items[1].cron_description == "每天 08:00 执行"


@pytest.mark.asyncio
async def test_list_runs_rejects_unknown_schedule() -> None:
    svc = make_service(schedule=make_schedule(agent_id=uuid4())).svc
    with pytest.raises(NotFoundError):
        await svc.list_runs(AGENT_ID, uuid4(), PageParams())


@pytest.mark.asyncio
async def test_list_runs_returns_rows() -> None:
    schedule = make_schedule()
    run = AgentScheduleRun(
        id=uuid4(),
        tenant_id=TENANT,
        schedule_id=schedule.id,
        agent_id=AGENT_ID,
        status=AgentScheduleRunStatus.SUCCESS.value,
        started_at=NOW,
        finished_at=NOW,
    )
    holder = make_service(schedule=schedule, total=1, rows=[run])
    page = await holder.svc.list_runs(AGENT_ID, schedule.id, PageParams(page=1, size=5))

    assert page.total == 1
    assert page.items[0].status == AgentScheduleRunStatus.SUCCESS.value
    stmt = holder.db.execute.await_args.args[0]
    assert 0 in stmt.compile().params.values()  # OFFSET 0
    assert 5 in stmt.compile().params.values()  # LIMIT 5


# ── 创建 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_schedule_computes_next_run() -> None:
    holder = make_service()
    out = await holder.svc.create_schedule(
        AGENT_ID,
        AgentScheduleCreate(content="  每天汇总  ", cron=" 0 8 * * * ", enabled=True),
    )

    assert out.content == "每天汇总"
    assert out.cron == "0 8 * * *"
    assert out.enabled is True
    assert out.next_run_at is not None
    holder.db.add.assert_called_once()


@pytest.mark.asyncio
async def test_create_schedule_disabled_has_no_next_run() -> None:
    out = await make_service().svc.create_schedule(
        AGENT_ID,
        AgentScheduleCreate(content="内容", cron="0 8 * * *", enabled=False),
    )
    assert out.next_run_at is None


@pytest.mark.asyncio
async def test_create_schedule_rejects_blank_content() -> None:
    """只写空格的 content 能过 schema 的 min_length，但会让 worker 每小时发一次空问题。"""
    with pytest.raises(BadRequestError, match="内容不能为空"):
        await make_service().svc.create_schedule(
            AGENT_ID,
            AgentScheduleCreate(content="   ", cron="0 8 * * *"),
        )


@pytest.mark.asyncio
async def test_create_schedule_rejects_invalid_cron() -> None:
    with pytest.raises(BadRequestError, match="5 段"):
        await make_service().svc.create_schedule(AGENT_ID, AgentScheduleCreate(content="x", cron="0 8 * *"))


@pytest.mark.asyncio
async def test_create_schedule_rejects_unreachable_cron() -> None:
    """回归：``0 0 31 2 *`` 语法合法但无执行日，``compute_next_run`` 曾抛 ValueError 变 500。"""
    with pytest.raises(BadRequestError, match="无未来执行时间"):
        await make_service().svc.create_schedule(AGENT_ID, AgentScheduleCreate(content="x", cron="0 0 31 2 *"))


# ── 更新 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_only_content_keeps_next_run() -> None:
    """只改文案不得重算下次执行时间，否则即将到期的任务被推迟一整轮。"""
    schedule = make_schedule(next_run_at=NOW)
    holder = make_service(schedule=schedule)

    out = await holder.svc.update_schedule(AGENT_ID, schedule.id, AgentScheduleUpdate(content="新文案"))

    assert out.content == "新文案"
    assert schedule.next_run_at == NOW


@pytest.mark.asyncio
async def test_update_recomputes_when_cron_changes() -> None:
    schedule = make_schedule()
    out = await make_service(schedule=schedule).svc.update_schedule(
        AGENT_ID,
        schedule.id,
        AgentScheduleUpdate(cron="0 9 * * *"),
    )
    assert out.cron == "0 9 * * *"
    assert schedule.next_run_at != NOW


@pytest.mark.asyncio
async def test_update_recomputes_when_enabling() -> None:
    """库里 enabled=False 且 next_run_at=None，重新启用时必须补算。"""
    schedule = make_schedule(enabled=False, next_run_at=None)
    await make_service(schedule=schedule).svc.update_schedule(
        AGENT_ID,
        schedule.id,
        AgentScheduleUpdate(enabled=True),
    )
    assert schedule.enabled is True
    assert schedule.next_run_at is not None


@pytest.mark.asyncio
async def test_update_disabling_clears_next_run() -> None:
    schedule = make_schedule(next_run_at=NOW)
    await make_service(schedule=schedule).svc.update_schedule(
        AGENT_ID,
        schedule.id,
        AgentScheduleUpdate(enabled=False),
    )
    assert schedule.next_run_at is None


@pytest.mark.asyncio
async def test_update_repairs_missing_next_run_even_without_changes() -> None:
    """enabled=True 但 next_run_at 为空（历史脏数据）时，任何更新都顺手修好。"""
    schedule = make_schedule(next_run_at=None)
    await make_service(schedule=schedule).svc.update_schedule(AGENT_ID, schedule.id, AgentScheduleUpdate(content="x"))
    assert schedule.next_run_at is not None


@pytest.mark.asyncio
async def test_update_rejects_blank_content_and_bad_cron() -> None:
    with pytest.raises(BadRequestError, match="内容不能为空"):
        await make_service(schedule=make_schedule()).svc.update_schedule(
            AGENT_ID,
            uuid4(),
            AgentScheduleUpdate(content="   "),
        )
    with pytest.raises(BadRequestError, match="5 段"):
        await make_service(schedule=make_schedule()).svc.update_schedule(
            AGENT_ID,
            uuid4(),
            AgentScheduleUpdate(cron="0 8 * *"),
        )


@pytest.mark.asyncio
async def test_update_reports_legacy_invalid_cron_as_400() -> None:
    """库里存着失效 Cron 时启用任务，应给 400 提示重设，而非 500。"""
    schedule = make_schedule(enabled=False, cron="0 0 31 2 *", next_run_at=None)
    with pytest.raises(BadRequestError, match="Cron 已失效"):
        await make_service(schedule=schedule).svc.update_schedule(
            AGENT_ID,
            schedule.id,
            AgentScheduleUpdate(enabled=True),
        )


# ── 删除 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_marks_soft_deleted() -> None:
    schedule = make_schedule()
    holder = make_service(schedule=schedule)
    await holder.svc.delete_schedule(AGENT_ID, schedule.id)

    assert schedule.deleted_at is not None
    holder.db.flush.assert_awaited()


# ── schema ────────────────────────────────────────────────────


def test_schedule_out_from_model() -> None:
    schedule = make_schedule()
    out = AgentScheduleOut.from_model(schedule)
    assert out.id == schedule.id
    assert out.cron_description == "每天 08:00 执行"
