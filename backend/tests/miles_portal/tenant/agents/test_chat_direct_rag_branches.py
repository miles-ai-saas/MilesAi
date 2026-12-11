"""直连 / RAG 路由分支与降级文案（``chat_direct`` + ``chat_rag``）。

覆盖的不是 happy path，而是「配置缺项 / 脏值 / 无模型」这些分支：
- 未配置模型时的可读提示（而不是空回答或异常）
- ``max_media_per_turn`` / ``temperature`` 被写成脏值时不 500
- 无 KB 时按开关走 tool_agent 或直连；有 KB 时按 ``should_use_tools_with_kb`` 分流
- 无模型但有 KB 时的检索摘要兜底（含「只发图不写字」）
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_common.schemas.chat_io import ChatMediaIn, ChatResponse
from miles_portal.tenant.agents.schemas.agent import ChatRequest
from miles_portal.tenant.agents.services.agent import chat_direct as chat_direct_mod
from miles_portal.tenant.agents.services.agent import chat_rag as chat_rag_mod
from miles_portal.tenant.agents.services.agent.chat_direct import AgentChatDirectMixin
from miles_portal.tenant.agents.services.agent.chat_rag import AgentChatRagMixin
from miles_portal.tenant.models.services.usage import ChatUsageSink


def _run(coro):
    return asyncio.run(coro)


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        tenant_id=uuid4(),
        user_id=uuid4(),
        permissions=frozenset(["agent:chat"]),
        is_superuser=False,
    )


def _hooks(*, payload: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(payload=payload or {})))


_MODEL = object()


def _agent(*, config: dict | None = None, model_config=_MODEL) -> SimpleNamespace:
    """``model_config=None`` 表示「未配置大模型」；缺省给一个空模型替身。"""
    cfg = MagicMock() if model_config is _MODEL else model_config
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        model_config_id=uuid4() if cfg is not None else None,
        model_config=cfg,
        config=config if config is not None else {},
    )


def _svc(*, media_parts: list | None = None, media_query: str = "q") -> SimpleNamespace:
    async def resolve_system_prompt(_agent):
        return "sys"

    async def resolve_chat_media_parts(_agent, _body):
        return media_query, media_parts if media_parts is not None else []

    async def resolve_invoke_model(_cfg):
        return MagicMock(name="model")

    svc = SimpleNamespace(
        db=MagicMock(),
        ctx=_ctx(),
        resolve_system_prompt=resolve_system_prompt,
        resolve_chat_media_parts=resolve_chat_media_parts,
        resolve_invoke_model=resolve_invoke_model,
        chat_usage_sink=lambda model, source_id=None: MagicMock(),
    )
    svc.db.commit = AsyncMock()
    return svc


# ---------------------------------------------------------------- chat_direct


def test_maybe_augment_a2a_returns_original_without_peers(monkeypatch):
    svc = _svc()
    response = ChatResponse(answer="本地答")
    monkeypatch.setattr(chat_direct_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[]))

    out = _run(AgentChatRagMixin.maybe_augment_a2a(svc, _agent(), ChatRequest(query="q"), response))
    assert out is response


def test_maybe_augment_a2a_delegates_with_peers(monkeypatch):
    svc = _svc()
    response = ChatResponse(answer="本地答")
    augmented = ChatResponse(answer="本地答 + 外部补充")
    monkeypatch.setattr(chat_direct_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[MagicMock()]))
    monkeypatch.setattr(
        "miles_portal.tenant.a2a.invoke.augment_response_with_a2a",
        AsyncMock(return_value=augmented),
    )

    out = _run(AgentChatRagMixin.maybe_augment_a2a(svc, _agent(), ChatRequest(query="q"), response))
    assert out is augmented


def test_resolve_chat_media_parts_without_media_skips_reader(monkeypatch):
    svc = _svc()
    resolve = AsyncMock(return_value=[])
    monkeypatch.setattr(chat_direct_mod, "resolve_media_refs", resolve)

    query, parts = _run(AgentChatRagMixin.resolve_chat_media_parts(svc, _agent(), ChatRequest(query=" 你好 ")))
    assert (query, parts) == ("你好", [])
    resolve.assert_not_awaited()


@pytest.mark.parametrize(("raw", "expected"), [("很多", 10), (999, 50), (None, 10), (0, 0)])
def test_resolve_chat_media_parts_clamps_max_count(monkeypatch, raw, expected):
    svc = _svc()
    captured: dict[str, object] = {}

    async def fake_resolve(_reader, _media, *, max_count):
        captured["max_count"] = max_count
        return []

    monkeypatch.setattr(chat_direct_mod, "resolve_media_refs", fake_resolve)
    agent = _agent(config={"max_media_per_turn": raw})
    body = ChatRequest(query="看这张", media=[ChatMediaIn(attachment_id=uuid4())])

    query, parts = _run(AgentChatRagMixin.resolve_chat_media_parts(svc, agent, body))
    assert captured["max_count"] == expected
    assert parts == []
    # 一个图都没解析出来时仍用用户原文，不塞「请根据附图回答。」
    assert query == "看这张"


def test_resolve_chat_media_parts_falls_back_to_media_prompt(monkeypatch):
    svc = _svc()
    monkeypatch.setattr(chat_direct_mod, "resolve_media_refs", AsyncMock(return_value=[{"type": "image"}]))
    body = ChatRequest(query="   ", media=[ChatMediaIn(attachment_id=uuid4())])

    query, parts = _run(AgentChatRagMixin.resolve_chat_media_parts(svc, _agent(), body))
    assert query == "请根据附图回答。"
    assert len(parts) == 1


def test_direct_chat_without_model_returns_actionable_hint():
    svc = _svc()
    out = _run(
        AgentChatRagMixin.direct_chat(
            svc,
            _agent(model_config=None),
            ChatRequest(query="q"),
            uuid4(),
            _hooks(),
        )
    )
    assert "未配置大模型" in out.answer
    svc.db.commit.assert_not_awaited()


def test_direct_chat_reports_memory_and_multimodal_warning(monkeypatch):
    svc = _svc(media_parts=[{"type": "image"}], media_query="看这张")
    captured: dict[str, object] = {}

    async def fake_memory(*_args, **_kwargs):  # pragma: no cover - 由 patch 注入
        raise AssertionError("unused")

    class _FakeMemory:
        def __init__(self, _db, _ctx):
            pass

        async def load_for_inject(self, **_kwargs):
            return [{"id": 1}, {"id": 2}], "【长期记忆】偏好中文"

    async def fake_ainvoke(_model, _messages, **kwargs):
        captured.update(kwargs)
        return "答"

    monkeypatch.setattr(chat_direct_mod, "UserMemoryService", _FakeMemory)
    monkeypatch.setattr(chat_direct_mod, "ainvoke_chat", fake_ainvoke)
    monkeypatch.setattr(chat_direct_mod, "load_chat_history_messages", AsyncMock(return_value=[]))
    assert fake_memory is not None

    model_config = MagicMock(model_type="text")
    agent = _agent(config={"temperature": "很热"}, model_config=model_config)
    body = ChatRequest(query="这是什么", media=[ChatMediaIn(attachment_id=uuid4())])

    out = _run(AgentChatRagMixin.direct_chat(svc, agent, body, uuid4(), _hooks()))

    assert out.answer == "答"
    # 脏 temperature 回默认值，而不是 ValueError
    assert captured["temperature"] == 0.7
    types = [s["type"] for s in out.steps]
    assert types == ["direct_chat", "user_memory", "multimodal_warning"]
    assert out.steps[1]["items"] == 2
    assert "text" in out.steps[2]["message"]


# ---------------------------------------------------------------- chat_rag


def test_flow_run_context_passes_media_payload(monkeypatch):
    svc = _svc()
    agent = _agent()

    class _Media:
        def model_dump(self, **_kwargs):
            return {"attachment_id": str(uuid4())}

    ctx = _run(
        AgentChatRagMixin.flow_run_context(
            svc,
            agent,
            agent_id=uuid4(),
            inputs={"query": "hi"},
            kb_ids=[],
            media=[_Media(), {"attachment_id": "raw"}, "ignored"],
        )
    )
    assert len(ctx.media) == 2
    assert ctx.media[1] == {"attachment_id": "raw"}


def test_rag_chat_without_kb_routes_to_tool_agent_when_enabled(monkeypatch):
    svc = _svc()

    async def fake_tool_agent(_agent, _body, **kwargs):
        return ChatResponse(answer=f"tool:{kwargs['system_prompt']}")

    svc._run_tool_agent = fake_tool_agent
    monkeypatch.setattr(chat_rag_mod, "build_kb_retrieval_bindings", lambda: MagicMock())

    out = _run(
        AgentChatRagMixin.rag_chat(
            svc,
            _agent(config={"enable_tool_calling": "true"}),
            ChatRequest(query="q"),
            [],
            5,
            uuid4(),
            _hooks(),
        )
    )
    assert out.answer == "tool:sys"


def test_rag_chat_without_kb_routes_to_direct_chat(monkeypatch):
    svc = _svc()
    called: dict[str, object] = {}

    async def fake_direct(_agent, _body, _agent_id, _hooks, *, on_delta=None):
        called["hit"] = True
        return ChatResponse(answer="direct")

    svc.direct_chat = fake_direct
    monkeypatch.setattr(chat_rag_mod, "build_kb_retrieval_bindings", lambda: MagicMock())

    out = _run(AgentChatRagMixin.rag_chat(svc, _agent(), ChatRequest(query="q"), [], 5, uuid4(), _hooks()))
    assert out.answer == "direct"
    assert called["hit"] is True


def test_rag_chat_with_kb_and_tools_passes_kb_top_k(monkeypatch):
    svc = _svc()
    captured: dict[str, object] = {}

    async def fake_tool_agent(_agent, _body, **kwargs):
        captured.update(kwargs)
        return ChatResponse(answer="tool")

    svc._run_tool_agent = fake_tool_agent
    monkeypatch.setattr(chat_rag_mod, "build_kb_retrieval_bindings", lambda: MagicMock())
    monkeypatch.setattr(chat_rag_mod, "should_use_tools_with_kb", lambda *a, **k: True)

    out = _run(AgentChatRagMixin.rag_chat(svc, _agent(), ChatRequest(query="q"), ["kb1"], 7, uuid4(), _hooks()))
    assert out.answer == "tool"
    assert captured["kb_ids"] == ["kb1"]
    assert captured["kb_top_k"] == 7


def test_rag_chat_media_only_query_falls_back(monkeypatch):
    """Hook 把 query 改写成空白且带附图：检索用附图文案，不空跑 embedding。"""
    svc = _svc(media_query="请根据附图回答。")
    captured: dict[str, object] = {}

    async def fake_workflow(**kwargs):
        captured.update(kwargs)
        return "答", [], []

    monkeypatch.setattr(chat_rag_mod, "build_kb_retrieval_bindings", lambda: MagicMock())
    monkeypatch.setattr(chat_rag_mod, "should_use_tools_with_kb", lambda *a, **k: False)
    monkeypatch.setattr(chat_rag_mod, "should_use_langgraph_rag", lambda *a, **k: True)
    monkeypatch.setattr(chat_rag_mod, "run_rag_workflow", fake_workflow)
    monkeypatch.setattr(chat_rag_mod, "load_chat_history_messages", AsyncMock(return_value=[]))

    out = _run(
        AgentChatRagMixin.rag_chat(
            svc,
            _agent(),
            ChatRequest(query="", media=[ChatMediaIn(attachment_id=uuid4())]),
            ["kb1"],
            5,
            uuid4(),
            _hooks(payload={"query": "   "}),
        )
    )
    # query 与 hook 改写后的 query 都为空 + 有附图 ⇒ 检索文案兜底
    assert captured["query"] == "用户附图提问"
    assert captured["prompt_query"] == "请根据附图回答。"
    assert out.answer == "答"


def test_rag_chat_graph_path_appends_user_memory_step(monkeypatch):
    svc = _svc()

    class _FakeMemory:
        def __init__(self, _db, _ctx):
            pass

        async def load_for_inject(self, **_kwargs):
            return [{"id": 1}], "【长期记忆】"

    monkeypatch.setattr(chat_rag_mod, "build_kb_retrieval_bindings", lambda: MagicMock())
    monkeypatch.setattr(chat_rag_mod, "should_use_tools_with_kb", lambda *a, **k: False)
    monkeypatch.setattr(chat_rag_mod, "should_use_langgraph_rag", lambda *a, **k: True)
    monkeypatch.setattr(chat_rag_mod, "run_rag_workflow", AsyncMock(return_value=("答", [], None)))
    monkeypatch.setattr(chat_rag_mod, "load_chat_history_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat_rag_mod, "UserMemoryService", _FakeMemory)

    out = _run(AgentChatRagMixin.rag_chat(svc, _agent(), ChatRequest(query="q"), ["kb1"], 5, uuid4(), _hooks()))
    types = [s["type"] for s in out.steps]
    # run_rag_workflow 返回 None steps 时也要能拼出 chat_memory + user_memory
    assert types == ["chat_memory", "user_memory"]


def test_rag_chat_without_model_returns_retrieval_digest(monkeypatch):
    svc = _svc()
    captured: dict[str, object] = {}

    async def fake_retrieve(query, **_kwargs):
        captured["query"] = query
        return [{"content_preview": "片段"}]

    monkeypatch.setattr(chat_rag_mod, "build_kb_retrieval_bindings", lambda: MagicMock())
    monkeypatch.setattr(chat_rag_mod, "retrieve_hits", fake_retrieve)
    monkeypatch.setattr(chat_rag_mod, "format_hits_context", lambda hits: f"n={len(hits)}")

    out = _run(
        AgentChatRagMixin.rag_chat(
            svc,
            _agent(model_config=None),
            ChatRequest(query="", media=[ChatMediaIn(attachment_id=uuid4())]),
            ["kb1"],
            5,
            uuid4(),
            _hooks(),
        )
    )
    assert captured["query"] == "用户附图提问"
    assert out.answer.startswith("（未配置大模型")
    assert out.sources == [{"content_preview": "片段"}]


def test_resolve_invoke_model_requires_model():
    svc = _svc()
    with pytest.raises(ValueError, match="未配置可用模型"):
        _run(AgentChatRagMixin.resolve_invoke_model(svc, None))


def test_resolve_invoke_model_delegates_with_tenant(monkeypatch):
    svc = _svc()
    resolved = MagicMock(name="resolved")
    monkeypatch.setattr(
        chat_rag_mod,
        "resolve_model_for_invoke",
        AsyncMock(return_value=resolved),
    )
    model = MagicMock(name="cfg")

    assert _run(AgentChatRagMixin.resolve_invoke_model(svc, model)) is resolved
    assert chat_rag_mod.resolve_model_for_invoke.await_args.args[2] == svc.ctx.tenant_id


def test_chat_usage_sink_binds_tenant_and_source():
    svc = _svc()
    model = MagicMock(name="model")
    agent_id = uuid4()

    sink = AgentChatRagMixin.chat_usage_sink(svc, model, source_id=agent_id)
    assert isinstance(sink, ChatUsageSink)
    assert vars(sink) == {
        "_tenant_id": svc.ctx.tenant_id,
        "_model": model,
        "_source_id": agent_id,
    }


def test_bad_request_error_is_not_swallowed_by_media_parts(monkeypatch):
    """附图附件非法时抛业务异常（400），不得降级成空附图继续生成。"""

    async def boom(*_args, **_kwargs):
        raise BadRequestError("附件不存在")

    monkeypatch.setattr(chat_direct_mod, "resolve_media_refs", boom)
    svc = _svc()

    with pytest.raises(BadRequestError):
        _run(
            AgentChatRagMixin.resolve_chat_media_parts(
                svc,
                _agent(),
                ChatRequest(query="q", media=[ChatMediaIn(attachment_id=uuid4())]),
            )
        )


def test_run_tool_agent_injects_generative_defaults_and_hint(monkeypatch):
    """``_run_tool_agent``：生图/时长偏好与 KB 绑定注入 config，并拼进 system prompt。"""
    from miles_integrations.langchain import tool_agent as tool_agent_mod
    from miles_portal.tenant.tools.services import agent_executor, agent_tool_assembly

    seen: dict = {}

    async def fake_run(agent, body, **kwargs):
        seen["config"] = dict(agent.config)
        seen["system_prompt"] = kwargs["system_prompt"]
        seen["kb_ids"] = kwargs["kb_ids"]
        seen["on_delta"] = kwargs["on_delta"]
        return ChatResponse(answer="ok", sources=[])

    monkeypatch.setattr(tool_agent_mod, "run_tool_calling_chat", fake_run)
    monkeypatch.setattr(agent_tool_assembly, "assemble_agent_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_executor, "build_short_session_agent_tool_executor", lambda *a, **k: MagicMock())
    monkeypatch.setattr(chat_direct_mod, "load_chat_history_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        chat_direct_mod,
        "UserMemoryService",
        lambda *a, **k: SimpleNamespace(load_for_inject=AsyncMock(return_value=("", ""))),
    )
    monkeypatch.setattr(chat_direct_mod, "build_flow_media_reader", lambda **k: MagicMock())

    svc = _svc()
    svc.db.expunge = MagicMock()
    agent = _agent(config={"enable_generative_tools": True})
    on_delta = MagicMock()
    body = ChatRequest(query="画三张猫，做成 8 秒视频", generative_image_n=3, generative_video_duration=8)

    out = _run(
        AgentChatDirectMixin._run_tool_agent(
            svc,
            agent,
            body,
            agent_id=uuid4(),
            system_prompt="sys",
            kb_ids=["kb-1"],
            kb_top_k=6,
            on_delta=on_delta,
        )
    )

    assert out.answer == "ok"
    assert seen["config"]["_generative_image_n"] == 3
    assert seen["config"]["_generative_video_duration"] == 8
    assert seen["config"]["_bound_kb_ids"] == ["kb-1"]
    assert seen["config"]["_bound_kb_top_k"] == 6
    assert seen["kb_ids"] == ["kb-1"]
    assert seen["on_delta"] is on_delta
    # 生图/生视频指令必须真的进到 system prompt，否则模型不知道输入区的偏好
    assert "sys" in seen["system_prompt"]
    assert str(3) in seen["system_prompt"] and "8" in seen["system_prompt"]
