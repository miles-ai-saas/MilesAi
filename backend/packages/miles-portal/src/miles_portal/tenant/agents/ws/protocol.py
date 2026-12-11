"""对话 WebSocket 帧协议（与 realtime-transport-design.md 对齐）。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket

# 客户端 → 服务端
CHAT_SEND = "chat.send"
TOOL_CONFIRM = "tool.confirm"
GENERATIVE_JOB_CANCEL = "generative_job.cancel"
PING = "ping"

# 服务端 → 客户端
CHAT_DELTA = "chat.delta"
CHAT_STEP = "chat.step"
TOOL_CONFIRM_REQUIRED = "tool.confirm_required"
GENERATIVE_JOB_QUEUED = "generative_job.queued"
GENERATIVE_JOB_PROGRESS = "generative_job.progress"
GENERATIVE_JOB_DONE = "generative_job.done"
CHAT_DONE = "chat.done"
CHAT_ERROR = "chat.error"
CHAT_SYNC = "chat.sync"
PONG = "pong"


def utc_now_iso() -> str:
    """返回秒级精度的 UTC ISO8601 时间戳（``Z`` 结尾）。"""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def envelope(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """构造统一事件包：``type`` / ``id`` / ``ts`` / ``payload``。"""
    return {
        "type": event_type,
        "id": str(uuid.uuid4()),
        "ts": utc_now_iso(),
        "payload": payload,
    }


async def send_json(
    ws: WebSocket,
    event_type: str,
    payload: dict[str, Any],
    *,
    record: bool | None = None,
) -> None:
    """按统一事件包格式向 WebSocket 发送一次 JSON。

    若当前任务已绑定 ``WsOutbound``（见 ``outbound``），则经环缓发送，
    便于断线后续传；否则直接 ``ws.send_json``。
    ``pong`` / ``chat.sync`` 默认不入环缓。
    """
    from miles_portal.tenant.agents.ws.outbound import get_outbound

    out = get_outbound()
    if out is not None:
        should_record = record if record is not None else event_type not in {PONG, CHAT_SYNC}
        await out.send(event_type, payload, record=should_record)
        return
    await ws.send_json(envelope(event_type, payload))


async def emit_answer_deltas(ws: WebSocket, text: str, *, chunk_size: int = 32) -> None:
    """将完整回答切分为 chat.delta（各路径共用，后续可换真实流式）。"""
    if not text:
        return
    for i in range(0, len(text), chunk_size):
        chunk = text[i : i + chunk_size]
        await send_json(ws, CHAT_DELTA, {"text": chunk})
        await asyncio.sleep(0)


def error_payload(exc: BaseException) -> dict[str, Any]:
    """``chat.error`` 的 payload：业务异常带业务码与 retry_after，其余脱敏。

    WS 与 SSE 共用同一份：直接回 ``str(exc)`` 会把 SQL 片段、对象存储路径、
    厂商响应体透给客户端 —— 与 HTTP 路径 ``public_error_message`` 口径不一致。
    """
    from miles_common.exceptions import AppError
    from miles_core.web.handlers import public_error_message

    if isinstance(exc, AppError):
        payload: dict[str, Any] = {"message": exc.message, "code": exc.code}
        retry_after = getattr(exc, "retry_after", None)
        if retry_after:
            payload["retry_after"] = int(retry_after)
        return payload
    return {"message": public_error_message(exc), "code": 500}


def parse_client_frame(raw: str) -> tuple[str, dict[str, Any]]:
    """解析客户端帧为 ``(type, payload)``；结构非法时抛 ``ValueError``。"""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("帧须为 JSON 对象")
    event_type = data.get("type")
    if not isinstance(event_type, str) or not event_type.strip():
        raise ValueError("缺少 type")
    payload = data.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("payload 须为对象")
    return event_type.strip(), payload
