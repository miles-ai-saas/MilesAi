"""生成任务服务：提交（快照+入队）、取消/批量取消、重试与 SSE 帧。

关键不变量：Celery 入队前必须先 commit（否则 worker 可能读不到 job），
终态任务不能取消、只有失败/已取消可重试，取消时要同步 Celery 记录状态。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.model.generative_job import GenerativeJob, GenerativeJobStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.generative.schemas.job import (
    GenerativeJobBatchCancelResult,
    GenerativeJobOut,
    ImageGenerativeJobCreate,
    VideoGenerativeJobCreate,
)
from miles_portal.tenant.generative.services import job as mod
from miles_portal.tenant.generative.services.job import (
    _RETRYABLE,
    _TERMINAL,
    GenerativeJobService,
    _sse_frame,
)

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = list(rows)

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Rows:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_job(**kw) -> GenerativeJob:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "kind": "video",
        "status": GenerativeJobStatus.PENDING,
        "source": "api",
        "params": {},
        "result": None,
        "error_message": None,
        "progress_message": None,
        "progress_percent": 0,
        "celery_task_id": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return GenerativeJob(**{**defaults, **kw})


@pytest.fixture
def svc(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.expire_all = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=_Rows([]))
    db.get = AsyncMock(return_value=None)

    task = SimpleNamespace(id="celery-1")
    stubs = SimpleNamespace(
        dispatch=AsyncMock(return_value=task),
        revoke=AsyncMock(),
        create_record=AsyncMock(),
        publish=AsyncMock(),
        notify=MagicMock(),
        sync_artifacts=AsyncMock(),
        submit_video=AsyncMock(),
        submit_image=AsyncMock(),
        load=AsyncMock(),
        watch=MagicMock(),
    )
    monkeypatch.setattr(mod, "dispatch_task", stubs.dispatch)
    monkeypatch.setattr(mod, "revoke_task", stubs.revoke)
    monkeypatch.setattr(mod, "create_task_record", stubs.create_record)
    monkeypatch.setattr(mod, "publish_generative_job_update", stubs.publish)
    monkeypatch.setattr(mod, "submit_video_generative_job", stubs.submit_video)
    monkeypatch.setattr(mod, "submit_image_generative_job", stubs.submit_image)
    monkeypatch.setattr(mod, "get_generative_job_for_tenant", stubs.load)
    monkeypatch.setattr(mod, "watch_generative_job", stubs.watch)

    import miles_portal.tenant.a2a.services.push_notify as push_notify
    import miles_portal.tenant.agents.services.chat_artifact_sync as artifact_sync

    monkeypatch.setattr(push_notify, "schedule_notify_job_push_configs", stubs.notify)
    monkeypatch.setattr(artifact_sync, "sync_job_result_to_chat_messages", stubs.sync_artifacts)

    return SimpleNamespace(svc=GenerativeJobService(db, make_ctx()), db=db, stubs=stubs, task=task)


# ── 常量与帧序列化 ─────────────────────────────────────────────


def test_terminal_and_retryable_sets() -> None:
    assert _TERMINAL == {GenerativeJobStatus.SUCCESS, GenerativeJobStatus.FAILED, GenerativeJobStatus.CANCELLED}
    assert GenerativeJobStatus.SUCCESS not in _RETRYABLE
    assert GenerativeJobStatus.PENDING not in _RETRYABLE
    assert GenerativeJobStatus.RUNNING not in _RETRYABLE


def test_sse_frame_is_one_unescaped_data_line() -> None:
    frame = _sse_frame(make_job(progress_message="排队中"))

    assert frame.startswith("data: ")
    assert frame.endswith("\n\n")
    payload = json.loads(frame[len("data: ") :])
    assert payload["progress_message"] == "排队中"  # 中文不转义
    assert payload["kind"] == "video"


# ── Celery 记录回填 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_celery_record_map_keeps_latest_per_job(svc) -> None:
    job_a, job_b = uuid4(), uuid4()
    older, newer = uuid4(), uuid4()
    svc.db.execute = AsyncMock(return_value=_Rows([(job_a, newer), (job_a, older), (job_b, uuid4()), (None, uuid4())]))

    out = await svc.svc._celery_record_ids_for_jobs([job_a, job_b])

    assert out[job_a] == newer  # 按 created_at desc 排序后首次命中即最新
    assert job_b in out
    assert None not in out


@pytest.mark.asyncio
async def test_celery_record_map_skips_query_for_empty_list(svc) -> None:
    assert await svc.svc._celery_record_ids_for_jobs([]) == {}
    svc.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_celery_record_map_filters_tenant(svc) -> None:
    await svc.svc._celery_record_ids_for_jobs([uuid4()])

    sql = str(svc.db.execute.await_args.args[0])
    assert "task_records.resource_type = " in sql
    assert "task_records.resource_id IN " in sql
    assert "task_records.tenant_id = " in sql


# ── 详情与列表 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_job_syncs_artifacts_for_terminal(svc) -> None:
    job = make_job(status=GenerativeJobStatus.SUCCESS)
    svc.stubs.load.return_value = job
    svc.stubs.sync_artifacts = AsyncMock()
    mod.sync_job_result_to_chat_messages = svc.stubs.sync_artifacts  # type: ignore[attr-defined]

    out = await svc.svc.get_job(job.id)

    assert out.id == job.id
    svc.db.flush.assert_awaited()
    svc.db.execute.assert_awaited()  # 回填 celery record


@pytest.mark.asyncio
async def test_get_job_skips_artifact_sync_for_running(svc) -> None:
    job = make_job(status=GenerativeJobStatus.RUNNING)
    svc.stubs.load.return_value = job

    await svc.svc.get_job(job.id)

    svc.stubs.sync_artifacts.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_job_swallows_artifact_sync_failure(svc, monkeypatch) -> None:
    job = make_job(status=GenerativeJobStatus.FAILED)
    svc.stubs.load.return_value = job

    import miles_portal.tenant.agents.services.chat_artifact_sync as artifact_sync

    def _boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("库挂了")

    monkeypatch.setattr(artifact_sync, "sync_job_result_to_chat_messages", _boom)
    monkeypatch.setattr(mod.logger, "warning", MagicMock())

    out = await svc.svc.get_job(job.id)  # 不重抛

    assert out.id == job.id
    mod.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_list_jobs_filters_and_backfills_record(svc) -> None:
    job = make_job(status=GenerativeJobStatus.RUNNING)
    record_id = uuid4()
    svc.db.scalar = AsyncMock(return_value=5)
    svc.db.execute = AsyncMock(side_effect=[_Rows([job]), _Rows([(job.id, record_id)])])

    page = await svc.svc.list_jobs(PageParams(page=2, size=10), status=GenerativeJobStatus.RUNNING, kind="video")

    assert page.total == 5
    assert page.items[0].celery_task_record_id == record_id
    sql = str(svc.db.execute.await_args_list[0].args[0])
    assert "generative_jobs.tenant_id = " in sql
    assert "generative_jobs.status = " in sql
    assert "generative_jobs.kind = " in sql
    assert "ORDER BY generative_jobs.created_at DESC" in sql


@pytest.mark.asyncio
async def test_list_jobs_without_filters_still_scopes_tenant(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=None)

    page = await svc.svc.list_jobs(PageParams(page=1, size=10))

    assert page.total == 0
    sql = str(svc.db.execute.await_args.args[0])
    assert "generative_jobs.tenant_id = " in sql
    assert "generative_jobs.status = " not in sql


# ── 提交 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_submit_video_snapshots_params_and_commits_before_dispatch(svc) -> None:
    job = make_job()
    svc.stubs.submit_video.return_value = job
    order: list[str] = []
    svc.db.commit = AsyncMock(side_effect=lambda: order.append("commit"))
    svc.stubs.dispatch.side_effect = lambda *a, **k: order.append("dispatch") or svc.task

    body = VideoGenerativeJobCreate(prompt="  一只猫  ", duration=None)
    out = await svc.svc.submit_video(
        body,
        agent_id=uuid4(),
        agent_config={"_conversation_id": "conv-1"},
        trace_id="t-1",
    )

    args = svc.stubs.submit_video.await_args.kwargs
    assert args["params"]["prompt"] == "一只猫"
    assert args["params"]["duration"] == 5  # None 兜底 5 秒
    assert args["params"]["conversation_id"] == "conv-1"
    assert args["trace_id"] == "t-1"
    assert order == ["commit", "dispatch", "commit"]  # 入队前必须先落库
    assert out.celery_task_id == "celery-1"
    svc.stubs.create_record.assert_awaited_once()


@pytest.mark.asyncio
async def test_submit_video_nulls_optional_fields(svc) -> None:
    svc.stubs.submit_video.return_value = make_job()

    await svc.svc.submit_video(VideoGenerativeJobCreate(prompt="x"))

    params = svc.stubs.submit_video.await_args.kwargs["params"]
    assert params["image_attachment_id"] is None
    assert params["last_frame_attachment_id"] is None
    assert params["model_config_id"] is None
    assert params["agent_id"] is None
    assert params["agent_config"] == {}
    assert params["conversation_id"] is None


@pytest.mark.asyncio
async def test_submit_image_snapshots_params(svc) -> None:
    job = make_job(kind="image")
    svc.stubs.submit_image.return_value = job
    attach, model_id = uuid4(), uuid4()

    await svc.svc.submit_image(
        ImageGenerativeJobCreate(prompt=" 画 山 ", n=None, image_attachment_id=attach, model_config_id=model_id),
        source="agent_tool",
        agent_config={"_image_allow_collage": True},
    )

    kwargs = svc.stubs.submit_image.await_args.kwargs
    assert kwargs["params"]["prompt"] == "画 山"
    assert kwargs["params"]["n"] == 1
    assert kwargs["params"]["image_attachment_id"] == str(attach)
    assert kwargs["params"]["model_config_id"] == str(model_id)
    assert kwargs["params"]["allow_collage"] is True
    assert kwargs["source"] == "agent_tool"


@pytest.mark.asyncio
async def test_submit_image_dispatches_image_task(svc) -> None:
    svc.stubs.submit_image.return_value = make_job(kind="image")

    await svc.svc.submit_image(ImageGenerativeJobCreate(prompt="x"))

    args = svc.stubs.dispatch.await_args
    assert args.args[0] == mod.RUN_GENERATIVE_IMAGE_JOB
    assert args.kwargs["args"] == [str(svc.stubs.submit_image.return_value.id)]


@pytest.mark.asyncio
async def test_submit_video_dispatches_video_task(svc) -> None:
    svc.stubs.submit_video.return_value = make_job()

    await svc.svc.submit_video(VideoGenerativeJobCreate(prompt="x"))

    assert svc.stubs.dispatch.await_args.args[0] == mod.RUN_GENERATIVE_VIDEO_JOB


# ── 取消 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cancel_rejects_terminal_job(svc) -> None:
    for status in _TERMINAL:
        svc.stubs.load.return_value = make_job(status=status)
        with pytest.raises(BadRequestError, match="已结束"):
            await svc.svc.cancel_job(uuid4())

    svc.stubs.revoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_revokes_task_and_marks_record(svc) -> None:
    job = make_job(status=GenerativeJobStatus.RUNNING, celery_task_id="celery-9")
    svc.stubs.load.return_value = job
    record = SimpleNamespace(status=mod.TaskStatus.RUNNING, fail_reason=None)
    svc.db.scalar = AsyncMock(return_value=record)

    out = await svc.svc.cancel_job(job.id)

    svc.stubs.revoke.assert_awaited_once_with("celery-9", terminate=True)
    assert record.status == mod.TaskStatus.CANCELLED
    assert record.fail_reason == "用户取消"
    assert job.status == GenerativeJobStatus.CANCELLED
    assert job.progress_message == "已取消"
    assert out.status == GenerativeJobStatus.CANCELLED
    svc.stubs.publish.assert_awaited_once()
    svc.stubs.notify.assert_called_once_with(job.tenant_id, job.id)


@pytest.mark.asyncio
async def test_cancel_leaves_already_successful_record_untouched(svc) -> None:
    job = make_job(status=GenerativeJobStatus.PENDING, celery_task_id="celery-9")
    svc.stubs.load.return_value = job
    record = SimpleNamespace(status=mod.TaskStatus.SUCCESS, fail_reason=None)
    svc.db.scalar = AsyncMock(return_value=record)

    await svc.svc.cancel_job(job.id)

    assert record.status == mod.TaskStatus.SUCCESS


@pytest.mark.asyncio
async def test_cancel_without_celery_id_skips_revoke(svc) -> None:
    job = make_job(status=GenerativeJobStatus.PENDING)
    svc.stubs.load.return_value = job

    await svc.svc.cancel_job(job.id)

    svc.stubs.revoke.assert_not_awaited()
    svc.db.scalar.assert_not_awaited()
    assert job.status == GenerativeJobStatus.CANCELLED


@pytest.mark.asyncio
async def test_batch_cancel_skips_missing_and_terminal(svc) -> None:
    ok = make_job(status=GenerativeJobStatus.RUNNING)
    done = make_job(status=GenerativeJobStatus.SUCCESS)
    missing = uuid4()

    async def _load(db, ctx, job_id):  # noqa: ANN001, ANN202
        if job_id == missing:
            raise NotFoundError("生成任务不存在")
        return ok if job_id == ok.id else done

    svc.stubs.load.side_effect = _load

    result = await svc.svc.batch_cancel_jobs([ok.id, done.id, missing])

    assert isinstance(result, GenerativeJobBatchCancelResult)
    assert [j.id for j in result.cancelled] == [ok.id]
    assert set(result.skipped) == {str(done.id), str(missing)}
    svc.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_batch_cancel_publishes_and_notifies_each_job(svc) -> None:
    """批量取消同样产出终态，必须与单条取消一样推送 SSE 与 A2A webhook。"""
    job = make_job(status=GenerativeJobStatus.RUNNING)
    svc.stubs.load.return_value = job

    await svc.svc.batch_cancel_jobs([job.id])

    svc.stubs.publish.assert_awaited_once_with(job.tenant_id, job.id, status="cancelled", message="已取消")
    svc.stubs.notify.assert_called_once_with(job.tenant_id, job.id)
    # 推送前必须已落库，否则订阅方 reload 会读到旧状态
    assert svc.db.flush.await_count >= 1


@pytest.mark.asyncio
async def test_batch_cancel_without_success_skips_flush(svc) -> None:
    svc.stubs.load.side_effect = NotFoundError("生成任务不存在")

    result = await svc.svc.batch_cancel_jobs([uuid4()])

    assert result.cancelled == []
    svc.db.flush.assert_not_awaited()
    svc.stubs.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_cancel_marks_each_record(svc) -> None:
    job = make_job(status=GenerativeJobStatus.RUNNING, celery_task_id="c-1")
    svc.stubs.load.return_value = job
    record = SimpleNamespace(status=mod.TaskStatus.PENDING, fail_reason=None)
    svc.db.scalar = AsyncMock(return_value=record)

    await svc.svc.batch_cancel_jobs([job.id])

    svc.stubs.revoke.assert_awaited_once_with("c-1", terminate=True)
    assert record.status == mod.TaskStatus.CANCELLED


# ── 重试 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retry_rejects_non_retryable(svc) -> None:
    svc.stubs.load.return_value = make_job(status=GenerativeJobStatus.RUNNING)

    with pytest.raises(BadRequestError, match="仅失败或已取消"):
        await svc.svc.retry_job(uuid4())

    svc.stubs.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_resets_state_before_dispatch(svc) -> None:
    job = make_job(
        status=GenerativeJobStatus.FAILED,
        progress_percent=60,
        progress_message="失败",
        result={"url": "x"},
        error_message="超时",
    )
    svc.stubs.load.return_value = job

    await svc.svc.retry_job(job.id)

    assert job.result is None
    assert job.error_message is None
    assert job.progress_percent == 0
    assert job.celery_task_id == "celery-1"
    assert svc.stubs.dispatch.await_args.args[0] == mod.RUN_GENERATIVE_VIDEO_JOB


@pytest.mark.asyncio
async def test_retry_image_job_uses_image_task(svc) -> None:
    svc.stubs.load.return_value = make_job(kind="image", status=GenerativeJobStatus.CANCELLED)

    await svc.svc.retry_job(uuid4())

    assert svc.stubs.dispatch.await_args.args[0] == mod.RUN_GENERATIVE_IMAGE_JOB


@pytest.mark.asyncio
async def test_retry_unknown_kind_rejected_after_state_reset(svc) -> None:
    job = make_job(kind="audio", status=GenerativeJobStatus.FAILED)
    svc.stubs.load.return_value = job

    with pytest.raises(BadRequestError, match="不支持重试的任务类型"):
        await svc.svc.retry_job(job.id)

    svc.stubs.dispatch.assert_not_awaited()


# ── SSE ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stream_events_reloads_and_skips_none(svc) -> None:
    job = make_job(status=GenerativeJobStatus.RUNNING)
    svc.stubs.load.return_value = job

    async def _watch(**kwargs):  # noqa: ANN003, ANN202
        yield None  # 未开 emit_ticks 时不该出现，仍须挡掉空帧
        yield job

    svc.stubs.watch.side_effect = _watch

    frames = [f async for f in svc.svc.stream_job_events(job.id)]

    assert len(frames) == 1
    assert frames[0].startswith("data: ")
    kwargs = svc.stubs.watch.call_args.kwargs
    assert kwargs["tenant_id"] == TENANT
    assert kwargs["is_terminal"](make_job(status=GenerativeJobStatus.SUCCESS)) is True
    assert kwargs["is_terminal"](make_job(status=GenerativeJobStatus.RUNNING)) is False
    assert kwargs["max_seconds"] == mod.STREAM_MAX_SECONDS
    assert kwargs["poll_interval"] == mod.STREAM_POLL_SECONDS


@pytest.mark.asyncio
async def test_stream_reload_expires_session_cache(svc) -> None:
    job = make_job()
    svc.stubs.load.return_value = job

    reloaded = await svc.svc._reload(job.id)

    assert reloaded is job
    svc.db.expire_all.assert_called_once()


@pytest.mark.asyncio
async def test_async_flags_follow_settings(svc, monkeypatch) -> None:
    monkeypatch.setattr(mod, "get_settings", lambda: SimpleNamespace(generative_video_async=True, generative_image_async=False))

    assert GenerativeJobService.video_async_enabled() is True
    assert GenerativeJobService.image_async_enabled() is False


@pytest.mark.asyncio
async def test_tenant_boundary_errors_propagate(svc) -> None:
    svc.stubs.load.side_effect = ForbiddenError("无权访问")
    with pytest.raises(ForbiddenError):
        await svc.svc.get_job(uuid4())

    svc.stubs.load.side_effect = NotFoundError("生成任务不存在")
    with pytest.raises(NotFoundError):
        await svc.svc.cancel_job(uuid4())


def test_job_out_keeps_fields_when_no_record(svc) -> None:
    job = make_job()
    out = svc.svc._job_out(job)

    assert isinstance(out, GenerativeJobOut)
    assert out.celery_task_record_id is None
