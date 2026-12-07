"""请求级会话绑定（ContextVar）。

FastAPI ≥0.106 起，``Depends`` 里 ``yield`` 的收尾代码在**响应发出之后**才执行，
所以「在依赖里 commit」的写法无法把提交失败变成错误响应——客户端会拿到 200，
而库里什么都没写。为把提交点前移到响应发出之前，会话改由
``CommitBeforeResponseMiddleware`` 持有，并通过本模块的 ContextVar 交给 ``get_db``。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

#: 当前请求绑定的会话；未绑定为 None（直接调用 / 非 HTTP 作用域 / 测试覆盖依赖）。
_REQUEST_SESSION: ContextVar[Any | None] = ContextVar("miles_request_session", default=None)


def current_request_session() -> Any | None:
    """取当前请求绑定的会话（未绑定时返回 None）。"""
    return _REQUEST_SESSION.get()


def bind_request_session(session: Any) -> Token:
    """绑定会话到当前上下文，返回用于还原的 token。"""
    return _REQUEST_SESSION.set(session)


def reset_request_session(token: Token) -> None:
    """还原绑定（必须在请求结束时调用，避免上下文泄漏到同任务后续请求）。"""
    _REQUEST_SESSION.reset(token)
