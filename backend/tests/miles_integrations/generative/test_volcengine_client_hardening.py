"""三角色厂商客户端（万相 / 豆包）响应解析加固的回归测试。

与 ``test_dashscope_vendor_hardening.py`` 对应：锁住非 JSON、非对象结构、
轮询间隔被配成 0/脏值时不能 500 或除零。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import AppError, BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_integrations.generative.jobs.errors import GenerativeJobCancelled
from miles_integrations.generative.vendor_http import coerce_dict, parse_json_response, positive_float
from miles_integrations.generative.volcengine_client import (
    extract_volcengine_video_url,
    normalize_volcengine_resolution,
    poll_volcengine_video_task,
    require_volcengine_api_key,
    volcengine_api_base,
    volcengine_headers,
    volcengine_poll_url,
    volcengine_submit_url,
)

VOLC_PATH = "miles_integrations.generative.volcengine_client.httpx.AsyncClient"


def _resp(payload: Any = None, *, status_code: int = 200, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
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
        "name": "豆包",
        "provider": "doubao",
        "model_name": "seedance",
        "vendor": ModelVendor.DOUBAO.value,
        "model_type": ModelCapabilityType.VIDEO_GEN.value,
        "api_key_encrypted": "ak-secret",
        "extra": {},
    }
    defaults.update(kwargs)
    return ModelConfig(**defaults)


# ---------------------------------------------------------------- vendor_http


def test_coerce_dict_and_positive_float():
    assert coerce_dict({"a": 1}) == {"a": 1}
    assert coerce_dict("x") == {}
    assert positive_float(None, 3.0) == 3.0
    assert positive_float("", 3.0) == 3.0
    assert positive_float("2.5", 3.0) == 2.5
    assert positive_float("abc", 3.0) == 3.0
    assert positive_float(0, 3.0) == 3.0
    assert positive_float(-1, 3.0) == 3.0


def test_parse_json_response_error_paths():
    with pytest.raises(AppError, match="返回非 JSON") as ei:
        parse_json_response(_resp(ValueError("x"), text="<html/>"), label="查询", vendor="豆包")
    assert ei.value.status_code == 502

    with pytest.raises(AppError, match="查询返回结构异常"):
        parse_json_response(_resp([1]), label="查询")

    # 无 vendor 前缀时只打 label
    with pytest.raises(AppError, match=r"^轮询返回非 JSON"):
        parse_json_response(_resp(ValueError("x")), label="轮询")


# ---------------------------------------------------------------- 豆包基础件


def test_api_base_and_headers():
    assert volcengine_api_base(_model(api_base="https://ark/x/")) == "https://ark/x"
    assert volcengine_api_base(_model(api_base=None)).startswith("https://ark")
    assert volcengine_headers("ak")["Authorization"] == "Bearer ak"


def test_submit_and_poll_urls_normalize_leading_slash():
    assert volcengine_submit_url(_model(extra={"video_submit_path": "custom/tasks"})).endswith("/custom/tasks")
    assert volcengine_submit_url(_model()).endswith("/contents/generations/tasks")
    assert volcengine_poll_url(_model(extra={"video_poll_path": "p/{task_id}"}), "t-1").endswith("/p/t-1")
    assert volcengine_poll_url(_model(), "t-2").endswith("/contents/generations/tasks/t-2")


def test_require_api_key_reads_encrypted_column():
    assert require_volcengine_api_key(_model()) == "ak-secret"
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        require_volcengine_api_key(_model(api_key_encrypted=None))


def test_normalize_resolution():
    assert normalize_volcengine_resolution("720P") == "720p"
    assert normalize_volcengine_resolution("1080p") == "1080p"
    assert normalize_volcengine_resolution("") == "720p"
    assert normalize_volcengine_resolution("4K") == "4K"


def test_extract_video_url_variants():
    assert extract_volcengine_video_url({"content": {"video_url": "https://v"}}) == "https://v"
    assert extract_volcengine_video_url({"video_url": "https://flat"}) == "https://flat"
    # content 是字符串时不能 AttributeError
    with pytest.raises(AppError, match="未返回 video_url") as ei:
        extract_volcengine_video_url({"content": "error"})
    assert ei.value.status_code == 502


# ---------------------------------------------------------------- 轮询


@pytest.mark.asyncio
async def test_poll_succeeds_with_progress():
    ticks: list[int] = []

    async def on_poll(pct: int, _msg: str) -> None:
        ticks.append(pct)

    client = _client(get=_resp({"status": "SUCCEEDED", "content": {"video_url": "u"}}))
    with patch(VOLC_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        data = await poll_volcengine_video_task(_model(), "ak", "t-1", poll_interval_sec=1, poll_timeout_sec=10, on_poll=on_poll)
    assert data["status"] == "SUCCEEDED"
    assert ticks


@pytest.mark.asyncio
async def test_poll_terminal_failures():
    for status in ("failed", "cancelled", "canceled", "expired"):
        client = _client(get=_resp({"status": status, "error": "boom"}))
        with patch(VOLC_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
            with pytest.raises(AppError, match="boom") as ei:
                await poll_volcengine_video_task(_model(), "ak", "t", poll_interval_sec=1, poll_timeout_sec=5)
        assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_poll_fail_without_message_uses_status():
    client = _client(get=_resp({"status": "failed"}))
    with patch(VOLC_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="failed"):
            await poll_volcengine_video_task(_model(), "ak", "t", poll_interval_sec=1, poll_timeout_sec=5)


@pytest.mark.asyncio
async def test_poll_http_error_is_502():
    client = _client(get=_resp(status_code=500, text="oops"))
    with patch(VOLC_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="查询失败") as ei:
            await poll_volcengine_video_task(_model(), "ak", "t", poll_interval_sec=1, poll_timeout_sec=5)
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_poll_non_json_is_502_not_500():
    """回归：网关返回 HTML 时 ``poll.json()`` 抛 ValueError，曾冒成 500。"""
    client = _client(get=_resp(ValueError("x"), text="<html/>"))
    with patch(VOLC_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="豆包生视频查询返回非 JSON") as ei:
            await poll_volcengine_video_task(_model(), "ak", "t", poll_interval_sec=1, poll_timeout_sec=5)
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_poll_zero_interval_does_not_divide_by_zero():
    """回归：``poll_interval_sec=0`` 曾让 ``timeout / interval`` 抛 ZeroDivisionError。"""
    client = _client(get=_resp({"status": "running"}))
    with patch(VOLC_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="超时") as ei:
            await poll_volcengine_video_task(_model(), "ak", "t", poll_interval_sec=0, poll_timeout_sec=0)
    assert ei.value.status_code == 504


@pytest.mark.asyncio
async def test_poll_cancel_short_circuits():
    async def should_cancel() -> bool:
        return True

    client = _client(get=_resp({}))
    with patch(VOLC_PATH, return_value=client):
        with pytest.raises(GenerativeJobCancelled):
            await poll_volcengine_video_task(_model(), "ak", "t", should_cancel=should_cancel)
    client.get.assert_not_awaited()
