"""``run_user_memory_extract`` 的成功转发与失败上抛。

任务本身只是「建 coroutine → 交给 worker 事件循环」的薄壳；两层都替换掉，
避免真的连库，只锁「返回值透传」与「异常记日志后重新抛出」两条契约。
"""

from __future__ import annotations

import logging

import pytest

from miles_worker.tasks import user_memory as worker_memory


def test_success_returns_result_from_worker_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    def _run_coro(coro):  # noqa: ANN001
        coro.close()  # 避免 "coroutine was never awaited" 告警
        return "celery-result-1"

    monkeypatch.setattr(worker_memory, "run_worker_db_coro", _run_coro)

    result = worker_memory.run_user_memory_extract("tenant-1", "user-1", "agent-1", "hi", "hello", "trace-1")

    assert result == "celery-result-1"


def test_failure_is_logged_and_reraised(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def _run_coro(coro):  # noqa: ANN001
        coro.close()
        raise RuntimeError("memory backend down")

    monkeypatch.setattr(worker_memory, "run_worker_db_coro", _run_coro)

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="memory backend down"):
        worker_memory.run_user_memory_extract("tenant-1", "user-1", "agent-1", "hi", "hello")

    assert any("agent-1" in record.getMessage() and "memory backend down" in record.getMessage() for record in caplog.records)
