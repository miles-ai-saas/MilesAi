"""A2A 增强对话的降级契约（``a2a/invoke/chat.py``）。

A2A 只是**本地回答之上的增强**：本地回答（含 RAG sources）此时已经算好了。规划模型
5xx、配额耗尽、综合润色失败都不该把已经拿到的回答一起丢掉 —— 分别降级为「返回本地
回答」与「本地回答 + 外部文本块拼接」，并把原因写进 ``steps``。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from miles_portal.tenant.a2a.invoke.chat import augment_response_with_a2a
from miles_portal.tenant.agents.schemas.agent import ChatRequest, ChatResponse

#: 与 ``chat.py`` 内 ``from miles_portal.tenant.a2a import invoke as invoke_mod``
#: 同一取法：按包属性打补丁，函数内的晚绑定会读到补丁后的值。
INVOKE = "miles_portal.tenant.a2a.invoke"


def _agent(*, model_config=True):
    return SimpleNamespace(
        id=uuid4(),
        model_config=MagicMock() if model_config else None,
        config={"temperature": 0.3},
    )


def _svc() -> SimpleNamespace:
    model = object()
    sink = object()

    async def resolve_system_prompt(_agent):
        return "系统提示"

    async def resolve_invoke_model(_model_config):
        return model

    def chat_usage_sink(_model, *, source_id):
        return sink

    return SimpleNamespace(
        db=object(),
        ctx=SimpleNamespace(tenant_id=uuid4()),
        resolve_system_prompt=resolve_system_prompt,
        resolve_invoke_model=resolve_invoke_model,
        chat_usage_sink=chat_usage_sink,
        model=model,
        sink=sink,
    )


def _base(answer="本地回答") -> ChatResponse:
    return ChatResponse(answer=answer, sources=[{"kb": "k"}], steps=[{"type": "rag"}])


def _patch(monkeypatch, *, refs, plan=None, blocks=None, plan_error=None, synth=None, synth_error=None):
    calls = {}

    async def _list_refs(_db, _agent_id):
        return refs

    async def _resolve_plan(_agent, _refs, _query, *, db=None, tenant_id=None):
        if plan_error:
            raise plan_error
        return plan, [{"type": "a2a_plan", "steps": plan}]

    async def _execute(_refs, _plan, *, steps):
        steps.extend([{"type": "a2a_peer"}])
        return blocks or []

    async def _invoke(model, messages, *, temperature, usage_sink):
        calls["synth"] = {"model": model, "messages": messages, "temperature": temperature, "sink": usage_sink}
        if synth_error:
            raise synth_error
        return synth

    monkeypatch.setattr(f"{INVOKE}.list_agent_a2a_peer_refs", _list_refs)
    monkeypatch.setattr(f"{INVOKE}.resolve_a2a_plan_items", _resolve_plan)
    monkeypatch.setattr(f"{INVOKE}.execute_a2a_calls", _execute)
    monkeypatch.setattr(f"{INVOKE}.ainvoke_chat", _invoke)
    return calls


@pytest.mark.asyncio
async def test_no_peer_refs_returns_base_untouched(monkeypatch):
    _patch(monkeypatch, refs=[])
    base = _base()

    out = await augment_response_with_a2a(_svc(), _agent(), ChatRequest(query="q"), base)

    assert out is base


@pytest.mark.asyncio
async def test_planner_failure_degrades_to_local_answer(monkeypatch):
    """规划模型挂了不能连带丢掉已生成的本地回答。"""
    _patch(monkeypatch, refs=[object()], plan_error=RuntimeError("编排模型 500" * 100))
    base = _base()

    out = await augment_response_with_a2a(_svc(), _agent(), ChatRequest(query="q"), base)

    assert out.answer == base.answer
    assert out.sources == base.sources
    assert out.steps[0] == {"type": "rag"}, "原有步骤保留"
    err = out.steps[-1]
    assert err["type"] == "a2a_plan_error"
    assert len(err["error"]) == 300


@pytest.mark.asyncio
async def test_empty_plan_returns_base(monkeypatch):
    _patch(monkeypatch, refs=[object()], plan=[])
    base = _base()

    assert await augment_response_with_a2a(_svc(), _agent(), ChatRequest(query="q"), base) is base


@pytest.mark.asyncio
async def test_no_blocks_returns_answer_with_steps(monkeypatch):
    _patch(monkeypatch, refs=[object()], plan=[{"peer_id": "p", "task": "t"}], blocks=[])
    base = _base()

    out = await augment_response_with_a2a(_svc(), _agent(), ChatRequest(query="q"), base)

    assert out.answer == base.answer
    assert out.sources == base.sources
    assert [s["type"] for s in out.steps] == ["rag", "a2a_plan", "a2a_peer"]


@pytest.mark.asyncio
async def test_synthesis_without_model_concatenates(monkeypatch):
    _patch(monkeypatch, refs=[object()], plan=[{"peer_id": "p", "task": "t"}], blocks=["外部结果"])
    base = _base()

    out = await augment_response_with_a2a(_svc(), _agent(model_config=False), ChatRequest(query="q"), base)

    assert out.answer == f"{base.answer}\n\n---\n\n外部结果"


@pytest.mark.asyncio
async def test_synthesis_failure_degrades_to_concatenation(monkeypatch):
    """外部结果已拿到，只是润色失败 —— 退回拼接，别报错。"""
    _patch(
        monkeypatch,
        refs=[object()],
        plan=[{"peer_id": "p", "task": "t"}],
        blocks=["外部结果"],
        synth_error=RuntimeError("配额耗尽"),
    )
    base = _base()

    out = await augment_response_with_a2a(_svc(), _agent(), ChatRequest(query="q"), base)

    assert out.answer == f"{base.answer}\n\n---\n\n外部结果"
    err = out.steps[-1]
    assert err["type"] == "a2a_synthesis_error"
    assert "配额耗尽" in err["error"]


@pytest.mark.asyncio
async def test_synthesis_happy_path_uses_model(monkeypatch):
    svc = _svc()
    calls = _patch(
        monkeypatch,
        refs=[object()],
        plan=[{"peer_id": "p", "task": "t"}],
        blocks=["外部结果"],
        synth="综合回答",
    )
    base = _base()

    out = await augment_response_with_a2a(svc, _agent(), ChatRequest(query="我的问题"), base)

    assert out.answer == "综合回答"
    prompt = calls["synth"]["messages"][0]["content"]
    assert "系统提示" in prompt
    assert base.answer in prompt and "外部结果" in prompt
    assert calls["synth"]["temperature"] == 0.3
    assert calls["synth"]["model"] is svc.model
    assert calls["synth"]["sink"] is svc.sink
