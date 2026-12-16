"""Worker 侧任务状态同步（``tasks/services/sync.py``）。

覆盖：记录缺失静默返回、状态/失败原因回写、失败原因截断到 2000 字符、
空字符串失败原因归一为 None、异常时上下文管理器负责回滚。
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

from miles_core.models.task.task_record import TaskStatus
from miles_portal.tenant.tasks.services import sync as sync_mod
from miles_portal.tenant.tasks.services.sync import sync_task_by_celery_id


class _DB:
    def __init__(self, record):
        self.record = record
        self.scalar_calls = []
        self.flushed = 0

    def scalar(self, stmt):
        self.scalar_calls.append(stmt)
        return self.record

    def flush(self):
        self.flushed += 1


def _patch_db(monkeypatch, db):
    @contextmanager
    def _fake():
        yield db

    monkeypatch.setattr(sync_mod, "get_sync_db", _fake)


def test_missing_record_returns_without_update(monkeypatch):
    db = _DB(None)
    _patch_db(monkeypatch, db)

    sync_task_by_celery_id("task-1", TaskStatus.RUNNING)

    assert len(db.scalar_calls) == 1
    assert db.flushed == 0
    stmt = db.scalar_calls[0]
    assert "task-1" in stmt.compile().params.values()


def test_updates_status_and_keeps_fail_reason_when_not_provided(monkeypatch):
    record = SimpleNamespace(status=TaskStatus.PENDING, fail_reason="old")
    db = _DB(record)
    _patch_db(monkeypatch, db)

    sync_task_by_celery_id("task-1", TaskStatus.SUCCESS)

    assert record.status == TaskStatus.SUCCESS
    assert record.fail_reason == "old"
    assert db.flushed == 1


def test_truncates_fail_reason_to_2000(monkeypatch):
    record = SimpleNamespace(status=TaskStatus.PENDING, fail_reason=None)
    db = _DB(record)
    _patch_db(monkeypatch, db)

    sync_task_by_celery_id("task-1", TaskStatus.FAILED, fail_reason="e" * 5000)

    assert record.status == TaskStatus.FAILED
    assert len(record.fail_reason) == 2000


def test_empty_fail_reason_becomes_none(monkeypatch):
    record = SimpleNamespace(status=TaskStatus.RUNNING, fail_reason="stale")
    db = _DB(record)
    _patch_db(monkeypatch, db)

    sync_task_by_celery_id("task-1", TaskStatus.CANCELLED, fail_reason="")

    assert record.fail_reason is None


def test_exception_inside_context_propagates(monkeypatch):
    """真实 get_sync_db 负责 rollback；这里确保异常不被服务吞掉。"""
    record = SimpleNamespace(status=TaskStatus.PENDING, fail_reason=None)
    db = MagicMock()
    db.scalar.return_value = record
    db.flush.side_effect = RuntimeError("db down")
    _patch_db(monkeypatch, db)

    try:
        sync_task_by_celery_id("task-1", TaskStatus.FAILED, fail_reason="x")
    except RuntimeError as exc:
        assert "db down" in str(exc)
    else:
        raise AssertionError("异常应向上抛出")
