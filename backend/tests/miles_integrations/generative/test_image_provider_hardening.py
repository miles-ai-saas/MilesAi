"""生图 Provider（OpenAI 兼容 / 豆包）响应解析加固回归测试。

锁住三类厂商侧脏返回：非 JSON 体、``data`` 不是数组、元素不是对象。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import AppError, BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_integrations.generative.image.providers.openai_images import generate_openai_images
from miles_integrations.generative.image.providers.volcengine_image import generate_volcengine_image
from miles_integrations.generative.vendor_http import (
    coerce_int,
    image_result_items,
)

OPENAI_PATH = "miles_integrations.generative.image.providers.openai_images.httpx.AsyncClient"
VOLC_PATH = "miles_integrations.generative.image.providers.volcengine_image.httpx.AsyncClient"


def _resp(payload: Any = None, *, status_code: int = 200, content: bytes = b"", text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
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


def _model(vendor: str, **kwargs: Any) -> ModelConfig:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "name": "生图模型",
        "provider": vendor,
        "model_name": "dall-e-3",
        "vendor": ModelVendor(vendor).value,
        "model_type": ModelCapabilityType.IMAGE_GEN.value,
        "api_key_encrypted": "sk-secret",
        "extra": {},
    }
    defaults.update(kwargs)
    return ModelConfig(**defaults)


# ---------------------------------------------------------------- 共享解析件


def test_coerce_int_handles_llm_style_values():
    assert coerce_int("2", 1) == 2
    assert coerce_int(" 3 ", 1) == 3
    assert coerce_int("两张", 1) == 1
    assert coerce_int(2.9, 1) == 2
    assert coerce_int(None, 1) == 1
    assert coerce_int(True, 1) == 1
    assert coerce_int([1], 1) == 1


def test_image_result_items_accepts_only_dict_elements():
    assert image_result_items({"data": [{"a": 1}, "x", 2]}) == [{"a": 1}]
    assert image_result_items({"results": [{"b": 2}]}) == [{"b": 2}]
    assert image_result_items({"images": [{"c": 3}]}) == [{"c": 3}]
    assert image_result_items({"data": {"not": "list"}}) == []
    assert image_result_items({"data": "str"}) == []
    assert image_result_items(None) == []
    assert image_result_items({"other": []}) == []


# ---------------------------------------------------------------- OpenAI 兼容


@pytest.mark.asyncio
async def test_openai_rejects_missing_key_and_reference_image():
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await generate_openai_images(_model("openai", api_key_encrypted=None), prompt="p", size="1024x1024")
    with pytest.raises(BadRequestError, match="不支持图生图"):
        await generate_openai_images(_model("openai"), prompt="p", size="1024x1024", reference_image_data_url="data:image/png;base64,AA")


@pytest.mark.asyncio
async def test_openai_clamps_non_numeric_n():
    client = _client(post=_resp({"data": [{"b64_json": "aGk="}]}))
    with patch(OPENAI_PATH, return_value=client):
        await generate_openai_images(_model("openai"), prompt="p", size="1024x1024", n="三张")  # type: ignore[arg-type]
    assert client.post.await_args.kwargs["json"]["n"] == 1


@pytest.mark.asyncio
async def test_openai_submit_error_is_502():
    client = _client(post=_resp(status_code=429, text="quota"))
    with patch(OPENAI_PATH, return_value=client):
        with pytest.raises(AppError, match="生图 API 失败") as ei:
            await generate_openai_images(_model("openai"), prompt="p", size="1024x1024")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_openai_non_json_and_non_dict_data_are_502():
    bad_json = _client(post=_resp(ValueError("x"), text="<html/>"))
    with patch(OPENAI_PATH, return_value=bad_json):
        with pytest.raises(AppError, match="返回非 JSON"):
            await generate_openai_images(_model("openai"), prompt="p", size="1024x1024")

    # data 是对象/字符串：此前会迭代出 key/字符或在 len 上崩
    for payload in ({"data": {"a": 1}}, {"data": "oops"}, {"data": []}):
        client = _client(post=_resp(payload))
        with patch(OPENAI_PATH, return_value=client):
            with pytest.raises(AppError, match="返回为空") as ei:
                await generate_openai_images(_model("openai"), prompt="p", size="1024x1024")
        assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_openai_downloads_url_results_and_skips_empty():
    payload = {"data": [{"url": "https://cdn/a.png"}, {"url": "https://cdn/b.png"}, {"b64_json": "!!bad!!"}]}

    async def get(url: str, **_kwargs: Any) -> MagicMock:
        return _resp(content=b"" if url.endswith("b.png") else b"png")

    client = _client(post=_resp(payload))
    client.get = AsyncMock(side_effect=get)
    with patch(OPENAI_PATH, return_value=client):
        assert await generate_openai_images(_model("openai"), prompt="p", size="1024x1024") == [b"png"]


@pytest.mark.asyncio
async def test_openai_url_download_failure_is_502():
    client = _client(post=_resp({"data": [{"url": "https://cdn/a.png"}]}), get=_resp(status_code=404))
    with patch(OPENAI_PATH, return_value=client):
        with pytest.raises(AppError, match="下载生成图片失败") as ei:
            await generate_openai_images(_model("openai"), prompt="p", size="1024x1024")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_openai_all_items_unusable_is_502():
    client = _client(post=_resp({"data": [{"b64_json": "!!!bad!!!"}, {"nothing": 1}]}))
    with patch(OPENAI_PATH, return_value=client):
        with pytest.raises(AppError, match="未返回可用图片数据"):
            await generate_openai_images(_model("openai"), prompt="p", size="1024x1024")


# ---------------------------------------------------------------- 豆包生图


@pytest.mark.asyncio
async def test_volcengine_seededit_requires_reference():
    with pytest.raises(BadRequestError, match="需提供参考图"):
        await generate_volcengine_image(_model("doubao", model_name="doubao-seededit-3"), prompt="p", size="1024x1024")


@pytest.mark.asyncio
async def test_volcengine_clamps_n_and_uses_adaptive_for_reference():
    client = _client(post=_resp({"data": [{"b64_json": "aGk="}]}))
    with patch(VOLC_PATH, return_value=client):
        blobs = await generate_volcengine_image(
            _model("doubao"),
            prompt="p",
            size="1024x1024",
            n="十张",  # type: ignore[arg-type]
            reference_image_data_url="data:image/png;base64,AA",
        )
    assert blobs == [b"hi"]
    assert client.post.await_count == 1
    body = client.post.await_args.kwargs["json"]
    assert body["size"] == "adaptive"
    assert body["image"] == "data:image/png;base64,AA"


@pytest.mark.asyncio
async def test_volcengine_first_call_error_is_502():
    client = _client(post=_resp(status_code=400, text="bad model"))
    with patch(VOLC_PATH, return_value=client):
        with pytest.raises(AppError, match="豆包生图失败") as ei:
            await generate_volcengine_image(_model("doubao"), prompt="p", size="1024x1024")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_volcengine_later_call_error_is_skipped():
    """第 2..n 次失败只记日志继续，避免整批作废。"""
    ok = _resp({"data": [{"b64_json": "aGk="}]})
    bad = _resp(status_code=500, text="flaky")
    client = _client()
    client.post = AsyncMock(side_effect=[ok, bad])
    with patch(VOLC_PATH, return_value=client):
        blobs = await generate_volcengine_image(_model("doubao"), prompt="p", size="1024x1024", n=2)
    assert blobs == [b"hi"]


@pytest.mark.asyncio
async def test_volcengine_non_json_and_non_list_data():
    bad_json = _client(post=_resp(ValueError("x"), text="<html/>"))
    with patch(VOLC_PATH, return_value=bad_json):
        with pytest.raises(AppError, match="豆包生图返回非 JSON"):
            await generate_volcengine_image(_model("doubao"), prompt="p", size="1024x1024")

    for payload in ({"data": "oops"}, {"data": {"a": 1}}, {"data": []}):
        client = _client(post=_resp(payload))
        with patch(VOLC_PATH, return_value=client):
            with pytest.raises(AppError, match="未返回可用图片数据") as ei:
                await generate_volcengine_image(_model("doubao"), prompt="p", size="1024x1024")
        assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_volcengine_url_results_and_empty_body():
    payload = {"data": [{"url": "https://cdn/a.png"}, {"url": "https://cdn/b.png"}]}

    async def get(url: str, **_kwargs: Any) -> MagicMock:
        return _resp(status_code=404) if url.endswith("a.png") else _resp(content=b"")

    client = _client(post=_resp(payload))
    client.get = AsyncMock(side_effect=get)
    with patch(VOLC_PATH, return_value=client):
        with pytest.raises(AppError, match="未返回可用图片数据"):
            await generate_volcengine_image(_model("doubao"), prompt="p", size="1024x1024")


@pytest.mark.asyncio
async def test_volcengine_url_result_is_downloaded():
    client = _client(post=_resp({"data": [{"url": "https://cdn/a.png"}]}), get=_resp(content=b"png"))
    with patch(VOLC_PATH, return_value=client):
        assert await generate_volcengine_image(_model("doubao"), prompt="p", size="1024x1024") == [b"png"]


@pytest.mark.asyncio
async def test_volcengine_text_to_image_size_mapping():
    client = _client(post=_resp({"data": [{"b64_json": "aGk="}]}))
    with patch(VOLC_PATH, return_value=client):
        await generate_volcengine_image(_model("doubao"), prompt="p", size="1280x720")
    assert client.post.await_args.kwargs["json"]["size"] == "2K"
