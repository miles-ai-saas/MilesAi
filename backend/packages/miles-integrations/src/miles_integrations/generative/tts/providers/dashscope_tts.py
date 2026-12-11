"""TTS 语音合成 Provider：DashScope CosyVoice REST API。

API: POST /services/aigc/text-to-speech/speech-synthesis
限制：文本最长 1000 字符；需配置 api_key。
返回：WAV 字节 → 上层通过 persist_generated_bytes 持久化为附件。
音色参数：voice（如 longxiaochun）、speech_rate（0.5–2.0）。
"""

from __future__ import annotations

import base64
import binascii

import httpx

from miles_common.exceptions import AppError, BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import DEFAULT_API_BASES, ModelVendor
from miles_integrations.generative.dashscope_client import dashscope_api_base, require_api_key
from miles_integrations.generative.vendor_http import coerce_dict, parse_json_response
from miles_integrations.http_constants import HTTP_DEFAULT_TIMEOUT_SEC

#: CosyVoice 单次合成的文本上限（厂商硬约束，超长请求必失败）。
MAX_TTS_TEXT_LEN = 1000

#: 厂商默认模型；``model_name`` 为空时兜底。
DEFAULT_TTS_MODEL = "cosyvoice-v1"


async def generate_dashscope_tts(
    model: ModelConfig,
    *,
    text: str,
    voice: str = "longxiaochun",
    speech_rate: float = 1.0,
) -> bytes:
    """调用 DashScope CosyVoice REST API，返回 WAV 字节。

    API: POST /api/v1/services/aigc/text-to-speech/speech-synthesis

    历史实现读的是 ``model.api_key`` 与 ``model.model_id`` —— ``ModelConfig`` 上
    **没有**这两个属性（实际列名是 ``api_key_encrypted`` / ``model_name``），
    于是每次调用第一个属性访问就 AttributeError，整条语音链路不可用且不带任何
    厂商日志。此处统一走 ``require_api_key`` 与和其他 Provider 一致的字段。
    """
    content = (text or "").strip()
    if not content:
        raise BadRequestError("TTS 文本不能为空")
    if len(content) > MAX_TTS_TEXT_LEN:
        raise BadRequestError(f"TTS 文本最长 {MAX_TTS_TEXT_LEN} 字符")

    api_key = require_api_key(model)
    api_base = dashscope_api_base(model) or DEFAULT_API_BASES.get(ModelVendor.QWEN.value, "")

    url = f"{api_base}/services/aigc/text-to-speech/speech-synthesis"
    body = {
        "model": model.model_name or DEFAULT_TTS_MODEL,
        "input": {"text": content},
        "parameters": {
            "voice": voice,
            "speech_rate": speech_rate,
            "format": "wav",
        },
    }

    async with httpx.AsyncClient(timeout=HTTP_DEFAULT_TIMEOUT_SEC) as client:
        resp = await client.post(
            url,
            json=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "X-DashScope-OssResourceResolve": "enable",
            },
        )
        if resp.status_code >= 400:
            raise AppError(f"DashScope TTS 失败: {resp.text[:300]}", status_code=502)

        data = parse_json_response(resp, label="合成", vendor="DashScope TTS ")
        output = coerce_dict(data.get("output")) or data

        audio_url = output.get("audio_url") or output.get("audio") or ""
        if audio_url:
            audio_resp = await client.get(str(audio_url), timeout=HTTP_DEFAULT_TIMEOUT_SEC)
            if audio_resp.status_code >= 400:
                raise AppError("下载 TTS 音频文件失败", status_code=502)
            if not audio_resp.content:
                raise AppError("TTS 音频文件为空", status_code=502)
            return audio_resp.content

        audio_b64 = output.get("audio_data") or output.get("audio_base64") or ""
        if audio_b64:
            try:
                blob = base64.b64decode(str(audio_b64), validate=False)
            except (binascii.Error, ValueError) as exc:
                raise AppError("TTS 返回的 base64 音频无法解码", status_code=502) from exc
            if not blob:
                raise AppError("TTS 音频数据为空", status_code=502)
            return blob

        raise AppError("TTS 响应中未找到音频数据", status_code=502)
