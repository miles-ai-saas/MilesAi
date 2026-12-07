"""Celery 投递/撤销封装的韧性语义：避免 API 事件循环被同步 broker 往返卡死。

三条不变量：
1. ``send_task`` 与 ``control.revoke`` 都是同步 AMQP 往返，async 侧必须经
   ``dispatch_task`` / ``revoke_task`` 走线程池（守卫见 test_no_blocking_calls_in_async.py）；
2. result store 重连耗尽（Celery 内部 ``RuntimeError``）后进程内不可自愈，
   须重建 broker pool / backend 并**重试一次**；其余异常保持原样抛出；
3. 重试只发生一次，避免卡死时把一次请求放大成 N 次阻塞往返。
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from miles_core.jobs import celery_app as celery_module
from miles_core.jobs.celery_app import (
    _RESULT_STORE_FATAL,
    dispatch_task,
    is_result_store_fatal,
    revoke_task,
    send_task_resilient,
)


def test_is_result_store_fatal_only_matches_celery_message():
    assert is_result_store_fatal(RuntimeError(_RESULT_STORE_FATAL + " (1000/1000)"))
    assert not is_result_store_fatal(RuntimeError("connection refused"))
    assert not is_result_store_fatal(ValueError(_RESULT_STORE_FATAL))


def test_send_task_retries_once_after_resetting_io(monkeypatch):
    calls: list[str] = []
    resets: list[bool] = []

    def fake_send(name, args=None, kwargs=None, **options):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError(_RESULT_STORE_FATAL + " (1000/1000)")
        return "task-id"

    monkeypatch.setattr(celery_module.celery_app, "send_task", fake_send)
    monkeypatch.setattr(celery_module, "reset_celery_io", lambda app=None: resets.append(True))

    assert send_task_resilient("ingest.x", args=["doc"]) == "task-id"
    assert calls == ["ingest.x", "ingest.x"]
    assert resets == [True]


def test_send_task_does_not_retry_non_fatal_errors(monkeypatch):
    resets: list[bool] = []

    def fake_send(name, args=None, kwargs=None, **options):
        raise ConnectionError("broker down")

    monkeypatch.setattr(celery_module.celery_app, "send_task", fake_send)
    monkeypatch.setattr(celery_module, "reset_celery_io", lambda app=None: resets.append(True))

    with pytest.raises(ConnectionError):
        send_task_resilient("ingest.x")
    assert resets == []


async def test_dispatch_task_offloads_to_thread(monkeypatch):
    seen: list[int] = []

    def fake_send(name, args=None, kwargs=None, **options):
        seen.append(threading.get_ident())
        return "task-id"

    monkeypatch.setattr(celery_module, "send_task_resilient", fake_send)

    result = await dispatch_task("ingest.x", args=["doc"])
    assert result == "task-id"
    assert seen and seen[0] != threading.get_ident()


async def test_revoke_task_offloads_and_passes_terminate(monkeypatch):
    seen: list[tuple[tuple, dict]] = []
    revoke = MagicMock(side_effect=lambda *a, **kw: seen.append((a, kw)))
    monkeypatch.setattr(celery_module.celery_app.control, "revoke", revoke)

    await revoke_task("task-id")

    revoke.assert_called_once_with("task-id", terminate=True)
    assert seen


async def test_dispatch_task_does_not_block_loop(monkeypatch):
    """线程池占满时事件循环仍能推进（同一帧内并发投递不会被串行锁死）。"""
    gate = threading.Event()

    def slow_send(name, args=None, kwargs=None, **options):
        gate.wait(timeout=2)
        return name

    monkeypatch.setattr(celery_module, "send_task_resilient", slow_send)

    task = asyncio.create_task(dispatch_task("ingest.x"))
    await asyncio.sleep(0)  # 事件循环可继续调度，说明投递已离线
    assert not task.done()
    gate.set()
    assert await task == "ingest.x"
