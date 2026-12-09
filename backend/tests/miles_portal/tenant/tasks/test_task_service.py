"""异步任务记录：状态纠偏、取消与重试的边界。

三处容易踩的语义（均已回归）：
1. Celery 对「排队中」和「查不到」都返回 ``PENDING``（未开 ``task_track_started``
   时运行中也返回 PENDING），采信它会把 RUNNING 记录回退成 pending。
2. 失败（FAILED）是终态，再「取消」只会把失败原因抹成 cancelled。
3. 排队中重试会为同一文档再投一次 ingest，两个任务并行写分片/向量。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.task.task_record import CeleryTaskRecord, TaskStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.tasks.services.task import TaskService

TENANT = uuid4()


def make_ctx(*, tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def make_record(**over) -> CeleryTaskRecord:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "celery_task_id": "celery-1",
        "task_name": "ingest_document",
        "status": TaskStatus.PENDING,
        "resource_type": "document",
        "resource_id": uuid4(),
        "fail_reason": None,
        "created_by": None,
        "created_at": now,
        "updated_at": now,
    }
    data.update(over)
    return CeleryTaskRecord(**data)


class FakeAsyncResult:
    """Celery ``AsyncResult`` 的最小替身。"""

    def __init__(self, state: str = "SUCCESS", *, result: object = None, failed: bool = False) -> None:
        self.state = state
        self.result = result
        self._failed = failed

    def failed(self) -> bool:
        return self._failed


@pytest.fixture
def env():
    return SimpleNamespace(db=AsyncMock(), ctx=make_ctx())


def service(env) -> TaskService:
    svc = TaskService(env.db, env.ctx)
    env.db.get = AsyncMock(return_value=None)
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    return svc


# ── meta ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_has_no_db_access(env) -> None:
    await service(env).get_meta()

    env.db.get.assert_not_awaited()
    env.db.scalar.assert_not_awaited()


# ── 记录定位 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_record_by_primary_key(env) -> None:
    record = make_record()
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    assert await svc._get_record_or_raise(str(record.id)) is record


@pytest.mark.asyncio
async def test_get_record_falls_back_to_celery_id(env) -> None:
    record = make_record(celery_task_id="celery-abc")
    svc = service(env)
    env.db.get = AsyncMock(return_value=None)
    env.db.scalar = AsyncMock(return_value=record)

    assert await svc._get_record_or_raise("celery-abc") is record


@pytest.mark.asyncio
async def test_get_record_not_found(env) -> None:
    svc = service(env)

    with pytest.raises(NotFoundError, match="任务不存在"):
        await svc._get_record_or_raise("missing")


@pytest.mark.asyncio
async def test_get_record_other_tenant_forbidden(env) -> None:
    record = make_record(tenant_id=uuid4())
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with pytest.raises(ForbiddenError):
        await svc._get_record_or_raise(str(record.id))


# ── 列表 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_tasks_returns_page(env) -> None:
    record = make_record()
    svc = service(env)
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [record])))

    out = await svc.list_tasks(PageParams(page=1, size=20))

    assert out.total == 1
    assert out.items[0].id == record.id


@pytest.mark.asyncio
async def test_list_tasks_total_none_falls_back_to_zero(env) -> None:
    svc = service(env)

    out = await svc.list_tasks(PageParams(page=1, size=20))

    assert out.total == 0


@pytest.mark.asyncio
async def test_list_tasks_appends_status_filter(env) -> None:
    svc = service(env)

    await svc.list_tasks(PageParams(page=1, size=20), status=TaskStatus.FAILED)

    count_sql = str(env.db.scalar.await_args.args[0])
    # 租户过滤 + 状态过滤都要落到 COUNT 上，否则分页总数会算进别的状态
    assert "task_records" in count_sql
    assert len(env.db.scalar.await_args.args[0]._where_criteria) == 2


# ── 详情纠偏 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_task_syncs_success(env) -> None:
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch("celery.result.AsyncResult", return_value=FakeAsyncResult("SUCCESS")):
        out = await svc.get_task(str(record.id))

    assert out.status == TaskStatus.SUCCESS
    assert record.status == TaskStatus.SUCCESS


@pytest.mark.asyncio
async def test_get_task_records_failure_reason(env) -> None:
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch(
        "celery.result.AsyncResult",
        return_value=FakeAsyncResult("FAILURE", result=RuntimeError("boom"), failed=True),
    ):
        out = await svc.get_task(str(record.id))

    assert out.status == TaskStatus.FAILED
    assert out.fail_reason == "boom"


@pytest.mark.asyncio
async def test_get_task_truncates_long_failure_reason(env) -> None:
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch(
        "celery.result.AsyncResult",
        return_value=FakeAsyncResult("FAILURE", result="x" * 5000, failed=True),
    ):
        out = await svc.get_task(str(record.id))

    # 失败栈可能很长，落库前截断避免撑爆 Text 列与响应
    assert out.fail_reason is not None
    assert len(out.fail_reason) == 2000


@pytest.mark.asyncio
async def test_get_task_keeps_running_when_celery_reports_pending(env) -> None:
    # 关键回归：Celery 未开 task_track_started 时运行中也报 PENDING，
    # 采信它会把 RUNNING 回退成 pending，用户看到「排队中」而任务其实在跑。
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch("celery.result.AsyncResult", return_value=FakeAsyncResult("PENDING")):
        out = await svc.get_task(str(record.id))

    assert out.status == TaskStatus.RUNNING
    env.db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_task_skips_sync_for_terminal_record(env) -> None:
    record = make_record(status=TaskStatus.SUCCESS)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch("celery.result.AsyncResult", return_value=FakeAsyncResult("FAILURE", failed=True)) as mock_ar:
        out = await svc.get_task(str(record.id))

    assert out.status == TaskStatus.SUCCESS
    mock_ar.assert_called_once()


@pytest.mark.asyncio
async def test_get_task_survives_celery_outage(env) -> None:
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch("celery.result.AsyncResult", side_effect=RuntimeError("broker down")):
        out = await svc.get_task(str(record.id))

    # broker 挂掉不该让任务详情页 500：退回库内状态
    assert out.status == TaskStatus.RUNNING


@pytest.mark.asyncio
async def test_get_task_revoked_maps_to_cancelled(env) -> None:
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch("celery.result.AsyncResult", return_value=FakeAsyncResult("REVOKED")):
        out = await svc.get_task(str(record.id))

    assert out.status == TaskStatus.CANCELLED


# ── 取消 ────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.CANCELLED])
async def test_cancel_rejects_terminal(env, status) -> None:
    record = make_record(status=status)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with (
        patch("miles_portal.tenant.tasks.services.task.revoke_task", AsyncMock()) as mock_revoke,
        pytest.raises(BadRequestError, match="任务已结束"),
    ):
        await svc.cancel_task(str(record.id))

    # 失败任务再取消只会把失败原因抹成 cancelled
    mock_revoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_revokes_and_marks_cancelled(env) -> None:
    record = make_record(status=TaskStatus.RUNNING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with patch("miles_portal.tenant.tasks.services.task.revoke_task", AsyncMock()) as mock_revoke:
        out = await svc.cancel_task(str(record.id))

    mock_revoke.assert_awaited_once_with("celery-1", terminate=True)
    assert out.status == TaskStatus.CANCELLED


# ── 批量取消 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_batch_cancel_mixed_results(env) -> None:
    running = make_record(status=TaskStatus.RUNNING)
    done = make_record(status=TaskStatus.SUCCESS)
    svc = service(env)

    async def fake_get(task_id: str):
        if task_id == "gone":
            raise NotFoundError("任务不存在")
        return running if task_id == str(running.id) else done

    svc._get_record_or_raise = AsyncMock(side_effect=fake_get)

    with patch("miles_portal.tenant.tasks.services.task.revoke_task", AsyncMock()) as mock_revoke:
        out = await svc.batch_cancel_tasks([str(running.id), str(done.id), "gone"])

    assert [r.id for r in out.cancelled] == [running.id]
    assert out.skipped == [str(done.id), "gone"]
    mock_revoke.assert_awaited_once()
    env.db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_batch_cancel_all_terminal_skips_flush(env) -> None:
    done = make_record(status=TaskStatus.SUCCESS)
    svc = service(env)
    svc._get_record_or_raise = AsyncMock(return_value=done)

    with patch("miles_portal.tenant.tasks.services.task.revoke_task", AsyncMock()):
        out = await svc.batch_cancel_tasks([str(done.id)])

    assert out.cancelled == []
    assert out.skipped == [str(done.id)]
    env.db.flush.assert_not_awaited()


# ── 重试 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retry_rejects_non_document_task(env) -> None:
    record = make_record(resource_type="image", status=TaskStatus.FAILED)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with pytest.raises(BadRequestError, match="仅支持文档入库任务重试"):
        await svc.retry_task(str(record.id))


@pytest.mark.asyncio
async def test_retry_rejects_missing_resource_id(env) -> None:
    record = make_record(resource_id=None, status=TaskStatus.FAILED)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with pytest.raises(BadRequestError, match="仅支持文档入库任务重试"):
        await svc.retry_task(str(record.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [TaskStatus.PENDING, TaskStatus.RUNNING])
async def test_retry_rejects_in_flight(env, status) -> None:
    record = make_record(status=status)
    svc = service(env)
    env.db.get = AsyncMock(return_value=record)

    with (
        patch("miles_portal.tenant.tasks.services.task.dispatch_task", AsyncMock()) as mock_dispatch,
        pytest.raises(BadRequestError, match="任务进行中"),
    ):
        await svc.retry_task(str(record.id))

    # 排队中也算进行中：再投一次会让同一文档两个 ingest 并行写分片/向量
    mock_dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_rejects_missing_document(env) -> None:
    record = make_record(status=TaskStatus.FAILED)
    svc = service(env)
    svc._get_record_or_raise = AsyncMock(return_value=record)
    env.db.get = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="关联文档不存在"):
        await svc.retry_task(str(record.id))


@pytest.mark.asyncio
async def test_retry_rejects_deleted_document(env) -> None:
    record = make_record(status=TaskStatus.FAILED)
    doc = SimpleNamespace(id=record.resource_id, status="parse_failed")
    svc = service(env)
    svc._get_record_or_raise = AsyncMock(return_value=record)
    env.db.get = AsyncMock(return_value=doc)

    with (
        patch("miles_core.soft_delete.is_marked_deleted", return_value=True),
        pytest.raises(NotFoundError, match="关联文档不存在"),
    ):
        await svc.retry_task(str(record.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [TaskStatus.FAILED, TaskStatus.CANCELLED])
async def test_retry_redispatches_document(env, status) -> None:
    record = make_record(status=status, fail_reason="旧原因")
    doc = SimpleNamespace(id=record.resource_id, status="parse_failed", celery_task_id="old", fail_reason="旧原因")
    svc = service(env)
    env.db.get = AsyncMock(return_value=doc)
    svc._get_record_or_raise = AsyncMock(return_value=record)

    with patch(
        "miles_portal.tenant.tasks.services.task.dispatch_task",
        AsyncMock(return_value=SimpleNamespace(id="celery-new")),
    ) as mock_dispatch:
        out = await svc.retry_task(str(record.id))

    assert mock_dispatch.await_args.kwargs["args"] == [str(record.resource_id)]
    assert record.celery_task_id == "celery-new"
    assert record.status == TaskStatus.PENDING
    assert record.fail_reason is None
    assert doc.celery_task_id == "celery-new"
    assert doc.fail_reason is None
    assert out.status == TaskStatus.PENDING
