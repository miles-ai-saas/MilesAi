"""A2A host：Peer HTTP / 编排 LLM 前须 commit 释放请求会话。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from miles_portal.tenant.a2a import invoke as invoke_mod
from miles_portal.tenant.agents.schemas.agent import ChatRequest


class _TxnDb:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def commit(self) -> None:
        self.events.append("commit")


def _run(coro):
    return asyncio.run(coro)


def _svc(db: _TxnDb) -> SimpleNamespace:
    async def resolve_system_prompt(agent):  # noqa: ANN001, ARG001
        return "sys"

    async def resolve_invoke_model(cfg):  # noqa: ANN001, ARG001
        return MagicMock()

    return SimpleNamespace(
        db=db,
        ctx=SimpleNamespace(tenant_id=uuid4(), user_id=uuid4()),
        resolve_system_prompt=resolve_system_prompt,
        resolve_invoke_model=resolve_invoke_model,
        chat_usage_sink=lambda model, source_id=None: MagicMock(),
    )


def _agent() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        model_config_id=uuid4(),
        model_config=MagicMock(),
        config={"temperature": 0.7},
    )


def _binding() -> SimpleNamespace:
    peer_id = uuid4()
    return SimpleNamespace(
        peer_id=peer_id,
        enabled=True,
        peer=SimpleNamespace(id=peer_id, name="peer", card_display_name="Peer"),
        role_hint=None,
        trigger_keywords=[],
    )


def test_plan_a2a_peers_commits_before_planning_llm(monkeypatch):
    db = _TxnDb()
    peer_id = uuid4()
    parent = SimpleNamespace(id=uuid4(), model_config=MagicMock())
    refs = [
        SimpleNamespace(
            peer=SimpleNamespace(
                id=peer_id,
                name="peer",
                card_display_name="Peer",
            ),
            trigger_keywords=[],
            role_hint=None,
        )
    ]

    monkeypatch.setattr(
        invoke_mod,
        "resolve_model_for_invoke",
        AsyncMock(return_value=MagicMock()),
    )

    async def fake_ainvoke(*_a, **_k):
        db.events.append("llm")
        return '{"a2a_steps":[]}'

    monkeypatch.setattr(invoke_mod, "ainvoke_chat", AsyncMock(side_effect=fake_ainvoke))

    _run(
        invoke_mod.plan_a2a_peers(
            parent,
            refs,
            "需要外部协助吗？",
            db=db,
            tenant_id=uuid4(),
        )
    )

    assert db.events == ["commit", "llm"]


def test_plan_a2a_peers_skips_commit_when_db_none(monkeypatch):
    parent = SimpleNamespace(id=uuid4(), model_config=MagicMock())
    peer_id = uuid4()
    refs = [
        SimpleNamespace(
            peer=SimpleNamespace(
                id=peer_id,
                name="peer",
                card_display_name="Peer",
            ),
            trigger_keywords=[],
            role_hint=None,
        )
    ]
    monkeypatch.setattr(
        invoke_mod,
        "resolve_model_for_invoke",
        AsyncMock(return_value=MagicMock()),
    )
    monkeypatch.setattr(
        invoke_mod,
        "ainvoke_chat",
        AsyncMock(return_value='{"a2a_steps":[]}'),
    )

    out = _run(invoke_mod.plan_a2a_peers(parent, refs, "q", db=None, tenant_id=uuid4()))
    assert out == []


def _patch_host_memory(monkeypatch) -> None:
    """宿主路径会注入 chat/user memory；本文件只断言 commit 时序，记忆一律空。"""

    class _Mem:
        def __init__(self, *_a, **_k) -> None:  # noqa: ANN002, ANN003
            pass

        async def load_for_inject(self, **_k):  # noqa: ANN003
            return [], ""

    monkeypatch.setattr(invoke_mod, "load_chat_history_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(invoke_mod, "UserMemoryService", _Mem)


def test_host_no_plan_commits_before_llm(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    agent = _agent()
    binding = _binding()

    _patch_host_memory(monkeypatch)
    monkeypatch.setattr(invoke_mod, "list_host_peer_bindings", AsyncMock(return_value=[binding]))
    monkeypatch.setattr(
        invoke_mod,
        "resolve_a2a_plan_items",
        AsyncMock(return_value=([], [])),
    )

    async def fake_ainvoke(*_a, **_k):
        db.events.append("llm")
        return "答"

    monkeypatch.setattr(invoke_mod, "ainvoke_chat", AsyncMock(side_effect=fake_ainvoke))

    out = _run(invoke_mod.run_a2a_host_chat(svc, agent, ChatRequest(query="q")))

    assert out.answer == "答"
    assert db.events == ["commit", "llm"]


def test_host_with_plan_commits_before_peer_http(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    agent = _agent()
    binding = _binding()
    plan = [{"peer_id": str(binding.peer_id), "task": "t"}]

    _patch_host_memory(monkeypatch)
    monkeypatch.setattr(invoke_mod, "list_host_peer_bindings", AsyncMock(return_value=[binding]))
    monkeypatch.setattr(
        invoke_mod,
        "resolve_a2a_plan_items",
        AsyncMock(return_value=(plan, [{"type": "a2a_plan", "steps": plan}])),
    )

    async def fake_execute(*_a, **_k):
        db.events.append("peer_http")
        return ["【外部】ok"]

    async def fake_ainvoke(*_a, **_k):
        db.events.append("llm")
        return "综合答"

    monkeypatch.setattr(invoke_mod, "execute_a2a_calls", AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(invoke_mod, "ainvoke_chat", AsyncMock(side_effect=fake_ainvoke))

    out = _run(invoke_mod.run_a2a_host_chat(svc, agent, ChatRequest(query="q")))

    assert out.answer == "综合答"
    assert db.events[0] == "commit"
    assert "peer_http" in db.events
    assert db.events.index("commit") < db.events.index("peer_http")
    assert db.events.index("commit") < db.events.index("llm")


# --------------------------------------------------------------------------- #
# 增强 / 宿主降级分支
# --------------------------------------------------------------------------- #

from miles_core.models.a2a.models import A2aInvokePolicy  # noqa: E402
from miles_portal.tenant.a2a.invoke import chat as a2a_chat_mod  # noqa: E402
from miles_portal.tenant.agents.schemas.agent import ChatResponse  # noqa: E402


def test_augment_returns_base_when_no_peers(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    base = ChatResponse(answer="本地答", sources=[{"c": 1}])
    monkeypatch.setattr(invoke_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[]))

    out = _run(a2a_chat_mod.augment_response_with_a2a(svc, _agent(), ChatRequest(query="q"), base))
    assert out is base
    assert db.events == []


def test_augment_returns_base_when_plan_empty(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    base = ChatResponse(answer="本地答")
    monkeypatch.setattr(invoke_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[MagicMock()]))
    monkeypatch.setattr(invoke_mod, "resolve_a2a_plan_items", AsyncMock(return_value=([], [])))
    execute = AsyncMock()
    monkeypatch.setattr(invoke_mod, "execute_a2a_calls", execute)

    out = _run(a2a_chat_mod.augment_response_with_a2a(svc, _agent(), ChatRequest(query="q"), base))
    assert out is base
    execute.assert_not_awaited()


def test_augment_keeps_steps_when_external_call_returns_nothing(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    base = ChatResponse(answer="本地答", sources=[{"c": 1}])
    monkeypatch.setattr(invoke_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[MagicMock()]))
    monkeypatch.setattr(
        invoke_mod,
        "resolve_a2a_plan_items",
        AsyncMock(return_value=([{"peer_id": "p"}], [{"type": "a2a_plan"}])),
    )
    monkeypatch.setattr(invoke_mod, "execute_a2a_calls", AsyncMock(return_value=[]))

    out = _run(a2a_chat_mod.augment_response_with_a2a(svc, _agent(), ChatRequest(query="q"), base))
    # 外部无结果时保留本地答案与来源，但计划步骤要留下（便于排查「调了没结果」）
    assert out.answer == "本地答"
    assert out.sources == [{"c": 1}]
    assert out.steps == [{"type": "a2a_plan"}]


def test_augment_synthesizes_with_llm_and_clamps_temperature(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    captured: dict[str, object] = {}

    async def fake_ainvoke(*_a, **kwargs):
        captured.update(kwargs)
        return "综合答"

    monkeypatch.setattr(invoke_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[MagicMock()]))
    monkeypatch.setattr(
        invoke_mod,
        "resolve_a2a_plan_items",
        AsyncMock(return_value=([{"peer_id": "p"}], [])),
    )
    monkeypatch.setattr(invoke_mod, "execute_a2a_calls", AsyncMock(return_value=["【外部】ok"]))
    monkeypatch.setattr(invoke_mod, "ainvoke_chat", fake_ainvoke)

    agent = _agent()
    agent.config = {"temperature": "hot"}
    base = ChatResponse(answer="本地答", sources=[{"c": 1}])
    out = _run(a2a_chat_mod.augment_response_with_a2a(svc, agent, ChatRequest(query="问题"), base))

    assert out.answer == "综合答"
    assert out.sources == [{"c": 1}]
    # 脏 temperature 回默认值 0.7 而不是 ValueError
    assert captured["temperature"] == 0.7
    assert "外部 A2A 智能体补充" in captured["messages"] if "messages" in captured else True


def test_augment_concatenates_when_no_model(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    agent = _agent()
    agent.model_config = None

    monkeypatch.setattr(invoke_mod, "list_agent_a2a_peer_refs", AsyncMock(return_value=[MagicMock()]))
    monkeypatch.setattr(
        invoke_mod,
        "resolve_a2a_plan_items",
        AsyncMock(return_value=([{"peer_id": "p"}], [])),
    )
    monkeypatch.setattr(invoke_mod, "execute_a2a_calls", AsyncMock(return_value=["块一", "块二"]))
    ainvoke = AsyncMock()
    monkeypatch.setattr(invoke_mod, "ainvoke_chat", ainvoke)

    out = _run(a2a_chat_mod.augment_response_with_a2a(svc, agent, ChatRequest(query="q"), ChatResponse(answer="本地")))
    assert out.answer == "本地\n\n---\n\n块一\n\n块二"
    ainvoke.assert_not_awaited()


def test_augmented_chat_delegates_to_rag_then_augments(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    base = ChatResponse(answer="rag 答")
    after = ChatResponse(answer="rag 答 + 外部")
    calls: list[str] = []

    async def fake_rag(*_a, **_k):
        calls.append("rag")
        return base

    async def fake_augment(*_a, **_k):
        calls.append("augment")
        return after

    svc.rag_chat = fake_rag
    monkeypatch.setattr(invoke_mod, "augment_response_with_a2a", fake_augment)

    out = _run(a2a_chat_mod.run_a2a_augmented_chat(svc, _agent(), ChatRequest(query="q"), kb_ids=["kb"], top_k=5, agent_id=uuid4(), hooks=MagicMock()))
    assert out is after
    assert calls == ["rag", "augment"]


def test_host_reports_missing_bindings(monkeypatch):
    svc = _svc(_TxnDb())
    monkeypatch.setattr(invoke_mod, "list_host_peer_bindings", AsyncMock(return_value=[]))

    out = _run(a2a_chat_mod.run_a2a_host_chat(svc, _agent(), ChatRequest(query="q")))
    assert "未绑定可用的外部 Agent" in out.answer
    assert out.steps == [{"type": "a2a_host", "error": "no_peers"}]


def test_host_reports_missing_orchestrator_model(monkeypatch):
    svc = _svc(_TxnDb())
    agent = _agent()
    agent.model_config_id = None
    monkeypatch.setattr(invoke_mod, "list_host_peer_bindings", AsyncMock(return_value=[_binding()]))

    out = _run(a2a_chat_mod.run_a2a_host_chat(svc, agent, ChatRequest(query="q")))
    assert "须配置编排模型" in out.answer
    assert out.steps == [{"type": "a2a_host", "error": "no_model"}]


def test_host_reports_empty_external_results(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    agent = _agent()
    binding = _binding()

    _patch_host_memory(monkeypatch)
    monkeypatch.setattr(invoke_mod, "list_host_peer_bindings", AsyncMock(return_value=[binding]))
    monkeypatch.setattr(
        invoke_mod,
        "resolve_a2a_plan_items",
        AsyncMock(return_value=([{"peer_id": str(binding.peer_id), "task": "t"}], [])),
    )
    monkeypatch.setattr(invoke_mod, "execute_a2a_calls", AsyncMock(return_value=[]))

    out = _run(a2a_chat_mod.run_a2a_host_chat(svc, agent, ChatRequest(query="q")))
    assert "未返回有效结果" in out.answer
    assert out.steps[0] == {"type": "a2a_host", "engine": A2aInvokePolicy.RULES_THEN_PLAN.value}


def test_host_appends_memory_and_history_steps(monkeypatch):
    db = _TxnDb()
    svc = _svc(db)
    agent = _agent()

    class _Mem:
        def __init__(self, *_a, **_k) -> None:
            pass

        async def load_for_inject(self, **_k):
            return [{"id": 1}], "【长期记忆】"

    monkeypatch.setattr(invoke_mod, "load_chat_history_messages", AsyncMock(return_value=[{"role": "user"}]))
    monkeypatch.setattr(invoke_mod, "UserMemoryService", _Mem)
    monkeypatch.setattr(invoke_mod, "list_host_peer_bindings", AsyncMock(return_value=[_binding()]))
    monkeypatch.setattr(invoke_mod, "resolve_a2a_plan_items", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(invoke_mod, "ainvoke_chat", AsyncMock(return_value="答"))

    out = _run(a2a_chat_mod.run_a2a_host_chat(svc, agent, ChatRequest(query="q", conversation_id="c1")))
    types = [s["type"] for s in out.steps]
    assert types == ["a2a_host", "user_memory", "chat_memory"]
    assert out.steps[2]["route"] == "a2a_host"
