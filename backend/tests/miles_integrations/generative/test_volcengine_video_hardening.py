"""豆包生视频 Provider 与生图尺寸映射的边界测试。

锁住：``extra`` 脏值（``"5s"``/非数字间隔）、提交返回非 JSON、缺 model_name、
首尾帧组合、音频/水印开关。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import AppError, BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_integrations.generative.video.providers.volcengine_video import (
    _build_content,
    _build_request_body,
    generate_volcengine_video,
)

VOLC_VIDEO = "miles_integrations.generative.video.providers.volcengine_video"


def _resp(payload: Any = None, *, status_code: int = 200, text: str = "", content: bytes = b"") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.content = content
    if isinstance(payload, Exception):
        resp.json.side_effect = payload
    else:
        resp.json.return_value = payload
    return resp


def _client(**kwargs: Any) -> AsyncMock:
    client = AsyncMock()
    for name in ("post", "get"):
        setattr(client, name, AsyncMock(return_value=kwargs.get(name)))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


def _model(**kwargs: Any) -> ModelConfig:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "name": "豆包视频",
        "provider": "doubao",
        "model_name": "doubao-seedance-1-0",
        "vendor": ModelVendor.DOUBAO.value,
        "model_type": ModelCapabilityType.VIDEO_GEN.value,
        "api_key_encrypted": "ak-secret",
        "extra": {},
    }
    defaults.update(kwargs)
    return ModelConfig(**defaults)


# ---------------------------------------------------------------- content / body


def test_build_content_variants():
    assert _build_content("p", None, None) == [{"type": "text", "text": "p"}]
    assert _build_content("p", "F")[1] == {"type": "image_url", "image_url": {"url": "F"}}
    both = _build_content("p", "F", "L")
    assert both[1]["role"] == "first_frame"
    assert both[2]["role"] == "last_frame"
    with pytest.raises(BadRequestError, match="需同时提供首帧与尾帧"):
        _build_content("p", None, "L")


def test_build_request_body_requires_model_name():
    with pytest.raises(BadRequestError, match="未配置 model_name"):
        _build_request_body(
            _model(model_name="  "),
            prompt="p",
            duration=5,
            resolution="720P",
            ratio="16:9",
            first_frame_data_url=None,
        )


def test_build_request_body_ignores_dirty_duration_and_toggles():
    """回归：``video_duration="5s"`` 曾让 int() 抛 ValueError。"""
    body = _build_request_body(
        _model(extra={"video_duration": "5s", "watermark": True, "generate_audio": True}),
        prompt="p",
        duration=8,
        resolution="720P",
        ratio="16:9",
        first_frame_data_url=None,
    )
    assert body["duration"] == 8
    assert body["watermark"] is True
    assert body["generate_audio"] is True
    assert body["resolution"] == "720p"


def test_build_request_body_uses_positive_extra_duration():
    body = _build_request_body(
        _model(extra={"video_duration": 12}),
        prompt="p",
        duration=5,
        resolution="1080P",
        ratio="16:9",
        first_frame_data_url=None,
    )
    assert body["duration"] == 12
    assert body["resolution"] == "1080p"


# ---------------------------------------------------------------- generate


@pytest.mark.asyncio
async def test_missing_api_key_is_rejected():
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await generate_volcengine_video(_model(api_key_encrypted=None), prompt="p")


@pytest.mark.asyncio
async def test_submit_error_is_502():
    client = _client(post=_resp(status_code=400, text="bad"))
    with patch(f"{VOLC_VIDEO}.httpx.AsyncClient", return_value=client):
        with pytest.raises(AppError, match="提交失败") as ei:
            await generate_volcengine_video(_model(), prompt="p")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_submit_non_json_is_502():
    client = _client(post=_resp(ValueError("x"), text="<html/>"))
    with patch(f"{VOLC_VIDEO}.httpx.AsyncClient", return_value=client):
        with pytest.raises(AppError, match="豆包生视频提交返回非 JSON") as ei:
            await generate_volcengine_video(_model(), prompt="p")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_missing_task_id_is_502():
    client = _client(post=_resp({"no_id": True}))
    with patch(f"{VOLC_VIDEO}.httpx.AsyncClient", return_value=client):
        with pytest.raises(AppError, match="未返回任务 id") as ei:
            await generate_volcengine_video(_model(), prompt="p")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_happy_path_reports_download_tick():
    ticks: list[int] = []

    class Progress:
        async def update(self, pct: int, _msg: str) -> None:
            ticks.append(pct)

        async def is_cancelled(self) -> bool:
            return False

    client = _client(post=_resp({"id": "task-1"}))
    with (
        patch(f"{VOLC_VIDEO}.httpx.AsyncClient", return_value=client),
        patch(f"{VOLC_VIDEO}.poll_volcengine_video_task", AsyncMock(return_value={"content": {"video_url": "u"}})),
        patch(f"{VOLC_VIDEO}.download_remote_bytes", AsyncMock(return_value=b"mp4")),
    ):
        assert await generate_volcengine_video(_model(), prompt="p", progress=Progress()) == b"mp4"
    assert ticks == [92]


@pytest.mark.asyncio
async def test_dirty_poll_config_does_not_crash():
    """``poll_interval_sec="abc"`` / 0 曾让 float() 或除法崩。"""
    client = _client(post=_resp({"task_id": "t"}))
    poll = AsyncMock(return_value={"content": {"video_url": "u"}})
    with (
        patch(f"{VOLC_VIDEO}.httpx.AsyncClient", return_value=client),
        patch(f"{VOLC_VIDEO}.poll_volcengine_video_task", poll),
        patch(f"{VOLC_VIDEO}.download_remote_bytes", AsyncMock(return_value=b"mp4")),
    ):
        await generate_volcengine_video(
            _model(extra={"poll_interval_sec": "abc", "poll_timeout_sec": 0}),
            prompt="p",
        )
    assert poll.await_args.kwargs["poll_interval_sec"] == 3.0
    assert poll.await_args.kwargs["poll_timeout_sec"] == 600.0


@pytest.mark.asyncio
async def test_ratio_defaults_to_adaptive_with_frames():
    client = _client(post=_resp({"id": "t"}))
    with (
        patch(f"{VOLC_VIDEO}.httpx.AsyncClient", return_value=client),
        patch(f"{VOLC_VIDEO}.poll_volcengine_video_task", AsyncMock(return_value={"content": {"video_url": "u"}})),
        patch(f"{VOLC_VIDEO}.download_remote_bytes", AsyncMock(return_value=b"mp4")),
    ):
        await generate_volcengine_video(_model(), prompt="p", first_frame_data_url="F", last_frame_data_url="L")
    assert client.post.await_args.kwargs["json"]["ratio"] == "adaptive"
