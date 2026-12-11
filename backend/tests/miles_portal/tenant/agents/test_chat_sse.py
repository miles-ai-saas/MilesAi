"""HTTP 对话 SSE：帧格式与 delta/done/error 编排。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, RateLimitError
from miles_common.schemas.chat_io import ChatResponse, PendingToolCall
from miles_portal.tenant.agents.schemas.agent import ChatRequest
from miles_portal.tenant.agents.services import chat_sse as mod


def test_format_sse_has_event_and_data():
    frame = mod.format_sse("chat.delta", {"text": "你"})
    assert frame.startswith("event: chat.delta\n")
    assert 'data: {"text": "你"}' in frame or 'data: {"text":"你"}' in frame
    assert frame.endswith("\n\n")


@pytest.mark.asyncio
async def test_iter_emits_delta_then_done(monkeypatch):
    agent_id = uuid4()
    body = ChatRequest(query="hi")

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            assert on_delta is not None
            await on_delta("你")
            await on_delta("好")
            return ChatResponse(answer="你好", steps=[{"type": "direct"}])

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), agent_id, body)]
    assert any("event: chat.delta" in f and "你" in f for f in frames)
    assert any("event: chat.delta" in f and "好" in f for f in frames)
    assert any("event: chat.done" in f and "你好" in f for f in frames)
    assert session.commit.await_count == 1


@pytest.mark.asyncio
async def test_iter_chunks_when_no_delta(monkeypatch):
    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            return ChatResponse(answer="abcdefghij", steps=[])

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))]
    delta_frames = [f for f in frames if "event: chat.delta" in f]
    assert len(delta_frames) >= 1
    assert any("event: chat.done" in f for f in frames)


@pytest.mark.asyncio
async def test_iter_emits_error_on_app_error(monkeypatch):
    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            raise BadRequestError("已禁用")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))]
    assert any("event: chat.error" in f and "已禁用" in f for f in frames)
    assert not any("event: chat.done" in f for f in frames)
    session.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_iter_emits_tool_confirm(monkeypatch):
    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            return ChatResponse(
                answer="请确认",
                pending_tool=PendingToolCall(slug="code_execution", name="代码执行", description=None, params={"code": "1"}),
            )

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))]
    assert any("event: tool.confirm_required" in f and "code_execution" in f for f in frames)


@pytest.mark.asyncio
async def test_iter_masks_internal_error(monkeypatch):
    """内部异常细节（SQL/路径/厂商响应体）不得透给 SSE 客户端。"""

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            raise RuntimeError("password=secret db down")

    # 生产口径（debug=False）才脱敏；debug 下按设计保留细节
    monkeypatch.setattr("miles_core.web.handlers.get_settings", lambda: SimpleNamespace(debug=False))

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))]
    error = [f for f in frames if "event: chat.error" in f]
    assert error
    assert "password" not in error[0]
    assert '"code": 500' in error[0]
    session.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_iter_reports_retry_after_for_rate_limit(monkeypatch):
    """429 必须带 retry_after：否则客户端只能盲目重试，继续打满窗口。"""

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            raise RateLimitError("每分钟已达上限", retry_after=17)

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))]
    error = next(f for f in frames if "event: chat.error" in f)
    assert '"code": 429' in error
    assert '"retry_after": 17' in error


@pytest.mark.asyncio
async def test_client_disconnect_still_finishes_turn(monkeypatch):
    """客户端 aclose 后仍要等对话跑完：否则留下扣费/写了一半的回合。"""
    snapshot = {"finished": False}

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            await on_delta("第一段")
            await asyncio.sleep(0)
            snapshot["finished"] = True
            return ChatResponse(answer="第一段")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    gen = mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))
    first = await gen.__anext__()
    assert "chat.delta" in first
    await gen.aclose()
    assert snapshot["finished"] is True


@pytest.mark.asyncio
async def test_cancelled_consumer_does_not_abandon_turn(monkeypatch):
    """服务端取消（连接超时/关闭）时不连带取消在途回合。"""
    snapshot = {"started": False, "finished": False}
    release = asyncio.Event()

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            await on_delta("第一段")
            snapshot["started"] = True
            await release.wait()
            snapshot["finished"] = True
            return ChatResponse(answer="第一段")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    async def consume() -> None:
        async for _frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q")):
            pass

    task = asyncio.create_task(consume())
    while not snapshot["started"]:
        await asyncio.sleep(0)
    task.cancel()
    # 先放行在途回合：取消路径不会阻塞关停，但回合本身要继续跑完
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(100):
        if snapshot["finished"]:
            break
        await asyncio.sleep(0.01)
    assert snapshot["finished"] is True


@pytest.mark.asyncio
async def test_empty_answer_emits_no_chunk(monkeypatch):
    """回答为空时不要产出 ``{"text": ""}`` 的噪声帧。"""

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            return ChatResponse(answer="")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    frames = [frame async for frame in mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))]
    assert not any("chat.delta" in f for f in frames)
    assert any("event: chat.done" in f for f in frames)


@pytest.mark.asyncio
async def test_disconnect_after_turn_finished_skips_drain(monkeypatch):
    """回合已跑完再断开：close 不重复等待。"""

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            await on_delta("甲")
            return ChatResponse(answer="甲")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    gen = mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))
    assert "chat.delta" in await gen.__anext__()
    # 让 _run 把 done/None 塞进队列并结束
    for _ in range(10):
        await asyncio.sleep(0)
    await gen.aclose()


@pytest.mark.asyncio
async def test_drain_cancelled_by_shutdown_detaches_turn(monkeypatch):
    """关停时正在 drain：放弃等待但保留在途回合。"""
    snapshot = {"started": False, "finished": False}
    release = asyncio.Event()

    class _FakeSvc:
        def __init__(self, db, ctx):
            pass

        async def chat(self, _aid, _body, *, on_delta=None):
            await on_delta("甲")
            snapshot["started"] = True
            await release.wait()
            snapshot["finished"] = True
            return ChatResponse(answer="甲")

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(mod, "AgentService", _FakeSvc)

    gen = mod.iter_agent_chat_sse(SimpleNamespace(), uuid4(), ChatRequest(query="q"))
    assert "chat.delta" in await gen.__anext__()

    closer = asyncio.create_task(gen.aclose())
    while not closer.done() and not snapshot["started"]:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    closer.cancel()
    # 取消落在 drain 上时被吞掉：close 仍然正常返回，回合在后台跑完
    assert await closer is None

    release.set()
    for _ in range(100):
        if snapshot["finished"]:
            break
        await asyncio.sleep(0.01)
    assert snapshot["finished"] is True
