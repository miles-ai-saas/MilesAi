"""万相/DashScope 厂商响应解析加固后的回归测试。

覆盖四类真实故障：
1. TTS Provider 读了不存在的 ``model.api_key`` / ``model.model_id`` → AttributeError 500；
2. 网关返回 HTML/空体时 ``resp.json()`` 抛 ValueError → 500；
3. 参数错误时 ``output`` 是字符串，``.get()`` 抛 AttributeError → 500；
4. 运营后台把 ``video_duration`` 写成 ``"5s"`` 时 ``int()`` 抛 ValueError → 500。
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import AppError, BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_integrations.generative.dashscope_client import (
    coerce_dict,
    dashscope_api_base,
    dashscope_headers,
    download_remote_bytes,
    extract_video_url,
    parse_json_response,
    poll_dashscope_task,
    require_api_key,
)
from miles_integrations.generative.image.providers.dashscope_t2i import generate_dashscope_t2i
from miles_integrations.generative.jobs.errors import GenerativeJobCancelled
from miles_integrations.generative.tts.providers.dashscope_tts import generate_dashscope_tts
from miles_integrations.generative.video.providers.dashscope_wan import (
    _build_media,
    _video_parameters,
    generate_dashscope_video,
)

T2I_PATH = "miles_integrations.generative.image.providers.dashscope_t2i.httpx.AsyncClient"
WAN_PATH = "miles_integrations.generative.video.providers.dashscope_wan.httpx.AsyncClient"
TTS_PATH = "miles_integrations.generative.tts.providers.dashscope_tts.httpx.AsyncClient"
CLIENT_PATH = "miles_integrations.generative.dashscope_client.httpx.AsyncClient"


# ---------------------------------------------------------------- helpers


def _model(capability: str, **kwargs: Any) -> ModelConfig:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "name": "厂商模型",
        "provider": "qwen",
        "model_name": "wanx-v1",
        "model_code": "wanx-v1",
        "vendor": ModelVendor.QWEN.value,
        "model_type": capability,
        "api_key_encrypted": "sk-secret",
        "extra": {},
    }
    defaults.update(kwargs)
    return ModelConfig(**defaults)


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


def _client(*, post: Any = None, get: Any = None) -> AsyncMock:
    client = AsyncMock()
    client.post = AsyncMock(return_value=post)
    client.get = AsyncMock(return_value=get)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


# ---------------------------------------------------------------- dashscope_client 基础件


def test_coerce_dict_only_accepts_dict():
    assert coerce_dict({"a": 1}) == {"a": 1}
    assert coerce_dict("InvalidParameter") == {}
    assert coerce_dict(None) == {}
    assert coerce_dict([1, 2]) == {}


def test_parse_json_response_rejects_non_json_and_non_dict():
    with pytest.raises(AppError, match="返回非 JSON") as ei:
        parse_json_response(_resp(ValueError("bad"), text="<html>502</html>"), label="查询")
    assert ei.value.status_code == 502

    with pytest.raises(AppError, match="结构异常"):
        parse_json_response(_resp(["a"]), label="查询")


def test_parse_json_response_accepts_vendor_label():
    with pytest.raises(AppError, match="DashScope TTS 合成返回非 JSON"):
        parse_json_response(_resp(ValueError("x")), label="合成", vendor="DashScope TTS ")


def test_dashscope_api_base_prefers_model_override():
    assert dashscope_api_base(_model("image_gen", api_base="https://x/api/v1/")) == "https://x/api/v1"
    assert dashscope_api_base(_model("image_gen", api_base=None)).startswith("https://dashscope")


def test_dashscope_headers_async_toggle():
    assert dashscope_headers("sk")["X-DashScope-Async"] == "enable"
    assert "X-DashScope-Async" not in dashscope_headers("sk", async_enable=False)


def test_require_api_key_reads_encrypted_column():
    """回归：TTS 曾读 ``model.api_key``（不存在），这里锁定正确的列名。"""
    assert require_api_key(_model("tts")) == "sk-secret"
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        require_api_key(_model("tts", api_key_encrypted=None))


def test_extract_video_url_variants():
    assert extract_video_url({"output": {"video_url": "https://v.mp4"}}) == "https://v.mp4"
    assert extract_video_url({"video_url": "https://flat.mp4"}) == "https://flat.mp4"
    # 参数错误时 output 是字符串：不能 AttributeError，应报「未返回」
    with pytest.raises(AppError, match="未返回 video_url") as ei:
        extract_video_url({"output": "InvalidParameter"})
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_download_remote_bytes_ok_and_failure():
    ok = _client(get=_resp(content=b"mp4"))
    with patch(CLIENT_PATH, return_value=ok):
        assert await download_remote_bytes("https://v.mp4") == b"mp4"

    bad = _client(get=_resp(status_code=403))
    with patch(CLIENT_PATH, return_value=bad):
        with pytest.raises(AppError, match="下载生成文件失败") as ei:
            await download_remote_bytes("https://v.mp4")
    assert ei.value.status_code == 502


# ---------------------------------------------------------------- poll_dashscope_task


@pytest.mark.asyncio
async def test_poll_succeeds_and_reports_progress():
    ticks: list[tuple[int, str]] = []

    async def on_poll(pct: int, msg: str) -> None:
        ticks.append((pct, msg))

    client = _client(get=_resp({"output": {"task_status": "SUCCEEDED", "video_url": "u"}}))
    with patch(CLIENT_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        data = await poll_dashscope_task(
            "sk",
            "https://api",
            "task-1",
            poll_interval_sec=1,
            poll_timeout_sec=10,
            success_label="生视频",
            on_poll=on_poll,
        )
    assert data["output"]["task_status"] == "SUCCEEDED"
    assert ticks and "生视频" in ticks[0][1]


@pytest.mark.asyncio
async def test_poll_failed_and_canceled():
    for status in ("FAILED", "CANCELED"):
        client = _client(get=_resp({"output": {"task_status": status, "message": "boom"}}))
        with patch(CLIENT_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
            with pytest.raises(AppError, match="boom") as ei:
                await poll_dashscope_task("sk", "https://api", "t", poll_interval_sec=1, poll_timeout_sec=5)
            assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_poll_failed_without_message_falls_back_to_status():
    client = _client(get=_resp({"output": "InvalidParameter", "task_status": "FAILED"}))
    with patch(CLIENT_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="FAILED"):
            await poll_dashscope_task("sk", "https://api", "t", poll_interval_sec=1, poll_timeout_sec=5)


@pytest.mark.asyncio
async def test_poll_http_error_is_502():
    client = _client(get=_resp(status_code=500, text="oops"))
    with patch(CLIENT_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="查询失败") as ei:
            await poll_dashscope_task("sk", "https://api", "t", poll_interval_sec=1, poll_timeout_sec=5)
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_poll_non_json_is_502_not_500():
    """回归：网关返回 HTML 时 ``poll.json()`` 抛 ValueError，曾冒成 500。"""
    client = _client(get=_resp(ValueError("not json"), text="<html>bad gateway</html>"))
    with patch(CLIENT_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="返回非 JSON") as ei:
            await poll_dashscope_task("sk", "https://api", "t", poll_interval_sec=1, poll_timeout_sec=5)
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_poll_times_out_and_respects_zero_interval():
    client = _client(get=_resp({"output": {"task_status": "RUNNING"}}))
    with (
        patch(CLIENT_PATH, return_value=client),
        patch("asyncio.sleep", new=AsyncMock()),
    ):
        with pytest.raises(AppError, match="超时") as ei:
            await poll_dashscope_task("sk", "https://api", "t", poll_interval_sec=0, poll_timeout_sec=0)
    assert ei.value.status_code == 504


@pytest.mark.asyncio
async def test_poll_short_circuits_on_cancel():
    async def should_cancel() -> bool:
        return True

    client = _client(get=_resp({}))
    with patch(CLIENT_PATH, return_value=client):
        with pytest.raises(GenerativeJobCancelled):
            await poll_dashscope_task("sk", "https://api", "t", should_cancel=should_cancel)
    client.get.assert_not_awaited()


# ---------------------------------------------------------------- 万相生视频


def test_video_parameters_ignore_dirty_extra_values():
    """回归：``video_duration="5s"`` 曾让 ``int()`` 抛 ValueError 直接 500。"""
    params = _video_parameters(
        _model("video_gen", extra={"video_duration": "5s", "video_resolution": "1080P"}),
        duration=8,
        resolution="",
    )
    assert params["duration"] == 8
    assert params["resolution"] == "1080P"


def test_video_parameters_use_positive_extra_duration():
    params = _video_parameters(_model("video_gen", extra={"video_duration": 10}), duration=5, resolution="720P")
    assert params["duration"] == 10
    assert params["resolution"] == "720P"


def test_build_media_requires_first_frame_when_last_given():
    with pytest.raises(BadRequestError, match="首尾帧"):
        _build_media(None, "data:image/png;base64,LAST")
    assert _build_media(None, None) == []
    assert _build_media("F", "L") == [
        {"type": "first_frame", "url": "F"},
        {"type": "last_frame", "url": "L"},
    ]


@pytest.mark.asyncio
async def test_video_submit_http_error_is_502():
    client = _client(post=_resp(status_code=400, text="invalid model"))
    with patch(WAN_PATH, return_value=client):
        with pytest.raises(AppError, match="提交失败") as ei:
            await generate_dashscope_video(_model("video_gen"), prompt="p")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_video_submit_non_json_is_502():
    client = _client(post=_resp(ValueError("x"), text="<html/>"))
    with patch(WAN_PATH, return_value=client):
        with pytest.raises(AppError, match="返回非 JSON") as ei:
            await generate_dashscope_video(_model("video_gen"), prompt="p")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_video_submit_non_dict_is_502():
    client = _client(post=_resp(["not-a-dict"]))
    with patch(WAN_PATH, return_value=client):
        with pytest.raises(AppError, match="结构异常"):
            await generate_dashscope_video(_model("video_gen"), prompt="p")


@pytest.mark.asyncio
async def test_video_output_string_still_finds_top_level_task_id():
    """参数错误时 ``output`` 是字符串；task_id 若在顶层仍应继续轮询。"""
    submit = _resp({"output": "InvalidParameter", "task_id": "t-1"})
    poll_ok = _resp({"output": {"task_status": "SUCCEEDED", "video_url": "https://cdn/v.mp4"}})
    download = _resp(content=b"mp4-bytes")
    client = _client(post=submit)
    client.get = AsyncMock(side_effect=[poll_ok, download])

    with patch(WAN_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        data = await generate_dashscope_video(
            _model("video_gen", extra={"poll_interval_sec": 1, "poll_timeout_sec": 10}),
            prompt="p",
        )
    assert data == b"mp4-bytes"


@pytest.mark.asyncio
async def test_video_inline_video_url_is_downloaded():
    client = _client(post=_resp({"output": {"video_url": "https://cdn/v.mp4"}}), get=_resp(content=b"inline"))
    with patch(WAN_PATH, return_value=client):
        assert await generate_dashscope_video(_model("video_gen"), prompt="p") == b"inline"


@pytest.mark.asyncio
async def test_video_without_task_id_nor_url_is_502():
    client = _client(post=_resp({"output": {"message": "bad"}}))
    with patch(WAN_PATH, return_value=client):
        with pytest.raises(AppError, match="未返回 task_id") as ei:
            await generate_dashscope_video(_model("video_gen"), prompt="p")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_video_progress_receives_download_tick():
    ticks: list[int] = []

    class Progress:
        async def update(self, pct: int, msg: str) -> None:
            ticks.append(pct)

        async def is_cancelled(self) -> bool:
            return False

    submit = _resp({"output": {"task_id": "t-1"}})
    poll_ok = _resp({"output": {"task_status": "SUCCEEDED", "video_url": "https://cdn/v.mp4"}})
    download = _resp(content=b"mp4")
    client = _client(post=submit)
    client.get = AsyncMock(side_effect=[poll_ok, download])

    with patch(WAN_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        await generate_dashscope_video(
            _model("video_gen", extra={"poll_interval_sec": 1, "poll_timeout_sec": 10}),
            prompt="p",
            progress=Progress(),
        )
    assert ticks[-1] == 92


@pytest.mark.asyncio
async def test_video_upgrades_t2v_model_name_for_first_frame():
    submit = _resp({"output": {"video_url": "https://cdn/v.mp4"}})
    client = _client(post=submit, get=_resp(content=b"mp4"))
    model = _model("video_gen", model_name="wan2.1-t2v-plus")
    with patch(WAN_PATH, return_value=client):
        await generate_dashscope_video(model, prompt="p", first_frame_data_url="data:image/png;base64,AA")

    body = client.post.await_args.kwargs["json"]
    assert body["model"] == "wan2.1-i2v-plus"
    assert body["input"]["media"][0]["type"] == "first_frame"


@pytest.mark.asyncio
async def test_video_dirty_poll_config_falls_back_to_defaults():
    """``poll_interval_sec`` 写脏时不能除零/负值。"""
    submit = _resp({"output": {"video_url": "https://cdn/v.mp4"}})
    client = _client(post=submit, get=_resp(content=b"mp4"))
    with patch(WAN_PATH, return_value=client):
        await generate_dashscope_video(
            _model("video_gen", extra={"poll_interval_sec": "abc", "poll_timeout_sec": -1}),
            prompt="p",
        )
    assert client.get.await_args.args[0] == "https://cdn/v.mp4"


# ---------------------------------------------------------------- 万相生图


@pytest.mark.asyncio
async def test_t2i_clamps_non_numeric_n():
    client = _client(post=_resp({"output": {"results": [{"b64_image": "aGk="}]}}))
    with patch(T2I_PATH, return_value=client):
        await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024", n="两张")  # type: ignore[arg-type]

    body = client.post.await_args.kwargs["json"]
    assert body["parameters"]["n"] == 1


@pytest.mark.asyncio
async def test_t2i_requires_api_key_and_reports_submit_error():
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await generate_dashscope_t2i(_model("image_gen", api_key_encrypted=None), prompt="猫", size="1024x1024")

    client = _client(post=_resp(status_code=429, text="quota exceeded"))
    with patch(T2I_PATH, return_value=client):
        with pytest.raises(AppError, match="万相生图失败") as ei:
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_t2i_reference_image_adds_repaint_parameters():
    client = _client(post=_resp({"output": {"results": [{"b64_image": "aGk="}]}}))
    with patch(T2I_PATH, return_value=client):
        await generate_dashscope_t2i(
            _model("image_gen"),
            prompt="猫",
            size="1024x1024",
            reference_image_data_url="data:image/png;base64,REF",
        )

    body = client.post.await_args.kwargs["json"]
    assert body["input"]["ref_image"] == "data:image/png;base64,REF"
    assert body["parameters"]["ref_strength"] == 0.85
    assert body["parameters"]["ref_mode"] == "repaint"


@pytest.mark.asyncio
async def test_t2i_submit_non_json_is_502():
    client = _client(post=_resp(ValueError("x"), text="<html/>"))
    with patch(T2I_PATH, return_value=client):
        with pytest.raises(AppError, match="返回非 JSON"):
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")


@pytest.mark.asyncio
async def test_t2i_poll_path_success_and_failure():
    submit = _resp({"output": {"task_id": "t-1"}})
    ok = _resp({"output": {"task_status": "SUCCEEDED", "results": [{"b64_image": "aGk="}]}})
    client = _client(post=submit)
    client.get = AsyncMock(return_value=ok)
    with patch(T2I_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        assert await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024") == [b"hi"]

    failed = _resp({"output": {"task_status": "FAILED", "message": "nsfw"}})
    client2 = _client(post=submit)
    client2.get = AsyncMock(return_value=failed)
    with patch(T2I_PATH, return_value=client2), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="nsfw"):
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")


@pytest.mark.asyncio
async def test_t2i_poll_http_error_and_non_json():
    submit = _resp({"output": {"task_id": "t-1"}})

    http_bad = _client(post=submit)
    http_bad.get = AsyncMock(return_value=_resp(status_code=502, text="bad"))
    with patch(T2I_PATH, return_value=http_bad), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="任务查询失败"):
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")

    json_bad = _client(post=submit)
    json_bad.get = AsyncMock(return_value=_resp(ValueError("x"), text="<html/>"))
    with patch(T2I_PATH, return_value=json_bad), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="返回非 JSON"):
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")


@pytest.mark.asyncio
async def test_t2i_poll_times_out():
    submit = _resp({"output": {"task_id": "t-1"}})
    client = _client(post=submit)
    client.get = AsyncMock(return_value=_resp({"output": {"task_status": "RUNNING"}}))
    with patch(T2I_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AppError, match="超时") as ei:
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")
    assert ei.value.status_code == 504


@pytest.mark.asyncio
async def test_t2i_cancel_during_poll():
    class Progress:
        async def is_cancelled(self) -> bool:
            return True

    submit = _resp({"output": {"task_id": "t-1"}})
    client = _client(post=submit)
    with patch(T2I_PATH, return_value=client), patch("asyncio.sleep", new=AsyncMock()):
        with pytest.raises(GenerativeJobCancelled):
            await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024", progress=Progress())


@pytest.mark.asyncio
async def test_t2i_results_must_be_list():
    """``results`` 是 dict/字符串时不能迭代出 key/字符后报「无图片」。"""
    for bad in ({"a": "b"}, "not-a-list"):
        client = _client(post=_resp({"output": {"results": bad}}))
        with patch(T2I_PATH, return_value=client):
            with pytest.raises(AppError, match="无图片数据") as ei:
                await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024")
        assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_t2i_top_level_results_are_accepted():
    client = _client(post=_resp({"results": [{"b64_json": "aGk="}]}))
    with patch(T2I_PATH, return_value=client):
        assert await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024") == [b"hi"]


@pytest.mark.asyncio
async def test_t2i_url_results_skip_failures_and_empty_bodies():
    payload = {
        "output": {
            "results": [
                {"url": "https://cdn/a.png"},
                {"url": "https://cdn/b.png"},
                {"url": "https://cdn/c.png"},
                {"b64_image": "!!!not-base64!!!"},
                "not-a-dict",
            ]
        }
    }

    async def get(url: str, **_kwargs: Any) -> MagicMock:
        if url.endswith("b.png"):
            return _resp(status_code=404)
        if url.endswith("c.png"):
            return _resp(content=b"")
        return _resp(content=b"png")

    client = _client(post=_resp(payload))
    client.get = AsyncMock(side_effect=get)
    with patch(T2I_PATH, return_value=client):
        assert await generate_dashscope_t2i(_model("image_gen"), prompt="猫", size="1024x1024") == [b"png"]


# ---------------------------------------------------------------- TTS


@pytest.mark.asyncio
async def test_tts_rejects_blank_and_oversized_text():
    with pytest.raises(BadRequestError, match="不能为空"):
        await generate_dashscope_tts(_model("tts"), text="   ")
    with pytest.raises(BadRequestError, match="最长 1000"):
        await generate_dashscope_tts(_model("tts"), text="字" * 1001)


@pytest.mark.asyncio
async def test_tts_requires_api_key():
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await generate_dashscope_tts(_model("tts", api_key_encrypted=None), text="你好")


@pytest.mark.asyncio
async def test_tts_sends_encrypted_key_and_model_name():
    """回归：曾读 ``model.api_key``/``model.model_id``（属性不存在）→ 每次调用 500。"""
    client = _client(post=_resp({"output": {"audio_data": "aGk="}}))
    model = _model("tts", model_name="cosyvoice-v2", model_code="cosyvoice-v2")
    with patch(TTS_PATH, return_value=client):
        assert await generate_dashscope_tts(model, text="  你好  ", voice="v1", speech_rate=1.5) == b"hi"

    kwargs = client.post.await_args.kwargs
    assert kwargs["headers"]["Authorization"] == "Bearer sk-secret"
    assert kwargs["json"]["model"] == "cosyvoice-v2"
    assert kwargs["json"]["input"]["text"] == "你好"
    assert kwargs["json"]["parameters"] == {"voice": "v1", "speech_rate": 1.5, "format": "wav"}


@pytest.mark.asyncio
async def test_tts_default_model_and_api_base():
    client = _client(post=_resp({"output": {"audio_base64": "aGk="}}))
    with patch(TTS_PATH, return_value=client):
        await generate_dashscope_tts(_model("tts", model_name="", api_base=None), text="hi")

    assert client.post.await_args.kwargs["json"]["model"] == "cosyvoice-v1"
    assert client.post.await_args.kwargs["json"]["model"] != "None"


@pytest.mark.asyncio
async def test_tts_downloads_audio_url():
    client = _client(
        post=_resp({"output": {"audio_url": "https://cdn/a.wav"}}),
        get=_resp(content=b"wav-bytes"),
    )
    with patch(TTS_PATH, return_value=client):
        assert await generate_dashscope_tts(_model("tts"), text="hi") == b"wav-bytes"


@pytest.mark.asyncio
async def test_tts_audio_url_download_failures():
    for resp, match in (
        (_resp(status_code=404), "下载 TTS 音频文件失败"),
        (_resp(content=b""), "TTS 音频文件为空"),
    ):
        client = _client(post=_resp({"output": {"audio_url": "https://cdn/a.wav"}}), get=resp)
        with patch(TTS_PATH, return_value=client):
            with pytest.raises(AppError, match=match) as ei:
                await generate_dashscope_tts(_model("tts"), text="hi")
        assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_tts_invalid_base64_is_502():
    client = _client(post=_resp({"output": {"audio_data": "%%%not-base64%%%"}}))
    with patch(TTS_PATH, return_value=client):
        with pytest.raises(AppError, match="无法解码") as ei:
            await generate_dashscope_tts(_model("tts"), text="hi")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_tts_empty_payload_and_http_error():
    client = _client(post=_resp({"output": {"audio_url": "https://cdn/a.wav"}}))
    with (
        patch(TTS_PATH, return_value=client),
        patch(
            "miles_integrations.generative.tts.providers.dashscope_tts.base64.b64decode",
            return_value=b"",
        ),
    ):
        client2 = _client(post=_resp({"output": {"audio_data": "aGk="}}))
        with patch(TTS_PATH, return_value=client2):
            with pytest.raises(AppError, match="音频数据为空"):
                await generate_dashscope_tts(_model("tts"), text="hi")

    bad = _client(post=_resp(status_code=400, text="quota"))
    with patch(TTS_PATH, return_value=bad):
        with pytest.raises(AppError, match="DashScope TTS 失败") as ei:
            await generate_dashscope_tts(_model("tts"), text="hi")
    assert ei.value.status_code == 502


@pytest.mark.asyncio
async def test_tts_missing_audio_and_non_json():
    client = _client(post=_resp({"output": {"no_audio": True}}))
    with patch(TTS_PATH, return_value=client):
        with pytest.raises(AppError, match="未找到音频数据"):
            await generate_dashscope_tts(_model("tts"), text="hi")

    bad = _client(post=_resp(ValueError("x"), text="<html/>"))
    with patch(TTS_PATH, return_value=bad):
        with pytest.raises(AppError, match="DashScope TTS 合成返回非 JSON"):
            await generate_dashscope_tts(_model("tts"), text="hi")


@pytest.mark.asyncio
async def test_tts_output_string_falls_back_to_body():
    """厂商把 output 写成字符串时，从 body 顶层继续找音频字段。"""
    client = _client(post=_resp({"output": "InvalidParameter", "audio_data": "aGk="}))
    with patch(TTS_PATH, return_value=client):
        assert await generate_dashscope_tts(_model("tts"), text="hi") == b"hi"


def test_tts_end_to_end_via_service_dispatch():
    """锁定 registry 默认路由确实落到 dashscope_tts（否则上面的修复覆盖不到线上）。"""
    from miles_integrations.generative.registry import resolve_invoke_mode
    from miles_integrations.generative.tts.service import generate_tts_bytes

    model = _model("tts")
    assert resolve_invoke_mode(model, capability=ModelCapabilityType.TTS.value) == "dashscope_tts"

    client = _client(post=_resp({"output": {"audio_data": "aGk="}}))
    with patch(TTS_PATH, return_value=client):
        assert asyncio.run(generate_tts_bytes(model, text="hi")) == b"hi"
