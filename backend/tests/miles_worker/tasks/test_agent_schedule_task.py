"""智能体定时任务 Worker（``tasks/agent_schedule.py``）行为与加固测试。

加固点：
1. ``tick_agent_schedules`` 原逻辑先推进 ``next_run_at`` 再派发；broker 派发失败
   时 flush 会被外层提交，下一次触发被静默跳过。现改为派发成功后再推进。
2. 覆盖执行成功/失败落库、缺失 created_by、已删/停用跳过、异常上抛与日志行为。
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_core.models.agent.schedule_run import AgentScheduleRunStatus
from miles_worker.tasks import agent_schedule as mod


def _schedule(**over):
    data = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        agent_id=uuid4(),
        content="每日简报",
        cron="0 9 * * *",
        enabled=True,
        deleted_at=None,
        created_by=uuid4(),
        last_run_at=None,
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    for k, v in over.items():
        setattr(data, k, v)
    return data


def _db_for(run_env, *, schedule, user):
    db = SimpleNamespace()
    db.added = []

    async def _get(model, pk):
        if model.__name__ == "AgentSchedule":
            return schedule
        if model.__name__ == "User":
            return user
        return None

    def _add(obj):
        db.added.append(obj)

    db.get = AsyncMock(side_effect=_get)
    db.add = MagicMock(side_effect=_add)
    db.commit = AsyncMock()
    return db


@pytest.fixture
def patch_session(monkeypatch):
    def _apply(db):
        @asynccontextmanager
        async def _session():
            yield db

        monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: _session())

    return _apply


@pytest.fixture
def patch_agent_service(monkeypatch):
    state = SimpleNamespace(instances=[], error=None)

    class _FakeAgentService:
        def __init__(self, db, ctx):
            state.instances.append(SimpleNamespace(db=db, ctx=ctx))

        async def chat(self, agent_id, body):
            state.instances[-1].chat_args = (agent_id, body)
            if state.error is not None:
                raise state.error
            return SimpleNamespace(answer="ok")

    monkeypatch.setattr(mod, "AgentService", _FakeAgentService)
    return state


@pytest.fixture
def logger(monkeypatch):
    fake = SimpleNamespace(warning=MagicMock(), error=MagicMock(), exception=MagicMock())
    monkeypatch.setattr(mod, "logger", fake)
    return fake


# ------------------------------------------------------- _run_schedule_async


@pytest.mark.asyncio
async def test_run_schedule_skips_missing_deleted_or_disabled(patch_session, patch_agent_service, logger):
    for schedule in [
        None,
        _schedule(deleted_at=datetime.now(UTC)),
        _schedule(enabled=False),
    ]:
        db = _db_for(None, schedule=schedule, user=None)
        patch_session(db)
        await mod._run_schedule_async(uuid4())
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    assert patch_agent_service.instances == []


@pytest.mark.asyncio
async def test_run_schedule_stops_when_created_by_missing(patch_session, patch_agent_service, logger):
    schedule = _schedule(created_by=None)
    db = _db_for(None, schedule=schedule, user=None)
    patch_session(db)

    await mod._run_schedule_async(schedule.id)

    logger.warning.assert_called_once()
    db.commit.assert_not_awaited()
    assert patch_agent_service.instances == []


@pytest.mark.asyncio
async def test_run_schedule_success_records_run_and_calls_chat(patch_session, patch_agent_service):
    schedule = _schedule()
    user = SimpleNamespace(username="小李")
    db = _db_for(None, schedule=schedule, user=user)
    patch_session(db)

    await mod._run_schedule_async(schedule.id)

    instance = patch_agent_service.instances[0]
    assert instance.ctx.tenant_id == schedule.tenant_id
    assert instance.ctx.user_id == schedule.created_by
    assert instance.ctx.username == "小李"
    assert instance.ctx.is_superuser is False
    assert instance.ctx.permissions == frozenset(["agent:read", "agent:write"])
    agent_id, body = instance.chat_args
    assert agent_id == schedule.agent_id
    assert body.query == schedule.content
    assert body.conversation_id == f"schedule:{schedule.id}"

    (run,) = db.added
    assert run.status == AgentScheduleRunStatus.SUCCESS.value
    assert run.started_at is not None and run.finished_at is not None
    assert run.tenant_id == schedule.tenant_id and run.schedule_id == schedule.id
    assert schedule.last_run_at == run.finished_at
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_schedule_falls_back_to_schedule_username_without_user(patch_session, patch_agent_service):
    schedule = _schedule()
    db = _db_for(None, schedule=schedule, user=None)
    patch_session(db)

    await mod._run_schedule_async(schedule.id)

    assert patch_agent_service.instances[0].ctx.username == "schedule"


@pytest.mark.asyncio
async def test_run_schedule_failure_records_run_and_reraises(patch_session, patch_agent_service):
    schedule = _schedule()
    db = _db_for(None, schedule=schedule, user=SimpleNamespace(username="u"))
    patch_session(db)
    patch_agent_service.error = RuntimeError("模型不可用")

    with pytest.raises(RuntimeError, match="模型不可用"):
        await mod._run_schedule_async(schedule.id)

    (run,) = db.added
    assert run.status == AgentScheduleRunStatus.FAILED.value
    assert run.error_message == "模型不可用"
    assert run.finished_at is not None
    assert schedule.last_run_at == run.finished_at
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_schedule_truncates_long_error_message(patch_session, patch_agent_service):
    schedule = _schedule()
    db = _db_for(None, schedule=schedule, user=None)
    patch_session(db)
    patch_agent_service.error = RuntimeError("e" * 3000)

    with pytest.raises(RuntimeError):
        await mod._run_schedule_async(schedule.id)

    assert len(db.added[0].error_message) == 2000


# --------------------------------------------------------- run_agent_schedule


def test_run_agent_schedule_returns_ok(monkeypatch):
    seen = []

    def _fake(coro):
        seen.append(coro)
        coro.close()

    monkeypatch.setattr(mod, "run_worker_db_coro", _fake)
    sid = uuid4()

    assert mod.run_agent_schedule(str(sid)) == "ok"
    assert len(seen) == 1


def test_run_agent_schedule_logs_and_reraises(monkeypatch, logger):
    def _boom(coro):
        coro.close()
        raise RuntimeError("db down")

    monkeypatch.setattr(mod, "run_worker_db_coro", _boom)

    with pytest.raises(RuntimeError, match="db down"):
        mod.run_agent_schedule(str(uuid4()))

    logger.error.assert_called_once()


def test_run_agent_schedule_invalid_uuid_reraises(monkeypatch, logger):
    monkeypatch.setattr(mod, "run_worker_db_coro", lambda coro: coro.close())

    with pytest.raises(ValueError):
        mod.run_agent_schedule("not-a-uuid")

    logger.error.assert_called_once()


# ----------------------------------------------------------- tick_agent_schedules


class _SyncDB:
    def __init__(self, schedules):
        self.schedules = schedules
        self.flushed = 0
        self.statements = []

    def execute(self, stmt):
        self.statements.append(stmt)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.schedules)))

    def flush(self):
        self.flushed += 1


def _patch_tick_env(monkeypatch, db, *, delay=None, compute=None):
    @contextmanager
    def _fake_db():
        yield db

    monkeypatch.setattr(mod, "get_sync_db", _fake_db)
    task = SimpleNamespace(delay=delay or MagicMock())
    monkeypatch.setattr(mod, "run_agent_schedule", task)
    monkeypatch.setattr(mod, "compute_next_run", compute or (lambda cron, now: now + timedelta(minutes=5)))
    monkeypatch.setattr(mod, "datetime", SimpleNamespace(now=lambda tz=None: datetime(2026, 1, 1, tzinfo=UTC)))
    return task


def test_tick_dispatches_due_schedules_and_advances_next_run(monkeypatch, logger):
    first, second = _schedule(), _schedule()
    db = _SyncDB([first, second])
    task = _patch_tick_env(monkeypatch, db)

    out = mod.tick_agent_schedules()

    assert out == "dispatched=2"
    assert task.delay.call_args_list[0].args == (str(first.id),)
    assert task.delay.call_args_list[1].args == (str(second.id),)
    assert db.flushed == 2
    assert first.next_run_at == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    assert second.next_run_at == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    logger.exception.assert_not_called()


def test_tick_dispatch_failure_keeps_next_run_at_unchanged(monkeypatch, logger):
    """派发失败不得推进 next_run_at，否则该次触发被静默跳过。"""
    bad = _schedule()
    old_next = bad.next_run_at
    good = _schedule()
    db = _SyncDB([bad, good])

    def _delay(sid):
        if sid == str(bad.id):
            raise RuntimeError("broker down")

    task = _patch_tick_env(monkeypatch, db, delay=MagicMock(side_effect=_delay))

    out = mod.tick_agent_schedules()

    assert out == "dispatched=1"
    assert bad.next_run_at == old_next
    assert task.delay.call_count == 2
    logger.exception.assert_called_once()
    assert db.flushed == 1  # 只为成功派发的第二条推进
    assert good.next_run_at == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)


def test_tick_invalid_cron_logs_and_continues(monkeypatch, logger):
    bad = _schedule(cron="bad")
    old_next = bad.next_run_at
    good = _schedule()
    db = _SyncDB([bad, good])

    def _compute(cron, now):
        if cron == "bad":
            raise ValueError("非法 cron")
        return now + timedelta(minutes=5)

    task = _patch_tick_env(monkeypatch, db, compute=_compute)

    out = mod.tick_agent_schedules()

    assert out == "dispatched=1"
    assert bad.next_run_at == old_next
    assert task.delay.call_count == 1
    logger.exception.assert_called_once()
