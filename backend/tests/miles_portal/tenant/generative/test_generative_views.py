"""生成任务视图（``generative/views/jobs.py``）路由分发与 SSE 清理测试。

加固点：SSE 客户端断开时须关闭内层生成器，保证 ``watch_generative_job`` 的
``finally`` 执行 Redis 退订；否则每次断连都会泄漏一个 pubsub 订阅。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.generative.schemas.enums import GenerativeJobStatus
from miles_portal.tenant.generative.schemas.job import (
    GenerativeJobBatchCancelBody,
    ImageGenerativeJobCreate,
    VideoGenerativeJobCreate,
)
from miles_portal.tenant.generative.views import jobs as views

PAGE = PageParams(page=1, size=10)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        list_jobs=AsyncMock(return_value=PageResult(items=["j"], total=1, page=1, size=10)),
        submit_video=AsyncMock(return_value="video-job"),
        submit_image=AsyncMock(return_value="image-job"),
        batch_cancel_jobs=AsyncMock(return_value={"cancelled": [], "skipped": []}),
        cancel_job=AsyncMock(return_value="cancelled"),
        retry_job=AsyncMock(return_value="retried"),
        get_job=AsyncMock(return_value="job"),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    monkeypatch.setattr(views, "get_trace_id", lambda: "trace-1")
    return fake


def test_svc_factory_builds_service():
    from miles_portal.tenant.generative.services.job import GenerativeJobService

    assert isinstance(views._svc(DB, CTX), GenerativeJobService)


@pytest.mark.asyncio
async def test_list_jobs_passes_filters(svc):
    resp = await views.list_generative_jobs(
        params=PAGE,
        status=GenerativeJobStatus.RUNNING,
        kind="video",
        ctx=CTX,
        db=DB,
    )

    svc.list_jobs.assert_awaited_once_with(PAGE, status=GenerativeJobStatus.RUNNING, kind="video")
    assert resp.data.items == ["j"]


@pytest.mark.asyncio
async def test_meta_returns_enum_dictionary():
    resp = await views.generative_jobs_meta(ctx=CTX)

    assert resp.data is not None


@pytest.mark.asyncio
async def test_submit_video_and_image_pass_api_source_and_trace(svc):
    video = VideoGenerativeJobCreate(prompt="一只猫")
    image = ImageGenerativeJobCreate(prompt="一只狗")

    assert (await views.submit_video_job(video, ctx=CTX, db=DB)).data == "video-job"
    svc.submit_video.assert_awaited_once_with(video, source="api", trace_id="trace-1")

    assert (await views.submit_image_job(image, ctx=CTX, db=DB)).data == "image-job"
    svc.submit_image.assert_awaited_once_with(image, source="api", trace_id="trace-1")


@pytest.mark.asyncio
async def test_batch_cancel_passes_job_ids(svc):
    ids = [uuid4(), uuid4()]
    body = GenerativeJobBatchCancelBody(job_ids=ids)

    resp = await views.batch_cancel_generative_jobs(body, ctx=CTX, db=DB)

    svc.batch_cancel_jobs.assert_awaited_once_with(ids)
    assert resp.data == {"cancelled": [], "skipped": []}


@pytest.mark.asyncio
async def test_cancel_retry_get(svc):
    job_id = uuid4()

    assert (await views.cancel_generative_job(job_id, ctx=CTX, db=DB)).data == "cancelled"
    svc.cancel_job.assert_awaited_once_with(job_id)

    assert (await views.retry_generative_job(job_id, ctx=CTX, db=DB)).data == "retried"
    svc.retry_job.assert_awaited_once_with(job_id)

    assert (await views.get_generative_job(job_id, ctx=CTX, db=DB)).data == "job"
    svc.get_job.assert_awaited_once_with(job_id)


class _FakeStream:
    """可控异步生成器：产出两帧后在关闭时记录 aclose 调用。"""

    def __init__(self, *, fail_after_first: bool = False):
        self.fail_after_first = fail_after_first
        self.closed = False

    async def __aiter__(self):
        yield "data: 1\n\n"
        if self.fail_after_first:
            raise RuntimeError("boom")
        yield "data: 2\n\n"

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_stream_returns_sse_response(monkeypatch):
    stream = _FakeStream()
    fake = SimpleNamespace(stream_job_events=lambda job_id: stream)
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)

    resp = await views.stream_generative_job(uuid4(), ctx=CTX, db=DB)

    assert resp.media_type == "text/event-stream"
    assert resp.headers["Cache-Control"] == "no-cache"
    assert resp.headers["X-Accel-Buffering"] == "no"
    chunks = [chunk async for chunk in resp.body_iterator]
    assert chunks == ["data: 1\n\n", "data: 2\n\n"]
    assert stream.closed is True


@pytest.mark.asyncio
async def test_stream_closes_inner_generator_on_error(monkeypatch):
    stream = _FakeStream(fail_after_first=True)
    fake = SimpleNamespace(stream_job_events=lambda job_id: stream)
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)

    resp = await views.stream_generative_job(uuid4(), ctx=CTX, db=DB)

    with pytest.raises(RuntimeError, match="boom"):
        async for _ in resp.body_iterator:
            pass
    assert stream.closed is True
