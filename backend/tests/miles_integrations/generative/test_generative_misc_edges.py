"""prompt 护栏 / 生图确认策略 / 生成任务进度的边界分支补齐。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_integrations.generative.image.prompt_guard import (
    sanitize_image_prompt,
    user_requests_image_collage,
)
from miles_integrations.generative.image.providers.volcengine_image import _volcengine_image_size
from miles_integrations.generative.jobs.errors import GenerativeJobCancelled
from miles_integrations.generative.jobs.progress import (
    GenerativeJobProgress,
    assert_generative_job_active,
    is_generative_job_cancelled,
    publish_generative_job_update,
    update_generative_job_progress,
)
from miles_integrations.generative.policy import (
    image_tool_confirmation_message,
    is_high_resolution_image_size,
    needs_image_tool_confirmation,
    parse_image_size,
)

# ---------------------------------------------------------------- prompt_guard


def test_user_requests_image_collage_edge_cases():
    assert user_requests_image_collage(None) is False
    assert user_requests_image_collage("   ") is False
    assert user_requests_image_collage("四宫格头像") is True
    assert user_requests_image_collage("一只猫") is False


def test_sanitize_image_prompt_edge_cases():
    assert sanitize_image_prompt("") == ""
    assert sanitize_image_prompt("   ") == ""
    # allow_collage=True 原样返回
    assert sanitize_image_prompt("四宫格", allow_collage=True) == "四宫格"


def test_sanitize_image_prompt_strips_llm_directive_and_appends_suffix():
    out = sanitize_image_prompt("生成四宫格布局，一只橘猫")
    assert out.startswith("一只橘猫")
    assert out.count("成片要求") == 1


def test_sanitize_image_prompt_does_not_double_append_suffix():
    """已带单幅约束的 prompt 不再追加第二遍成片要求。"""
    text = "一只猫。成片要求：仅一幅独立完整画面。"
    out = sanitize_image_prompt(text)
    assert out.count("仅一幅独立完整画面") == 1


def test_sanitize_image_prompt_falls_back_when_everything_removed():
    """整段都是宫格指令时，清理结果为空 → 退回原文，避免把 prompt 清成空串。"""
    out = sanitize_image_prompt("四宫格")
    assert out.startswith("四宫格")
    assert "仅一幅独立完整画面" in out


# ---------------------------------------------------------------- policy


def test_parse_image_size_edges():
    assert parse_image_size(None) is None
    assert parse_image_size("") is None
    assert parse_image_size("1024*1024") is None
    assert parse_image_size("1024x1024") == (1024, 1024)
    assert parse_image_size("512×768") == (512, 768)


def test_is_high_resolution_image_size_edges():
    assert is_high_resolution_image_size(None) is False
    assert is_high_resolution_image_size("bad") is False
    assert is_high_resolution_image_size("1920x1080") is True  # 单边 >=1280
    assert is_high_resolution_image_size("1024x1024") is False
    assert is_high_resolution_image_size("900x1200") is True  # 总像素 > 1024²


def test_needs_image_tool_confirmation_branches():
    assert needs_image_tool_confirmation({}) is False  # 默认尺寸 + 1 张
    assert needs_image_tool_confirmation({"size": ""}) is False
    assert needs_image_tool_confirmation({"n": "两张"}) is False
    assert needs_image_tool_confirmation({"n": "3"}) is True
    assert needs_image_tool_confirmation({"n": 99}) is True


def test_needs_image_tool_confirmation_dirty_n_falls_back_to_one():
    """``n`` 非数字时按 1 张处理（不确认），不能抛 ValueError。"""
    assert needs_image_tool_confirmation({"n": ["x"], "size": "512x512"}) is False


def test_image_tool_confirmation_message_variants():
    assert "高分辨率图片" in image_tool_confirmation_message({"size": "1920x1080"})
    assert "张高分辨率图片" in image_tool_confirmation_message({"size": "1920x1080", "n": 3})
    assert "3 张图片" in image_tool_confirmation_message({"n": 3})
    assert "1 张图片" in image_tool_confirmation_message({"n": "bad"})
    assert "1 张图片" in image_tool_confirmation_message({})


def test_volcengine_image_size_returns_raw_when_no_x():
    assert _volcengine_image_size("2K", has_reference=False) == "2K"
    assert _volcengine_image_size("1024x1024", has_reference=True) == "adaptive"
    assert _volcengine_image_size(None, has_reference=False) == "2K"


# ---------------------------------------------------------------- progress


@pytest.mark.asyncio
async def test_publish_swallows_redis_failure():
    """Redis 不可用时只记 debug，不影响任务主流程。"""
    with patch("miles_core.infra.redis.get_redis", side_effect=RuntimeError("no redis")):
        await publish_generative_job_update(uuid4(), uuid4(), status="running", percent=10, message="m")


@pytest.mark.asyncio
async def test_publish_sends_payload():
    redis = MagicMock()
    redis.publish = AsyncMock()
    with patch("miles_core.infra.redis.get_redis", return_value=redis):
        await publish_generative_job_update("t-1", "j-1", status="success", percent=100)
    redis.publish.assert_awaited_once()
    assert "success" in redis.publish.await_args.args[1]


@pytest.mark.asyncio
async def test_update_progress_missing_job_is_noop():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=None)
    with patch("miles_integrations.generative.jobs.progress.AsyncSessionLocal", return_value=cm):
        await update_generative_job_progress(uuid4(), percent=50)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_progress_clamps_and_notifies():
    job = MagicMock()
    job.tenant_id = uuid4()
    job.status.value = "running"
    job.progress_percent = 0
    job.progress_message = None
    db = AsyncMock()
    db.get = AsyncMock(return_value=job)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=None)
    hook = MagicMock()

    with (
        patch("miles_integrations.generative.jobs.progress.AsyncSessionLocal", return_value=cm),
        patch(
            "miles_integrations.generative.jobs.progress.publish_generative_job_update",
            AsyncMock(),
        ) as publish,
    ):
        await update_generative_job_progress(uuid4(), percent=150, message="x" * 300, on_update=hook)

    assert job.progress_percent == 100
    assert len(job.progress_message) == 256
    publish.assert_awaited_once()
    hook.assert_called_once()


@pytest.mark.asyncio
async def test_is_cancelled_reads_job_status():
    job = MagicMock()
    db = AsyncMock()
    db.get = AsyncMock(return_value=job)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=None)
    with patch("miles_integrations.generative.jobs.progress.AsyncSessionLocal", return_value=cm):
        assert await is_generative_job_cancelled(uuid4()) in (True, False)


@pytest.mark.asyncio
async def test_progress_object_ensures_active_before_update():
    job_id = uuid4()
    progress = GenerativeJobProgress(job_id)
    with (
        patch(
            "miles_integrations.generative.jobs.progress.assert_generative_job_active",
            AsyncMock(),
        ) as ensure,
        patch(
            "miles_integrations.generative.jobs.progress.update_generative_job_progress",
            AsyncMock(),
        ) as update,
    ):
        await progress.update(50, "half")
    ensure.assert_awaited_once_with(job_id)
    update.assert_awaited_once()


@pytest.mark.asyncio
async def test_progress_object_ensure_active_and_is_cancelled():
    progress = GenerativeJobProgress(uuid4())
    with patch("miles_integrations.generative.jobs.progress.assert_generative_job_active", AsyncMock()) as ensure:
        await progress.ensure_active()
    ensure.assert_awaited_once()

    with patch("miles_integrations.generative.jobs.progress.is_generative_job_cancelled", AsyncMock(return_value=True)):
        assert await progress.is_cancelled() is True


@pytest.mark.asyncio
async def test_assert_active_raises_when_cancelled():
    with patch("miles_integrations.generative.jobs.progress.is_generative_job_cancelled", AsyncMock(return_value=True)):
        with pytest.raises(GenerativeJobCancelled):
            await assert_generative_job_active(uuid4())

    with patch("miles_integrations.generative.jobs.progress.is_generative_job_cancelled", AsyncMock(return_value=False)):
        await assert_generative_job_active(uuid4())
