"""``ingest_document`` 的三条分支：成功 / 可重试失败 / 重试耗尽。

该任务用 ``bind=True`` 读 ``self.request.retries`` 与 ``self.max_retries``，直接调
Task 对象拿不到可控的重试状态，故取原始函数（``.run.__func__``）配一个假 task 驱动。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from miles_core.models.task.task_record import TaskStatus
from miles_worker.tasks import ingest as worker_ingest


class _RetrySignal(Exception):
    """假 ``self.retry()`` 的终止信号。"""


class FakeTask:
    """只实现 ``ingest_document`` 用到的 task 接口。"""

    def __init__(self, *, retries: int = 0, max_retries: int = 3) -> None:
        self.request = SimpleNamespace(id="celery-task-1", retries=retries)
        self.max_retries = max_retries
        self.retry_calls: list[dict[str, object]] = []

    def retry(self, *, exc: Exception, countdown: int) -> None:
        self.retry_calls.append({"exc": exc, "countdown": countdown})
        raise _RetrySignal


@pytest.fixture
def status_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[TaskStatus, str | None]]:
    calls: list[tuple[TaskStatus, str | None]] = []

    def _sync(celery_task_id: str, status: TaskStatus, *, fail_reason: str | None = None) -> None:
        assert celery_task_id == "celery-task-1"
        calls.append((status, fail_reason))

    monkeypatch.setattr(worker_ingest, "sync_task_by_celery_id", _sync)
    return calls


def _invoke(task_self: FakeTask, document_id: str = "doc-1") -> str:
    return worker_ingest.ingest_document.run.__func__(task_self, document_id)


def test_success_marks_running_then_success(status_calls, monkeypatch: pytest.MonkeyPatch) -> None:
    ingested: list[str] = []
    monkeypatch.setattr(worker_ingest, "run_ingest", ingested.append)

    assert _invoke(FakeTask()) == "ok"
    assert ingested == ["doc-1"]
    assert status_calls == [(TaskStatus.RUNNING, None), (TaskStatus.SUCCESS, None)]


def test_failure_with_retries_left_marks_failed_then_retries(status_calls, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_document_id: str) -> None:
        raise RuntimeError("parse failed")

    monkeypatch.setattr(worker_ingest, "run_ingest", _boom)
    task = FakeTask(retries=0)

    with pytest.raises(_RetrySignal):
        _invoke(task)

    assert status_calls == [(TaskStatus.RUNNING, None), (TaskStatus.FAILED, "parse failed")]
    assert len(task.retry_calls) == 1
    assert task.retry_calls[0]["countdown"] == worker_ingest.INGEST_RETRY_COUNTDOWN_SEC
    assert isinstance(task.retry_calls[0]["exc"], RuntimeError)


def test_failure_when_retries_exhausted_marks_document_failed(status_calls, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_document_id: str) -> None:
        raise RuntimeError("still broken")

    marked: list[tuple[str, str]] = []
    monkeypatch.setattr(worker_ingest, "run_ingest", _boom)
    monkeypatch.setattr(
        worker_ingest,
        "ensure_document_failure_if_still_processing",
        lambda document_id, *, reason: marked.append((document_id, reason)),
    )
    task = FakeTask(retries=3, max_retries=3)

    with pytest.raises(RuntimeError, match="still broken"):
        _invoke(task)

    assert status_calls == [(TaskStatus.RUNNING, None), (TaskStatus.FAILED, "still broken")]
    assert marked == [("doc-1", "still broken")]
    assert task.retry_calls == []


def test_fail_reason_is_truncated_to_column_limit(status_calls, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_document_id: str) -> None:
        raise RuntimeError("x" * 5000)

    monkeypatch.setattr(worker_ingest, "run_ingest", _boom)

    with pytest.raises(_RetrySignal):
        _invoke(FakeTask())

    reason = status_calls[-1][1]
    assert reason is not None and len(reason) == 2000
