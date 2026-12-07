"""写请求提交点回归：commit 必须在响应发出之前，失败要回 500 而不是静默 200。

背景：FastAPI ≥0.106 把 ``Depends`` 里 ``yield`` 之后的收尾代码放到响应发出之后执行，
若在那里 commit，提交失败时客户端已收到 200，而库里没有写入。本测试用最小 app +
可注入的 fake 会话钉住 ``CommitBeforeResponseMiddleware`` 的语义，不依赖真实数据库。
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from httpx import ASGITransport, AsyncClient

from miles_core.infra.db import get_db
from miles_core.web.handlers import exception_handlers
from miles_core.web.middlewares.commit import CommitBeforeResponseMiddleware


class _FakeSession:
    """只实现提交路径需要的方法；``in_transaction`` 与提交失败可控。"""

    def __init__(
        self,
        *,
        commit_error: Exception | None = None,
        in_transaction: bool = True,
        on_commit: Callable[[], None] | None = None,
    ) -> None:
        self._commit_error = commit_error
        self._in_transaction = in_transaction
        self._on_commit = on_commit
        self.commit = AsyncMock(side_effect=self._do_commit)
        self.rollback = AsyncMock(side_effect=self._do_rollback)
        self.entered = False
        self.closed = False

    def _do_commit(self) -> None:
        if self._commit_error is not None:
            raise self._commit_error
        self._in_transaction = False
        if self._on_commit is not None:
            self._on_commit()

    def _do_rollback(self) -> None:
        self._in_transaction = False

    def in_transaction(self) -> bool:
        return self._in_transaction

    async def __aenter__(self) -> _FakeSession:
        self.entered = True
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        self.closed = True
        return False


def _build_app(session: _FakeSession) -> FastAPI:
    app = FastAPI(exception_handlers=exception_handlers)
    app.add_middleware(CommitBeforeResponseMiddleware, session_factory=lambda: session)

    @app.post("/write")
    async def write(db=Depends(get_db)):
        # 依赖必须拿到中间件持有的同一个会话，否则提交点又回到响应之后
        assert db is session
        return {"ok": True}

    @app.get("/read")
    async def read():
        return {"ok": True}

    @app.post("/boom")
    async def boom(db=Depends(get_db)):
        raise RuntimeError("handler failed")

    @app.post("/reject")
    async def reject(db=Depends(get_db)):
        # 正常返回 4xx 而不是抛异常：改造前 get_db 会照样提交（如记录失败次数），保持同语义
        return JSONResponse({"code": 400, "message": "bad"}, status_code=400)

    return app


async def _post(app: FastAPI, path: str):
    # Starlette 的 ServerErrorMiddleware 打完 500 后仍会 re-raise；客户端侧不该再抛
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path)


@pytest.mark.asyncio
async def test_commit_failure_becomes_500_not_silent_200():
    """提交失败必须让客户端看到 500，而不是 200 + 什么都没写。"""
    session = _FakeSession(commit_error=RuntimeError("duplicate key value violates unique constraint"))
    resp = await _post(_build_app(session), "/write")

    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == 500
    assert body["data"] is None
    assert "ok" not in body  # 原始 200 响应体不得泄漏
    session.commit.assert_awaited_once()
    session.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_commit_runs_before_response_is_sent():
    """成功路径：commit 在响应返回前完成，且只提交一次。"""
    session = _FakeSession()
    resp = await _post(_build_app(session), "/write")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    session.commit.assert_awaited_once()
    assert session.closed


@pytest.mark.asyncio
async def test_handler_error_is_not_committed():
    """handler 抛错 → get_db 回滚 → 中间件无事务可提交。"""
    session = _FakeSession()
    resp = await _post(_build_app(session), "/boom")

    assert resp.status_code == 500
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_read_request_skips_transaction_entirely():
    """只读请求不进入提交路径（不为 GET 多付一次 commit 往返）。"""
    session = _FakeSession()
    app = _build_app(session)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/read")

    assert resp.status_code == 200
    # 只读请求根本不进提交路径：连会话都不该开
    session.commit.assert_not_awaited()
    assert not session.entered


@pytest.mark.asyncio
async def test_sse_stream_commits_after_generator_finishes():
    """SSE 在流内部还会写库：提交必须放在生成器跑完之后，否则流内的写入会丢。"""
    order: list[str] = []
    session = _FakeSession(on_commit=lambda: order.append("commit"))
    app = FastAPI(exception_handlers=exception_handlers)
    app.add_middleware(CommitBeforeResponseMiddleware, session_factory=lambda: session)

    async def events():
        order.append("yield-1")
        yield "data: 1\n\n"
        order.append("yield-2")
        yield "data: 2\n\n"

    @app.post("/sse")
    async def sse():
        return StreamingResponse(events(), media_type="text/event-stream")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/sse")

    assert resp.status_code == 200
    assert resp.text == "data: 1\n\ndata: 2\n\n"
    # 提交点在两次生成器产出之后 → 流内写入不会漏提交
    assert order == ["yield-1", "yield-2", "commit"]


@pytest.mark.asyncio
async def test_returned_error_response_still_commits():
    """端点「正常返回」4xx 时仍提交：与改造前 get_db 的语义一致（抛异常才回滚）。"""
    session = _FakeSession()
    transport = ASGITransport(app=_build_app(session), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/reject")

    assert resp.status_code == 400
    session.commit.assert_awaited_once()
