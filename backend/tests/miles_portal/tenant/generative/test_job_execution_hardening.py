"""``generative/services/job_execution.py`` 边界加固回归测试。

修复回归：
1. 生视频 ``duration=int(params.get(...))``：LLM/用户传非数字会让整个任务失败；
   现与生图 ``n`` 一致回退默认值 5。
2. 参数解析原先在 ``try`` 之外：``job.params`` 非 dict 或 ``agent_id`` 非法 UUID 时
   异常直冒、跳过 ``_finalize_failed``，任务永久停在 RUNNING。现一律落 FAILED。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from miles_common.exceptions import ForbiddenError, NotFoundError
from miles_core.models.model.generative_job import GenerativeJobStatus
from miles_core.tenant import TenantContext
from miles_integrations.generative.jobs.errors import GenerativeJobNotFound
from miles_portal.tenant.generative.services import job_execution as jx

TENANT = uuid4()


def _job(**over):
    base = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "kind": "video",
        "status": GenerativeJobStatus.PENDING,
        "source": "api",
        "source_ref_type": None,
        "source_ref_id": None,
        "params": {"prompt": "猫"},
        "result": None,
        "error_message": None,
        "progress_message": None,
        "progress_percent": None,
        "created_by": None,
    }
    base.update(over)
    return SimpleNamespace(**base)


def _ctx(*, is_superuser=False, tenant_id=TENANT):
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


class _Records:
    def __init__(self):
        self.publishes = []
        self.syncs = []
        self.video_calls = []
        self.image_calls = []
        self.commits = 0


@pytest.fixture
def build_env(monkeypatch):
    async def _model(db, ctx, **kwargs):
        return SimpleNamespace(model_config_id=uuid4(), provider="fake")

    video_calls: list[dict] = []
    image_calls: list[dict] = []

    async def _video(db, ctx, model, **kwargs):
        video_calls.append(kwargs)
        return SimpleNamespace(attachment_id=uuid4(), mime_type="video/mp4", duration_sec=5, media_asset_id=uuid4())

    async def _image(db, ctx, model, **kwargs):
        image_calls.append(kwargs)
        return SimpleNamespace(attachment_ids=[uuid4()], media_asset_ids=[uuid4()], mime_type="image/png")

    monkeypatch.setattr(jx, "resolve_video_gen_model", _model)
    monkeypatch.setattr(jx, "resolve_image_gen_model", _model)
    monkeypatch.setattr(jx, "generate_video_for_model", _video)
    monkeypatch.setattr(jx, "generate_image_for_model", _image)
    monkeypatch.setattr(jx, "logger", SimpleNamespace(error=MagicMock(), exception=MagicMock(), info=MagicMock()))

    def build(job, *, get_after=None):
        records = _Records()
        records.video_calls = video_calls
        records.image_calls = image_calls
        calls = {"get": 0}

        async def _publish(tenant_id, job_id, *, status, percent=None, message=None):
            records.publishes.append(SimpleNamespace(status=status, percent=percent, message=message))

        async def _sync(db, job):
            records.syncs.append(job)

        async def _commit():
            records.commits += 1

        async def _get(_model, pk):
            calls["get"] += 1
            if get_after is not None and calls["get"] > 1:
                return get_after
            return job

        db = SimpleNamespace(get=_get, commit=_commit)

        @asynccontextmanager
        async def _session():
            yield db

        monkeypatch.setattr(jx, "AsyncSessionLocal", lambda: _session())
        monkeypatch.setattr(jx, "publish_generative_job_update", _publish)
        monkeypatch.setattr(jx, "_sync_chat_after_job", _sync)
        return records, db

    return build


# --------------------------------------------------------------- 纯函数


def test_optional_uuid_handles_empty_and_valid():
    assert jx._optional_uuid(None) is None
    assert jx._optional_uuid("") is None
    raw = str(uuid4())
    assert jx._optional_uuid(raw) == UUID(raw)


def test_optional_uuid_rejects_garbage():
    with pytest.raises(ValueError):
        jx._optional_uuid("not-a-uuid")


@pytest.mark.parametrize("raw", [None, "", "abc", 0, -3])
def test_video_duration_falls_back_to_default_on_invalid(raw):
    assert jx._video_duration({"duration": raw}) == 5


@pytest.mark.parametrize(("raw", "expected"), [(8, 8), ("9", 9), (1, 1)])
def test_video_duration_accepts_positive(raw, expected):
    assert jx._video_duration({"duration": raw}) == expected


def test_video_duration_missing_key_defaults():
    assert jx._video_duration({}) == 5


def test_preset_positive_duration_handles_missing_and_invalid():
    assert jx._preset_positive_duration({}) is None
    assert jx._preset_positive_duration({"_generative_video_duration": "bad"}) is None
    assert jx._preset_positive_duration({"_generative_video_duration": 7}) == 7


# --------------------------------------------------------- _sync_chat_after_job


@pytest.mark.asyncio
async def test_sync_chat_after_job_commits_on_success(monkeypatch):
    job = _job()
    db = SimpleNamespace(commit=AsyncMock())

    async def _sync(_db, _job):
        assert _job is job

    monkeypatch.setattr(
        "miles_portal.tenant.agents.services.chat_artifact_sync.sync_job_result_to_chat_messages",
        _sync,
    )
    monkeypatch.setattr(jx, "logger", SimpleNamespace(exception=MagicMock()))

    await jx._sync_chat_after_job(db, job)

    db.commit.assert_awaited_once()
    jx.logger.exception.assert_not_called()


@pytest.mark.asyncio
async def test_sync_chat_after_job_swallows_errors_without_commit(monkeypatch):
    job = _job()
    db = SimpleNamespace(commit=AsyncMock())

    async def _boom(_db, _job):
        raise RuntimeError("sync failed")

    monkeypatch.setattr(
        "miles_portal.tenant.agents.services.chat_artifact_sync.sync_job_result_to_chat_messages",
        _boom,
    )
    logger = SimpleNamespace(exception=MagicMock())
    monkeypatch.setattr(jx, "logger", logger)

    await jx._sync_chat_after_job(db, job)

    db.commit.assert_not_awaited()
    logger.exception.assert_called_once()


# ------------------------------------------------------------ worker context


@pytest.mark.asyncio
async def test_worker_context_falls_back_to_worker_when_user_missing():
    job = _job(created_by=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=None))

    ctx = await jx._worker_context(db, job)

    assert ctx.username == "worker" and ctx.user_id == job.created_by
    assert ctx.permissions == frozenset(["attachment:read", "attachment:upload"])


# ------------------------------------------------------------ finalize guards


@pytest.mark.asyncio
async def test_finalize_failed_ignores_missing_job():
    db = SimpleNamespace(get=AsyncMock(return_value=None))
    await jx._finalize_failed(db, uuid4(), RuntimeError("x"))
    db.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_finalize_failed_ignores_cancelled_job():
    job = _job(status=GenerativeJobStatus.CANCELLED)
    db = SimpleNamespace(get=AsyncMock(return_value=job), commit=AsyncMock())
    await jx._finalize_failed(db, job.id, RuntimeError("x"))
    assert job.status == GenerativeJobStatus.CANCELLED
    assert job.error_message is None
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_finalize_cancelled_ignores_missing_and_already_cancelled():
    db = SimpleNamespace(get=AsyncMock(return_value=None))
    await jx._finalize_cancelled(db, uuid4())

    job = _job(status=GenerativeJobStatus.CANCELLED)
    db2 = SimpleNamespace(get=AsyncMock(return_value=job), commit=AsyncMock())
    await jx._finalize_cancelled(db2, job.id)
    db2.commit.assert_not_awaited()


# ------------------------------------------------------------------- video job


@pytest.mark.asyncio
async def test_video_job_invalid_duration_falls_back_to_five(build_env):
    job = _job(params={"prompt": "猫", "duration": "五秒", "model_config_id": str(uuid4())})
    records, _ = build_env(job)

    await jx.run_generative_video_job_async(job.id)

    assert job.status == GenerativeJobStatus.SUCCESS
    assert records.video_calls[0]["duration"] == 5
    assert [p.status for p in records.publishes] == ["running", "success"]
    assert records.publishes[-1].percent == 100


@pytest.mark.asyncio
async def test_video_job_invalid_agent_uuid_marks_failed_instead_of_stuck_running(build_env):
    """修复前：``_optional_uuid`` 在 try 外抛 ValueError，任务停在 RUNNING。"""
    job = _job(params={"prompt": "猫", "agent_id": "not-a-uuid"})
    records, _ = build_env(job)

    with pytest.raises(ValueError):
        await jx.run_generative_video_job_async(job.id)

    assert job.status == GenerativeJobStatus.FAILED
    assert job.progress_message == "失败"
    assert job.error_message and "UUID" in job.error_message
    assert [p.status for p in records.publishes] == ["running", "failed"]
    assert len(records.syncs) == 1


@pytest.mark.asyncio
async def test_video_job_non_dict_params_treated_as_empty(build_env):
    job = _job(params=["unexpected"])
    records, _ = build_env(job)

    await jx.run_generative_video_job_async(job.id)

    assert job.status == GenerativeJobStatus.SUCCESS
    assert [p.status for p in records.publishes] == ["running", "success"]


@pytest.mark.asyncio
async def test_video_job_valid_model_config_and_agent_ids_forwarded(build_env, monkeypatch):
    model_id = uuid4()
    agent_id = uuid4()
    job = _job(params={"prompt": "猫", "model_config_id": str(model_id), "agent_id": str(agent_id)})
    captured = {}

    async def _video(db, ctx, model, **kwargs):
        captured["model"] = model
        captured.update(kwargs)
        return SimpleNamespace(attachment_id=uuid4(), mime_type="video/mp4", duration_sec=5, media_asset_id=None)

    async def _resolve(db, ctx, **kwargs):
        captured["resolve_kwargs"] = kwargs
        return SimpleNamespace(model_config_id=model_id)

    monkeypatch.setattr(jx, "generate_video_for_model", _video)
    monkeypatch.setattr(jx, "resolve_video_gen_model", _resolve)
    _records, _ = build_env(job)

    await jx.run_generative_video_job_async(job.id)

    assert captured["resolve_kwargs"]["model_config_id"] == model_id
    assert captured["agent_id"] == agent_id
    assert job.result["media_asset_id"] is None
    assert job.error_message is None
    assert job.status == GenerativeJobStatus.SUCCESS


@pytest.mark.asyncio
async def test_video_job_missing_after_generation_returns_silent(build_env):
    """生成后重取 job 返回 None：跳过 success 推送。"""
    job = _job()
    records, db = build_env(job)
    calls = {"n": 0}
    original_get = db.get

    async def _flaky_get(model, pk):
        calls["n"] += 1
        if calls["n"] == 1:
            return await original_get(model, pk)
        return None

    db.get = _flaky_get

    await jx.run_generative_video_job_async(job.id)

    assert [p.status for p in records.publishes] == ["running"]
    assert records.syncs == []


# ------------------------------------------------------------------- image job


@pytest.mark.asyncio
async def test_image_job_preset_n_invalid_keeps_user_value(build_env, monkeypatch):
    captured = {}

    async def _image(db, ctx, model, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(attachment_ids=[], media_asset_ids=None, mime_type="image/png")

    monkeypatch.setattr(jx, "generate_image_for_model", _image)
    job = _job(kind="image", params={"prompt": "猫", "n": 2, "agent_config": {"_generative_image_n": "abc"}})
    _records, _ = build_env(job)

    await jx.run_generative_image_job_async(job.id)

    assert captured["n"] == 2
    assert job.result["attachment_id"] is None
    assert job.result["media_asset_id"] is None
    assert job.result["attachment_ids"] == []
    assert job.status == GenerativeJobStatus.SUCCESS


@pytest.mark.asyncio
async def test_image_job_cancelled_during_generation_skips_success(build_env, monkeypatch):
    job = _job(kind="image")

    async def _cancel_during(*args, **kwargs):
        job.status = GenerativeJobStatus.CANCELLED
        return SimpleNamespace(attachment_ids=[uuid4()], media_asset_ids=[], mime_type="image/png")

    monkeypatch.setattr(jx, "generate_image_for_model", _cancel_during)
    records, _ = build_env(job)

    await jx.run_generative_image_job_async(job.id)

    assert [p.status for p in records.publishes] == ["running"]
    assert records.syncs == []


@pytest.mark.asyncio
async def test_image_job_already_cancelled_returns_silently(build_env):
    job = _job(kind="image", status=GenerativeJobStatus.CANCELLED)
    records, _ = build_env(job)

    await jx.run_generative_image_job_async(job.id)

    assert records.publishes == []
    assert records.syncs == []


@pytest.mark.asyncio
async def test_image_job_not_found_raises(build_env):
    records, _ = build_env(None)

    with pytest.raises(GenerativeJobNotFound):
        await jx.run_generative_image_job_async(uuid4())

    assert records.publishes == []


@pytest.mark.asyncio
async def test_image_job_invalid_params_marks_failed(build_env):
    job = _job(kind="image", params={"prompt": "猫", "image_attachment_id": "bad-uuid"})
    records, _ = build_env(job)

    with pytest.raises(ValueError):
        await jx.run_generative_image_job_async(job.id)

    assert job.status == GenerativeJobStatus.FAILED
    assert [p.status for p in records.publishes] == ["running", "failed"]


# ------------------------------------------------------ get_generative_job_for_tenant


@pytest.mark.asyncio
async def test_get_generative_job_for_tenant_returns_job():
    job = _job()
    db = SimpleNamespace(get=AsyncMock(return_value=job))

    out = await jx.get_generative_job_for_tenant(db, _ctx(), job.id)

    assert out is job


@pytest.mark.asyncio
async def test_get_generative_job_for_tenant_missing_raises_not_found():
    db = SimpleNamespace(get=AsyncMock(return_value=None))

    with pytest.raises(NotFoundError, match="生成任务不存在"):
        await jx.get_generative_job_for_tenant(db, _ctx(), uuid4())


@pytest.mark.asyncio
async def test_get_generative_job_for_tenant_blocks_foreign_tenant():
    job = _job(tenant_id=uuid4())
    db = SimpleNamespace(get=AsyncMock(return_value=job))

    with pytest.raises(ForbiddenError):
        await jx.get_generative_job_for_tenant(db, _ctx(), job.id)

    assert await jx.get_generative_job_for_tenant(db, _ctx(is_superuser=True), job.id) is job
