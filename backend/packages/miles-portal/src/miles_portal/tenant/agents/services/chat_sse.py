"""HTTP 对话 SSE：复用 ``AgentService.chat(..., on_delta=)``，事件类型与 WS 对齐。

帧格式
------
``event: <type>\\ndata: <json>\\n\\n``

- ``chat.delta``：``{"text": "..."}``
- ``chat.step``：步骤对象
- ``tool.confirm_required``：待确认工具
- ``chat.done``：完整 ``ChatResponse`` JSON
- ``chat.error``：``{"message": "...", "code": <业务码>, "retry_after": 秒（可选）}``
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from miles_common.exceptions import AppError
from miles_core.infra.db import AsyncSessionLocal
from miles_core.logging import get_logger
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.agent import ChatRequest
from miles_portal.tenant.agents.services.agent import AgentService
from miles_portal.tenant.agents.ws import protocol as proto

logger = get_logger(__name__)

_DELTA_CHUNK = 32


def format_sse(event: str, payload: dict[str, Any]) -> str:
    """序列化为一条 SSE 帧（含 ``event:`` 行）。"""
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n"


def _chunk_text(text: str, *, size: int = _DELTA_CHUNK) -> list[str]:
    if not text:
        return []
    return [text[i : i + size] for i in range(0, len(text), size)]


async def iter_agent_chat_sse(
    ctx: TenantContext,
    agent_id: UUID,
    body: ChatRequest,
) -> AsyncIterator[str]:
    """跑一轮对话并把 delta/done/error 以 SSE 帧吐出（短会话，与 WS 同口径）。"""
    queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
    streamed = False

    async def on_delta(text: str) -> None:
        nonlocal streamed
        if text:
            streamed = True
            await queue.put(("delta", text))

    async def _run() -> None:
        async with AsyncSessionLocal() as db:
            try:
                response = await AgentService(db, ctx).chat(agent_id, body, on_delta=on_delta)
                await db.commit()
                await queue.put(("done", response))
            except AppError as exc:
                await db.rollback()
                await queue.put(("error", proto.error_payload(exc)))
            except Exception as exc:
                await db.rollback()
                logger.exception("agent chat sse failed agent_id=%s", agent_id)
                await queue.put(("error", proto.error_payload(exc)))
            finally:
                await queue.put(None)

    task = asyncio.create_task(_run())
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            kind, payload = item
            if kind == "delta":
                yield format_sse(proto.CHAT_DELTA, {"text": payload})
            elif kind == "error":
                yield format_sse(proto.CHAT_ERROR, payload)
            elif kind == "done":
                response = payload
                if response.pending_tool:
                    pt = response.pending_tool
                    yield format_sse(
                        proto.TOOL_CONFIRM_REQUIRED,
                        {
                            "slug": pt.slug,
                            "name": pt.name,
                            "description": pt.description,
                            "params": pt.params,
                        },
                    )
                # ``ChatResponse.steps`` 契约即 ``list[dict]``（pydantic 已校验），无需再过滤
                for step in response.steps or []:
                    yield format_sse(proto.CHAT_STEP, step)
                if not streamed:
                    for chunk in _chunk_text(response.answer or ""):
                        yield format_sse(proto.CHAT_DELTA, {"text": chunk})
                        await asyncio.sleep(0)
                yield format_sse(proto.CHAT_DONE, response.model_dump(mode="json"))
    except GeneratorExit:
        # 客户端断开（流被 close）：等本轮对话落库再退，否则留下扣费/审计写了一半
        # 的回合。这里只等待、不再 yield，符合 close 语义。
        await _drain_turn(task)
        raise
    except BaseException:
        # 服务端取消/关停：不把在途回合一起取消（扣费与审计仍需完整），但也不让
        # 关停路径卡在一次 LLM 调用上 —— 解除等待，回合跑完后结果直接丢弃。
        task.add_done_callback(_discard_task_result)
        raise


async def _drain_turn(task: asyncio.Task[None]) -> None:
    """等对话任务收尾且不连带取消它；自身被取消时转为「脱管」。"""
    if task.done():
        return
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_discard_task_result)


def _discard_task_result(task: asyncio.Task[None]) -> None:
    """取走脱离等待的任务结果，避免 ``Task exception was never retrieved``。"""
    if not task.cancelled():
        task.exception()
