"""Celery 任务记录写入（``CeleryTaskRecord``）。

为什么在 ``miles_core.jobs``：写一条 PENDING 记录是**投递任务的配套动作**，凡是要
``dispatch_task`` 的域都得做一次（知识库入库、媒体资产入库、生成任务）。这些域与
「任务列表页」无关，却因这个写入而各自指向 ``tenant/tasks``，凭空多出域间边。

任务域保留的是**读与操作**：分页列表、重试、取消、与 Celery ``AsyncResult`` 纠偏。
写入放这里，与 ``celery_app`` / ``tasks`` 同层 —— 调用方在 dispatch 之后顺手记一笔，
不产生跨域依赖。

契约：**不 commit**，由调用方会话收尾（与审计写入同一口径）。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.models.task.task_record import CeleryTaskRecord, TaskStatus
from miles_core.tenant import TenantContext


async def create_task_record(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    celery_task_id: str,
    task_name: str,
    resource_type: str | None = None,
    resource_id: UUID | None = None,
) -> CeleryTaskRecord:
    """投递 Celery 后写入 PENDING 记录，供任务列表与状态同步使用。"""
    record = CeleryTaskRecord(
        tenant_id=ctx.tenant_id,
        celery_task_id=celery_task_id,
        task_name=task_name,
        status=TaskStatus.PENDING,
        resource_type=resource_type,
        resource_id=resource_id,
        created_by=ctx.user_id,
    )
    db.add(record)
    await db.flush()
    return record
