"""提交异步生成任务（写 generative_jobs + 派发 Celery）。

生图与生视频的建单字段完全一致，仅 ``kind`` 不同；共用 ``_new_pending_job``
避免两份并行维护的字段清单漂移（曾出现只给其中一侧补了 ``trace_id``）。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.models.model.generative_job import GenerativeJob, GenerativeJobStatus
from miles_core.tenant import TenantContext

#: 生成任务类型（DB 列 ``generative_jobs.kind``，无 DB 级枚举约束）。
KIND_IMAGE = "image"
KIND_VIDEO = "video"


async def _new_pending_job(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    kind: str,
    params: dict,
    source: str,
    source_ref_type: str | None = None,
    source_ref_id: UUID | None = None,
    agent_id: UUID | None = None,
    trace_id: str | None = None,
) -> GenerativeJob:
    """建 PENDING 任务记录；调用方负责 commit 与 Celery dispatch。"""
    job = GenerativeJob(
        tenant_id=ctx.tenant_id,
        kind=kind,
        status=GenerativeJobStatus.PENDING,
        source=source,
        source_ref_type=source_ref_type,
        source_ref_id=source_ref_id or agent_id,
        params=params,
        progress_message="排队中",
        progress_percent=0,
        created_by=ctx.user_id,
        trace_id=trace_id,
    )
    db.add(job)
    await db.flush()
    return job


async def submit_video_generative_job(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    params: dict,
    source: str,
    source_ref_type: str | None = None,
    source_ref_id: UUID | None = None,
    agent_id: UUID | None = None,
    trace_id: str | None = None,
) -> GenerativeJob:
    """创建 PENDING 视频任务记录；调用方负责 commit 与 Celery dispatch。"""
    return await _new_pending_job(
        db,
        ctx,
        kind=KIND_VIDEO,
        params=params,
        source=source,
        source_ref_type=source_ref_type,
        source_ref_id=source_ref_id,
        agent_id=agent_id,
        trace_id=trace_id,
    )


async def submit_image_generative_job(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    params: dict,
    source: str,
    source_ref_type: str | None = None,
    source_ref_id: UUID | None = None,
    agent_id: UUID | None = None,
    trace_id: str | None = None,
) -> GenerativeJob:
    """创建 PENDING 生图任务；调用方负责 commit 与 Celery dispatch。"""
    return await _new_pending_job(
        db,
        ctx,
        kind=KIND_IMAGE,
        params=params,
        source=source,
        source_ref_type=source_ref_type,
        source_ref_id=source_ref_id,
        agent_id=agent_id,
        trace_id=trace_id,
    )
