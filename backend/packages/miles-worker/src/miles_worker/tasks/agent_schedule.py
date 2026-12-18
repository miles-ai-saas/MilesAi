"""
智能体定时任务 Celery 任务。

Beat 每分钟调用 ``tick_agent_schedules`` 扫描到期任务；
``run_agent_schedule`` 在 Worker 内异步调用 ``AgentService.chat``。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from miles_common.cron import compute_next_run
from miles_core.infra.db import AsyncSessionLocal, get_sync_db, run_worker_db_coro
from miles_core.jobs.tasks import TASK_NAMES
from miles_core.logging import get_logger
from miles_core.models.agent.schedule import AgentSchedule
from miles_core.models.agent.schedule_run import AgentScheduleRun, AgentScheduleRunStatus
from miles_core.models.platform.user import User
from miles_core.soft_delete import not_deleted
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.agent import ChatRequest
from miles_portal.tenant.agents.services.agent import AgentService
from miles_worker.app import celery_app

logger = get_logger(__name__)


async def _run_schedule_async(schedule_id: UUID) -> None:
    started = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        schedule = await db.get(AgentSchedule, schedule_id)
        if not schedule or schedule.deleted_at is not None or not schedule.enabled:
            return
        if not schedule.created_by:
            logger.warning("schedule %s missing created_by, skip", schedule_id)
            return

        user = await db.get(User, schedule.created_by)
        ctx = TenantContext(
            user_id=schedule.created_by,
            tenant_id=schedule.tenant_id,
            username=user.username if user else "schedule",
            is_superuser=False,
            permissions=frozenset(["agent:read", "agent:write"]),
        )
        svc = AgentService(db, ctx)
        run = AgentScheduleRun(
            tenant_id=schedule.tenant_id,
            schedule_id=schedule.id,
            agent_id=schedule.agent_id,
            status=AgentScheduleRunStatus.SUCCESS.value,
            started_at=started,
        )
        try:
            await svc.chat(
                schedule.agent_id,
                ChatRequest(
                    query=schedule.content,
                    conversation_id=f"schedule:{schedule.id}",
                ),
            )
            run.finished_at = datetime.now(UTC)
            schedule.last_run_at = run.finished_at
        except Exception as exc:
            run.status = AgentScheduleRunStatus.FAILED.value
            run.finished_at = datetime.now(UTC)
            run.error_message = str(exc)[:2000]
            schedule.last_run_at = run.finished_at
            db.add(run)
            await db.commit()
            raise
        db.add(run)
        await db.commit()


@celery_app.task(name=TASK_NAMES["run_agent_schedule"])
def run_agent_schedule(schedule_id: str) -> str:
    """执行单条智能体定时任务。"""
    try:
        run_worker_db_coro(_run_schedule_async(UUID(schedule_id)))
        return "ok"
    except Exception as exc:
        # 不带堆栈：本异常原样重抛，Celery 会以 "raised unexpected" 记完整堆栈
        # （celery/app/trace.py 的 log_policy_unexpected），此处只留可 grep 的上下文，
        # 否则同一次失败会出现两份相同堆栈。
        logger.error("run_agent_schedule failed: %s: %s", schedule_id, exc)
        raise


@celery_app.task(name=TASK_NAMES["tick_agent_schedules"])
def tick_agent_schedules() -> str:
    """扫描到期定时任务并派发执行。"""
    now = datetime.now(UTC)
    dispatched = 0
    with get_sync_db() as db:
        stmt = (
            select(AgentSchedule)
            .where(
                not_deleted(AgentSchedule),
                AgentSchedule.enabled.is_(True),
                AgentSchedule.next_run_at.is_not(None),
                AgentSchedule.next_run_at <= now,
            )
            .order_by(AgentSchedule.next_run_at)
            .limit(50)
        )
        schedules = db.execute(stmt).scalars().all()
        for schedule in schedules:
            try:
                next_run = compute_next_run(schedule.cron, now)
                # 先派发再推进 next_run_at：派发失败（如 broker 不可用）时不能把
                # next_run_at 改到下一周期，否则该次触发被静默跳过，直到下个周期。
                run_agent_schedule.delay(str(schedule.id))
                schedule.next_run_at = next_run
                db.flush()
                dispatched += 1
            except Exception:
                logger.exception("tick failed for schedule %s", schedule.id)
    return f"dispatched={dispatched}"
