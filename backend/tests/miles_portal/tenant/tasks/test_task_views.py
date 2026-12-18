"""异步任务视图（``tasks/views/tasks.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.tasks.schemas.enums import TaskStatus
from miles_portal.tenant.tasks.schemas.task import TaskBatchCancelBody
from miles_portal.tenant.tasks.services.task import TaskService
from miles_portal.tenant.tasks.views import tasks as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        list_tasks=AsyncMock(return_value=PageResult(items=["t"], total=1, page=2, size=5)),
        get_meta=AsyncMock(return_value="meta"),
        batch_cancel_tasks=AsyncMock(return_value="batch-result"),
        get_task=AsyncMock(return_value="task"),
        cancel_task=AsyncMock(return_value="cancelled"),
        retry_task=AsyncMock(return_value="retried"),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), TaskService)


@pytest.mark.asyncio
async def test_list_passes_status_and_pagination(svc):
    resp = await views.list_tasks(status=TaskStatus.RUNNING, params=PAGE, ctx=CTX, db=DB)

    svc.list_tasks.assert_awaited_once_with(PAGE, status=TaskStatus.RUNNING)
    assert resp.data.items == ["t"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_meta_and_batch_cancel(svc):
    assert (await views.tasks_meta(ctx=CTX, db=DB)).data == "meta"

    ids = ["task-1", "task-2"]
    resp = await views.batch_cancel_tasks(TaskBatchCancelBody(task_ids=ids), ctx=CTX, db=DB)
    svc.batch_cancel_tasks.assert_awaited_once_with(ids)
    assert resp.data == "batch-result"


@pytest.mark.asyncio
async def test_get_cancel_retry(svc):
    task_id = str(uuid4())

    assert (await views.get_task(task_id, ctx=CTX, db=DB)).data == "task"
    svc.get_task.assert_awaited_once_with(task_id)

    assert (await views.cancel_task(task_id, ctx=CTX, db=DB)).data == "cancelled"
    svc.cancel_task.assert_awaited_once_with(task_id)

    assert (await views.retry_task(task_id, ctx=CTX, db=DB)).data == "retried"
    svc.retry_task.assert_awaited_once_with(task_id)
