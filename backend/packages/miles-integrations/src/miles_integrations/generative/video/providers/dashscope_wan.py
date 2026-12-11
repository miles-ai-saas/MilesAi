"""万相 2.x 文生视频 / 首帧图生视频（DashScope HTTP，无需 SDK）。"""

from __future__ import annotations

from typing import Any

import httpx

from miles_common.exceptions import AppError, BadRequestError
from miles_core.models.model import ModelConfig
from miles_integrations.generative.constants import (
    DEFAULT_POLL_INTERVAL_SEC,
    DEFAULT_POLL_TIMEOUT_SEC,
    DEFAULT_VIDEO_DURATION_SEC,
    DEFAULT_VIDEO_RESOLUTION,
)
from miles_integrations.generative.dashscope_client import (
    dashscope_api_base,
    dashscope_headers,
    download_remote_bytes,
    extract_video_url,
    poll_dashscope_task,
    require_api_key,
)
from miles_integrations.generative.vendor_http import positive_float
from miles_integrations.http_constants import HTTP_DEFAULT_TIMEOUT_SEC


def _positive_int(value: object, default: int) -> int:
    """把配置里的时长/间隔解析成正整数；脏值（``"5s"`` / ``None`` / 0）回退 default。

    ``extra`` 是运营在后台填的 JSON，``video_duration`` 写成 ``"5s"`` 时直接
    ``int()`` 会 ValueError，在派发厂商之前就把请求打成 500。
    """
    if value is None or value == "":
        return default
    try:
        parsed = int(value)  # type: ignore[call-overload]  # value 来自运营后台 JSON，类型不可控
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _video_parameters(model: ModelConfig, *, duration: int, resolution: str) -> dict[str, Any]:
    extra = model.extra or {}
    return {
        "resolution": resolution or str(extra.get("video_resolution") or DEFAULT_VIDEO_RESOLUTION),
        "duration": _positive_int(extra.get("video_duration"), duration or DEFAULT_VIDEO_DURATION_SEC),
        "prompt_extend": True,
        "watermark": False,
    }


def _build_media(
    first_frame_data_url: str | None,
    last_frame_data_url: str | None,
) -> list[dict[str, Any]]:
    """万相 media：首帧 / 首尾帧（wan2.7-i2v 等）。"""
    if last_frame_data_url and not first_frame_data_url:
        raise BadRequestError("首尾帧生视频需同时提供首帧与尾帧图片")
    media: list[dict[str, Any]] = []
    if first_frame_data_url:
        media.append({"type": "first_frame", "url": first_frame_data_url})
    if last_frame_data_url:
        media.append({"type": "last_frame", "url": last_frame_data_url})
    return media


async def generate_dashscope_video(
    model: ModelConfig,
    *,
    prompt: str,
    duration: int = 5,
    resolution: str | None = None,
    first_frame_data_url: str | None = None,
    last_frame_data_url: str | None = None,
    progress: object | None = None,
) -> bytes:
    """
    提交万相 video-synthesis 任务并轮询，返回 mp4 字节。

    ``first_frame_data_url`` / ``last_frame_data_url``：图生视频首帧、首尾帧（data URL 或公网 URL）。
    """
    api_key = require_api_key(model)
    api_base = dashscope_api_base(model)
    url = f"{api_base}/services/aigc/video-generation/video-synthesis"

    wan_model = model.model_name or "wan2.1-t2v-plus"
    if (first_frame_data_url or last_frame_data_url) and "i2v" not in wan_model and "t2v" in wan_model:
        wan_model = wan_model.replace("t2v", "i2v")

    input_body: dict[str, Any] = {"prompt": prompt}
    media = _build_media(first_frame_data_url, last_frame_data_url)
    if media:
        input_body["media"] = media

    body = {
        "model": wan_model,
        "input": input_body,
        "parameters": _video_parameters(model, duration=duration, resolution=resolution or DEFAULT_VIDEO_RESOLUTION),
    }

    extra = model.extra or {}
    poll_interval = positive_float(extra.get("poll_interval_sec"), DEFAULT_POLL_INTERVAL_SEC)
    poll_timeout = positive_float(extra.get("poll_timeout_sec"), DEFAULT_POLL_TIMEOUT_SEC)

    async with httpx.AsyncClient(timeout=HTTP_DEFAULT_TIMEOUT_SEC) as client:
        submit = await client.post(url, headers=dashscope_headers(api_key), json=body)
    if submit.status_code >= 400:
        raise AppError(f"万相生视频提交失败 ({submit.status_code}): {submit.text[:500]}", status_code=502)

    try:
        task = submit.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError(f"万相生视频提交返回非 JSON: {submit.text[:200]}", status_code=502) from exc
    if not isinstance(task, dict):
        raise AppError("万相生视频提交返回结构异常", status_code=502)
    # 厂商出错时 ``output`` 可能是字符串，此时退回整个 body（task_id 也可能在顶层）
    output = task.get("output")
    output = output if isinstance(output, dict) else task
    task_id = output.get("task_id") or task.get("task_id")
    if not task_id:
        video_url = output.get("video_url") or task.get("video_url")
        if video_url:
            return await download_remote_bytes(str(video_url))
        raise AppError("万相生视频未返回 task_id", status_code=502)

    on_poll = progress.update if progress and hasattr(progress, "update") else None
    should_cancel = progress.is_cancelled if progress and hasattr(progress, "is_cancelled") else None

    final = await poll_dashscope_task(
        api_key,
        api_base,
        str(task_id),
        poll_interval_sec=poll_interval,
        poll_timeout_sec=poll_timeout,
        success_label="生视频",
        on_poll=on_poll,
        should_cancel=should_cancel,
    )
    if on_poll:
        await on_poll(92, "下载视频中…")
    video_url = extract_video_url(final)
    return await download_remote_bytes(video_url)
