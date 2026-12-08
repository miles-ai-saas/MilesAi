"""Celery Worker 侧同步更新任务记录。

ingest_document 在 RUNNING/SUCCESS/FAILED 时调用 sync_task_by_celery_id，
与 API 侧 create_task_record 写入的 celery_task_id 对应。
"""

from sqlalchemy import select

from miles_core.infra.db import get_sync_db
from miles_core.models.task.task_record import CeleryTaskRecord, TaskStatus


def sync_task_by_celery_id(
    celery_task_id: str,
    status: TaskStatus,
    *,
    fail_reason: str | None = None,
) -> None:
    """按 Celery task id 更新 celery_task_records 状态（Worker 同步会话）。"""
    with get_sync_db() as db:
        record = db.scalar(select(CeleryTaskRecord).where(CeleryTaskRecord.celery_task_id == celery_task_id))
        if not record:
            return
        record.status = status
        if fail_reason is not None:
            record.fail_reason = fail_reason[:2000] if fail_reason else None
        db.flush()
