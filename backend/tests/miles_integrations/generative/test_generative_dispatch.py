"""生成类派发层（image / video / tts service）与请求偏好 ContextVar。"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_integrations.generative.image.service import generate_image_bytes
from miles_integrations.generative.registry import resolve_invoke_mode
from miles_integrations.generative.request_prefs import (
    clear_generative_request_prefs,
    get_request_allow_collage,
    get_request_image_n,
    resolve_image_n,
    set_generative_request_prefs,
)
from miles_integrations.generative.tts.service import generate_tts_bytes
from miles_integrations.generative.video.service import generate_video_bytes

IMAGE_SVC = "miles_integrations.generative.image.service"
VIDEO_SVC = "miles_integrations.generative.video.service"
TTS_SVC = "miles_integrations.generative.tts.service"


def _model(vendor: str, capability: str, **kwargs: Any) -> ModelConfig:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "name": "模型",
        "provider": vendor,
        "model_name": "m",
        "vendor": ModelVendor(vendor).value,
        "model_type": capability,
        "api_key_encrypted": "sk",
        "extra": {},
    }
    defaults.update(kwargs)
    return ModelConfig(**defaults)


# ---------------------------------------------------------------- request_prefs


def test_request_prefs_roundtrip_and_clear():
    clear_generative_request_prefs()
    assert get_request_image_n() is None
    assert get_request_allow_collage() is False

    set_generative_request_prefs(image_n=3, allow_collage=True)
    assert get_request_image_n() == 3
    assert get_request_allow_collage() is True

    clear_generative_request_prefs()
    assert get_request_image_n() is None
    assert get_request_allow_collage() is False


def test_resolve_image_n_prefers_request_preset():
    clear_generative_request_prefs()
    set_generative_request_prefs(image_n=2)
    try:
        assert resolve_image_n(4) == 2
        assert resolve_image_n(None) == 2
    finally:
        clear_generative_request_prefs()


def test_resolve_image_n_falls_back_to_llm_value_then_clamps():
    clear_generative_request_prefs()
    assert resolve_image_n("3") == 3
    assert resolve_image_n("两张") == 1
    assert resolve_image_n(99) == 4
    assert resolve_image_n(0) == 1
    assert resolve_image_n(None, fallback=2) == 2
    assert resolve_image_n(None, fallback="bad") == 1  # type: ignore[arg-type]


def test_resolve_image_n_tolerates_dirty_preset():
    """输入区把张数写成非数字时视为未设置，退回 LLM 值。"""
    clear_generative_request_prefs()
    set_generative_request_prefs(image_n="abc")  # type: ignore[arg-type]
    try:
        assert resolve_image_n(3) == 3
    finally:
        clear_generative_request_prefs()


# ---------------------------------------------------------------- registry


def test_resolve_invoke_mode_explicit_and_unknown_capability():
    model = _model("qwen", "other", extra={"invoke_mode": "  dashscope_t2i  "})
    assert resolve_invoke_mode(model, capability="other") == "dashscope_t2i"
    assert resolve_invoke_mode(_model("qwen", "other"), capability="unknown") == ""


def test_default_invoke_modes_per_vendor():
    from miles_integrations.generative.registry import (
        default_image_invoke_mode,
        default_tts_invoke_mode,
        default_video_invoke_mode,
    )

    img = ModelCapabilityType.IMAGE_GEN.value
    vid = ModelCapabilityType.VIDEO_GEN.value
    assert default_image_invoke_mode(_model("qwen", img)) == "dashscope_t2i"
    assert default_image_invoke_mode(_model("doubao", img)) == "volcengine_image"
    assert default_image_invoke_mode(_model("openai", img)) == "openai_images"
    assert default_video_invoke_mode(_model("doubao", vid)) == "volcengine_video"
    assert default_video_invoke_mode(_model("openai", vid)) == "dashscope_t2v"
    assert default_tts_invoke_mode(_model("qwen", ModelCapabilityType.TTS.value)) == "dashscope_tts"


# ---------------------------------------------------------------- image service


@pytest.mark.asyncio
async def test_image_service_dispatches_by_vendor():
    model = _model("doubao", ModelCapabilityType.IMAGE_GEN.value)
    provider = AsyncMock(return_value=[b"img"])
    with patch.dict(f"{IMAGE_SVC}.IMAGE_PROVIDERS", {"volcengine_image": provider}, clear=False):
        assert await generate_image_bytes(model, prompt="p", size="1024x1024", n=2) == [b"img"]
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_image_service_filters_kwargs_by_signature():
    """Provider 只接受部分参数时，多余参数不能触发 TypeError。"""

    async def _provider(model: ModelConfig, *, prompt: str) -> list[bytes]:
        return [prompt.encode()]

    model = _model("qwen", ModelCapabilityType.IMAGE_GEN.value, extra={"invoke_mode": "custom"})
    with patch.dict(f"{IMAGE_SVC}.IMAGE_PROVIDERS", {"custom": _provider}, clear=False):
        assert await generate_image_bytes(
            model,
            prompt="p",
            size="1024x1024",
            n=2,
            reference_image_data_url="ref",
            progress=object(),
        ) == [b"p"]


@pytest.mark.asyncio
async def test_image_service_resolves_legacy_aliases():
    model = _model("other", ModelCapabilityType.IMAGE_GEN.value, extra={"invoke_mode": "dalle"})
    provider = AsyncMock(return_value=[b"img"])
    with patch.dict(f"{IMAGE_SVC}.IMAGE_PROVIDERS", {"openai_images": provider}, clear=False):
        await generate_image_bytes(model, prompt="p", size="1024x1024", n=1)
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_image_service_unknown_mode_is_bad_request():
    model = _model("qwen", ModelCapabilityType.IMAGE_GEN.value, extra={"invoke_mode": "nope"})
    with pytest.raises(BadRequestError, match="不支持的生图 invoke_mode"):
        await generate_image_bytes(model, prompt="p", size="1024x1024", n=1)


@pytest.mark.asyncio
async def test_image_service_ignores_uninspectable_provider_signature():
    """某些 C 扩展/内建可调用对象 inspect 会抛错，此时按全参数传入。"""
    model = _model("qwen", ModelCapabilityType.IMAGE_GEN.value, extra={"invoke_mode": "weird"})
    provider = AsyncMock(return_value=[b"img"])
    with (
        patch.dict(f"{IMAGE_SVC}.IMAGE_PROVIDERS", {"weird": provider}, clear=False),
        patch("inspect.signature", side_effect=ValueError("builtin")),
    ):
        assert await generate_image_bytes(model, prompt="p", size="1024x1024", n=1) == [b"img"]
    kwargs = provider.await_args.kwargs
    assert kwargs["prompt"] == "p" and kwargs["size"] == "1024x1024"


# ---------------------------------------------------------------- video service


@pytest.mark.asyncio
async def test_video_service_dispatches_each_vendor():
    qwen = _model("qwen", ModelCapabilityType.VIDEO_GEN.value)
    doubao = _model("doubao", ModelCapabilityType.VIDEO_GEN.value)
    dash = AsyncMock(return_value=b"mp4")
    volc = AsyncMock(return_value=b"mp4")

    with patch(f"{VIDEO_SVC}.generate_dashscope_video", dash):
        assert await generate_video_bytes(qwen, prompt="p") == b"mp4"
    dash.assert_awaited_once()

    with patch(f"{VIDEO_SVC}.generate_volcengine_video", volc):
        assert await generate_video_bytes(doubao, prompt="p", duration=8) == b"mp4"
    assert volc.await_args.kwargs["duration"] == 8


@pytest.mark.asyncio
async def test_video_service_unknown_mode_is_bad_request():
    model = _model("qwen", ModelCapabilityType.VIDEO_GEN.value, extra={"invoke_mode": "nope"})
    with pytest.raises(BadRequestError, match="不支持的生视频 invoke_mode"):
        await generate_video_bytes(model, prompt="p")


# ---------------------------------------------------------------- tts service


@pytest.mark.asyncio
async def test_tts_service_dispatches_default_mode():
    model = _model("qwen", ModelCapabilityType.TTS.value)
    provider = AsyncMock(return_value=b"wav")
    with patch(f"{TTS_SVC}.generate_dashscope_tts", provider):
        assert await generate_tts_bytes(model, text="hi", voice="v", speech_rate=1.2) == b"wav"
    assert provider.await_args.kwargs == {"text": "hi", "voice": "v", "speech_rate": 1.2}


@pytest.mark.asyncio
async def test_tts_service_unknown_mode_is_bad_request():
    model = _model("qwen", ModelCapabilityType.TTS.value, extra={"invoke_mode": "azure"})
    with pytest.raises(BadRequestError, match="不支持的 TTS invoke_mode"):
        await generate_tts_bytes(model, text="hi")
