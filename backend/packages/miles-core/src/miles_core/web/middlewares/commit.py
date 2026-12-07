"""写请求的事务提交点：响应发出之前提交，失败回 500 而不是「静默 200」。

背景：FastAPI ≥0.106 把 ``Depends`` 中 ``yield`` 之后的收尾代码放到**响应发出之后**执行。
若仍在依赖里 commit，一旦提交失败（唯一约束、序列化冲突、连接中断），客户端已收到 200，
而库里没有任何写入——属于最难排查的一类线上事故。

做法：
1. 本中间件对写方法（POST/PUT/PATCH/DELETE）持有请求级会话，绑定到 ContextVar；
2. ``get_db`` 直接取用该会话（不再自己 open/commit）；
3. 提交点尽量前置到 ``http.response.start`` 之前——此时响应体已生成、状态码还可改写：
   提交失败即换成统一 500 信封，客户端不会再误判成功；
4. SSE / 流式响应（``text/event-stream`` 或首帧即 ``more_body=True``）不能在头部前提交，
   否则流内部之后写入的数据不会被提交；改为在**最后一帧之前**提交，失败则丢弃尾帧
   （头部已发出、状态码无法再改，只能让流以「截断」形式暴露问题并记录堆栈）。

只拦截写方法：GET/HEAD 没有写入，不值得为它多付一次 commit 往返。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from miles_common.trace import get_trace_id
from miles_core.infra.db.async_session import AsyncSessionLocal
from miles_core.infra.db.request_session import bind_request_session, reset_request_session
from miles_core.logging import get_logger
from miles_core.web.handlers import public_error_message

logger = get_logger("app.http.commit")

#: 需要落库的请求方法；GET/HEAD/OPTIONS 只读，不进入提交路径。
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_sse(message: Message) -> bool:
    for name, value in message.get("headers") or []:
        if name.lower() == b"content-type":
            return value.decode("latin-1").lower().startswith("text/event-stream")
    return False


async def _commit_if_needed(session: Any) -> None:
    """有未提交事务才 commit（读-only 请求或已显式 commit 的端点直接跳过）。"""
    if session.in_transaction():
        await session.commit()


async def _rollback_if_needed(session: Any) -> None:
    try:
        if session.in_transaction():
            await session.rollback()
    except Exception:
        # 静默可接受：连接已断时会话不可再操作，而此处本就要丢弃该会话；原始异常在上层已记录堆栈。
        logger.debug("rollback failed (session already unusable)", exc_info=True)


def _trace_id(scope: Scope) -> str | None:
    state = scope.get("state") or {}
    trace_id = state.get("trace_id") or get_trace_id()
    return str(trace_id) if trace_id else None


async def _send_commit_failure(send: Send, scope: Scope, exc: Exception, original: Message) -> None:
    """提交失败时改写为统一错误信封（与 ``miles_core.web.handlers`` 一致）。

    保留原响应的其余头部（CORS 等已由内层中间件写入），只替换 content-type / content-length。
    """
    body = json.dumps(
        {
            "code": 500,
            "message": public_error_message(exc),
            "data": None,
            "trace_id": _trace_id(scope),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    keep = [(name, value) for name, value in (original.get("headers") or []) if name.lower() not in (b"content-type", b"content-length")]
    headers = [
        *keep,
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]
    await send({"type": "http.response.start", "status": 500, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class CommitBeforeResponseMiddleware:
    """为写请求持有会话，并在响应发出前提交；提交失败改写为 500。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.app = app
        #: 可注入（测试用 fake 会话）；生产走当前事件循环的 sessionmaker。
        self._session_factory = session_factory or AsyncSessionLocal

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in _WRITE_METHODS:
            await self.app(scope, receive, send)
            return

        session = self._session_factory()
        token = bind_request_session(session)
        trace_id = _trace_id(scope)
        path = scope.get("path")
        pending_start: Message | None = None
        committed = False
        swallow = False

        async def commit_now(original: Message) -> bool:
            """头部未下发时提交；失败改写 500 并返回 False。

            注意：这里**不按状态码过滤**——handler 抛异常时 ``get_db`` 已回滚、事务不再活动，
            会被 ``_commit_if_needed`` 跳过；而「正常返回 4xx 响应」的端点（如记录失败次数）
            仍需落库，这与改造前 ``get_db`` 的语义一致。
            """
            nonlocal committed, swallow
            committed = True
            try:
                await _commit_if_needed(session)
            except Exception as exc:
                logger.exception("commit failed before response path=%s trace_id=%s", path, trace_id)
                await _rollback_if_needed(session)
                swallow = True
                await _send_commit_failure(send, scope, exc, original)
                return False
            return True

        async def commit_at_stream_end() -> bool:
            """流式响应：最后一帧之前提交；失败只能丢弃尾帧。"""
            nonlocal committed, swallow
            committed = True
            try:
                await _commit_if_needed(session)
            except Exception:
                logger.exception("commit failed at end of stream path=%s trace_id=%s", path, trace_id)
                await _rollback_if_needed(session)
                swallow = True
                return False
            return True

        async def send_wrapper(message: Message) -> None:
            nonlocal committed, pending_start
            if swallow:
                return
            mtype = message["type"]
            if mtype == "http.response.start":
                if _is_sse(message):
                    # 流式：头部立即下发，提交推迟到最后一帧（流内部可能继续写库）
                    await send(message)
                else:
                    pending_start = message
                return
            if mtype != "http.response.body":
                await send(message)
                return

            if pending_start is not None:
                start, pending_start = pending_start, None
                if message.get("more_body", False):
                    # 首帧即流式（非 SSE content-type）：同样把提交推迟到最后
                    await send(start)
                    await send(message)
                    return
                if not await commit_now(start):
                    return
                await send(start)
                await send(message)
                return

            # 流式路径：只在最后一帧之前提交，保证流内写入不丢
            if not committed and not message.get("more_body", False):
                if not await commit_at_stream_end():
                    return
            await send(message)

        try:
            async with session:
                await self.app(scope, receive, send_wrapper)
        finally:
            await _rollback_if_needed(session)
            reset_request_session(token)
