"""``rag_qa`` 节点：脏配置不得打 500，节点轨迹要可用于诊断。

``agent.config`` 是用户在智能体设置里手写的 JSON：``relevance_threshold`` 可能写成
``"高"``、``rag_max_retries`` 写成 ``"三次"``、``use_llm_grade`` 写成字符串
``"false"``。旧的直接 ``float()`` / ``int()`` / ``bool()`` 会分别抛 ValueError、
把字符串 ``"false"`` 当成「真」、把 ``"3"`` 当 0 次重试。
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

import miles_ai.rag.graph.rag_qa as rag_qa_mod
from miles_ai.rag.graph.compiled import (
    bind_rag_graph,
    get_compiled_rag_graph,
    unbind_rag_graph,
)
from miles_ai.rag.graph.constants import RELEVANCE_GOOD, RELEVANCE_NONE, RELEVANCE_POOR
from miles_ai.rag.graph.rag_qa import (
    build_rag_qa_graph,
    grade_documents,
    prepare_retry,
    retrieve,
    route_after_grade,
)
from miles_ai.rag.graph.runner import run_rag_workflow, should_use_langgraph_rag
from miles_core.models.agent import Agent


def _grade_state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "tenant_id": str(uuid4()),
        "query": "问题",
        "system_prompt": "你是助手",
        "hits": [{"content_preview": "片段", "score": 0.8}],
    }
    state.update(overrides)
    return state


# ---------------------------------------------------------------- 分数/阈值收敛


@pytest.mark.parametrize("threshold", ["高", None, [1], {"x": 1}, "0.9", 0.9, -1, 5])
@pytest.mark.asyncio
async def test_grade_threshold_dirty_values_do_not_raise(threshold: Any):
    out = await grade_documents(_grade_state(relevance_threshold=threshold), {})

    assert out["relevance"] in (RELEVANCE_GOOD, RELEVANCE_POOR)
    step = out["steps"][0]
    assert step["node"] == "grade_documents"
    assert 0.0 <= step["threshold"] <= 1.0


@pytest.mark.asyncio
async def test_grade_threshold_clamped_to_unit_interval():
    out = await grade_documents(_grade_state(relevance_threshold=5, hits=[{"score": 0.9}]), {})

    assert out["steps"][0]["threshold"] == 1.0
    assert out["relevance"] == RELEVANCE_POOR


@pytest.mark.asyncio
async def test_grade_llm_grade_empty_answer_keeps_score_grade():
    """LLM 判分返回空串时不能把 relevance 覆盖成空（否则路由落到 unknown）。"""
    config = {"configurable": {"model": MagicMock()}}
    with patch.object(rag_qa_mod, "llm_grade_relevance", new_callable=AsyncMock, return_value=("", "")):
        out = await grade_documents(_grade_state(use_llm_grade=True), config)

    assert out["relevance"] == RELEVANCE_GOOD
    assert out["steps"][0]["grade_method"] == "score"


@pytest.mark.asyncio
async def test_grade_llm_grade_failure_falls_back_to_score():
    config = {"configurable": {"model": MagicMock()}}
    with patch.object(
        rag_qa_mod,
        "llm_grade_relevance",
        new_callable=AsyncMock,
        side_effect=RuntimeError("模型超时"),
    ):
        out = await grade_documents(_grade_state(use_llm_grade=True), config)

    step = out["steps"][0]
    assert step["grade_method"] == "score_fallback"
    assert "模型超时" in step["reason"]


# ---------------------------------------------------------------- 路由/重试


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"relevance": RELEVANCE_NONE}, "fallback"),
        ({"relevance": RELEVANCE_POOR}, "retry"),
        ({"relevance": RELEVANCE_POOR, "retry_count": 1}, "fallback"),
        ({"relevance": RELEVANCE_POOR, "retry_count": "1", "max_retries": "1"}, "fallback"),
        # 负数重试计数夹到 0；max_retries 写成 "两次" 回退默认 1 → 还能再试一次
        ({"relevance": RELEVANCE_POOR, "retry_count": -5, "max_retries": "两次"}, "retry"),
        ({"relevance": RELEVANCE_POOR, "retry_count": "bad", "max_retries": 0}, "fallback"),
        ({"relevance": RELEVANCE_GOOD}, "generate"),
    ],
)
def test_route_with_dirty_counters(state: dict[str, Any], expected: str):
    assert route_after_grade(state) == expected  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_prepare_retry_doubles_top_k_with_cap():
    out = await prepare_retry({"retry_count": 0, "top_k": 5})

    assert out["retry_count"] == 1
    assert out["top_k"] == 10
    assert out["steps"][0] == {
        "type": "retry",
        "node": "prepare_retry",
        "retry_count": 1,
        "top_k": 10,
    }


@pytest.mark.asyncio
async def test_prepare_retry_caps_top_k_and_sanitizes():
    assert (await prepare_retry({"top_k": 50}))["top_k"] == 20
    assert (await prepare_retry({"top_k": "abc"}))["top_k"] == 10


# ---------------------------------------------------------------- 检索节点


@pytest.mark.asyncio
async def test_retrieve_sanitizes_top_k_and_missing_kb_ids(monkeypatch):
    captured: dict[str, Any] = {}

    class _Session:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *exc: object) -> bool:
            return False

    async def fake_retrieve_hits(query: str, **kwargs: Any) -> list[dict[str, Any]]:
        captured.update(query=query, **kwargs)
        return [{"score": None}, {"score": "0.4"}, "脏命中"]

    monkeypatch.setattr(rag_qa_mod, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(rag_qa_mod, "retrieve_hits", fake_retrieve_hits)

    state = {"tenant_id": str(uuid4()), "query": "  问  ", "top_k": "abc"}
    out = await retrieve(state, {"configurable": {}})  # type: ignore[arg-type]

    assert captured["query"] == "问"
    assert captured["kb_ids"] == []
    assert captured["top_k"] == 5
    # None/字符串/非 dict 命中都不能让 max() 抛 TypeError
    assert out["steps"][0]["top_score"] == 0.4


@pytest.mark.asyncio
async def test_retrieve_rejects_bad_tenant_id(monkeypatch):
    with pytest.raises(ValueError):
        await retrieve({"tenant_id": "不是 UUID", "query": "问"}, {"configurable": {}})  # type: ignore[arg-type]


# ---------------------------------------------------------------- 图装配


def test_build_rag_qa_graph_structure():
    graph = build_rag_qa_graph()
    nodes = set(graph.nodes)

    assert {"retrieve", "grade_documents", "prepare_retry", "generate", "fallback"} == nodes
    graph.compile()  # 可编译（无 checkpointer）


def test_compiled_graph_helpers_roundtrip():
    unbind_rag_graph()
    fallback_graph = get_compiled_rag_graph()
    assert fallback_graph is not None
    # 未绑定时不缓存：两次调用各编译一个新实例
    assert get_compiled_rag_graph() is not fallback_graph

    with patch("miles_integrations.langgraph.checkpointer.get_checkpointer", return_value=None):
        bind_rag_graph()
    bound = get_compiled_rag_graph()
    assert get_compiled_rag_graph() is bound

    unbind_rag_graph()
    assert get_compiled_rag_graph() is not bound


# ---------------------------------------------------------------- agent.config 收敛


def _agent(config: dict[str, Any]) -> Agent:
    return Agent(id=uuid4(), tenant_id=uuid4(), name="t", config=config)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, True),
        ({"use_langgraph_rag": False}, False),
        ({"use_langgraph_rag": "false"}, False),
        ({"use_langgraph_rag": "0"}, False),
        ({"use_langgraph_rag": "true"}, True),
        ({"use_langgraph_rag": None}, True),
        ({"runtime_mode": "legacy"}, False),
        ({"runtime_mode": " LEGACY "}, False),
        ({"runtime_mode": "autonomous"}, False),
        ({"runtime_mode": "chat"}, True),
    ],
)
def test_should_use_langgraph_rag_normalizes_config(config: dict[str, Any], expected: bool):
    assert should_use_langgraph_rag(_agent(config), kb_ids=["kb"]) is expected


@pytest.mark.asyncio
async def test_run_rag_workflow_sanitizes_agent_config(monkeypatch):
    """脏配置收敛后进入图状态：字符串 "false" 不能开启 LLM 判分，重试次数要夹取。"""
    seen: dict[str, Any] = {}

    class _Graph:
        async def ainvoke(self, initial: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
            seen.update(initial)
            return {"answer": "答案", "hits": [{"score": 0.9}], "steps": [{"type": "graph_start"}]}

    monkeypatch.setattr("miles_ai.rag.graph.runner.get_compiled_rag_graph", lambda: _Graph())

    answer, hits, steps = await run_rag_workflow(
        model=MagicMock(),
        system_prompt="你是助手",
        query="问题",
        kb_ids=["kb"],
        tenant_id=uuid4(),
        agent_id=uuid4(),
        agent_config={
            "rag_max_retries": "三次",
            "relevance_threshold": "高",
            "use_llm_grade": "false",
        },
    )

    assert answer == "答案"
    assert hits == [{"score": 0.9}]
    assert steps == [{"type": "graph_start"}]
    assert seen["max_retries"] == 1
    assert seen["relevance_threshold"] == 0.35
    assert seen["use_llm_grade"] is False


@pytest.mark.asyncio
async def test_run_rag_workflow_clamps_out_of_range_config(monkeypatch):
    seen: dict[str, Any] = {}

    class _Graph:
        async def ainvoke(self, initial: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
            seen.update(initial)
            return {}

    monkeypatch.setattr("miles_ai.rag.graph.runner.get_compiled_rag_graph", lambda: _Graph())

    answer, hits, steps = await run_rag_workflow(
        model=MagicMock(),
        system_prompt="p",
        query="q",
        kb_ids=["kb"],
        tenant_id=uuid4(),
        agent_id=uuid4(),
        top_k=0,
        temperature=-1,
        agent_config={"rag_max_retries": 100, "relevance_threshold": 9},
    )

    assert (answer, hits, steps) == ("", [], [])
    assert seen["max_retries"] == 5
    assert seen["relevance_threshold"] == 1.0
    assert seen["top_k"] == 1
    assert seen["temperature"] == 0.0
