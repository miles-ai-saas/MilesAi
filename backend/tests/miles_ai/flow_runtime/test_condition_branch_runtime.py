"""ConditionBranch 在编译图里必须真的走分支（端到端）。

回归：``346f6c32`` 以「Condition 过不了编译校验」为由删掉了 true/false 接线，
但 ``ConditionBranch`` 实际注册在 ``NODE_REGISTRY`` 里、属可编译节点。删掉接线后
两条出边既不直连也不在分支表内，编译出的图在条件节点处**静默断流**：下游一个
节点都不执行，``resolve_final_output`` 只能退回条件节点自身的 ``{"branch": ...}``。
故此处真跑一次 ``ainvoke``，锁住「选中分支被执行、未选中分支不执行」。
"""

from typing import Any

import pytest

from miles_ai.flow_runtime.compiler.build import build_canvas_graph
from miles_ai.flow_runtime.compiler.state import resolve_final_output
from miles_ai.flow_runtime.nodes import registry
from miles_ai.flow_runtime.types import FlowGraph

GRAPH: dict[str, Any] = {
    "nodes": [
        {"id": "in", "type": "TextInput", "data": {}},
        {"id": "search", "type": "KnowledgeSearch", "data": {"top_k": 3}},
        {"id": "cond", "type": "ConditionBranch", "data": {"mode": "has_hits"}},
        {"id": "yes", "type": "PromptTemplate", "data": {"template": "Y"}},
        {"id": "no", "type": "PromptTemplate", "data": {"template": "N"}},
        {"id": "out_y", "type": "TextOutput", "data": {}},
        {"id": "out_n", "type": "TextOutput", "data": {}},
    ],
    "edges": [
        {"source": "in", "target": "search", "sourceHandle": "output", "targetHandle": "query"},
        {"source": "search", "target": "cond", "sourceHandle": "output", "targetHandle": "hits"},
        {"source": "cond", "target": "yes", "sourceHandle": "true", "targetHandle": "input"},
        {"source": "cond", "target": "no", "sourceHandle": "false", "targetHandle": "input"},
        {"source": "yes", "target": "out_y", "sourceHandle": "output", "targetHandle": "input"},
        {"source": "no", "target": "out_n", "sourceHandle": "output", "targetHandle": "input"},
    ],
}


async def _run(monkeypatch: pytest.MonkeyPatch, *, hits: list[dict[str, Any]]) -> tuple[Any, set[str]]:
    """用假 handler 替换检索等节点，真跑条件分支节点本身。"""
    executed: set[str] = set()

    async def fake_input(node_data: dict[str, Any], inputs: dict[str, Any], ctx: Any) -> str:
        executed.add("in")
        return "问题"

    async def fake_search(node_data: dict[str, Any], inputs: dict[str, Any], ctx: Any) -> list[dict[str, Any]]:
        executed.add("search")
        return hits

    async def fake_prompt(node_data: dict[str, Any], inputs: dict[str, Any], ctx: Any) -> str:
        executed.add(str(node_data.get("template")))
        return str(node_data.get("template"))

    async def fake_output(node_data: dict[str, Any], inputs: dict[str, Any], ctx: Any) -> Any:
        executed.add("out")
        return inputs.get("input")

    patched = {
        "TextInput": fake_input,
        "KnowledgeSearch": fake_search,
        "PromptTemplate": fake_prompt,
        "TextOutput": fake_output,
    }
    for ntype, handler in patched.items():
        monkeypatch.setitem(registry.NODE_REGISTRY, ntype, handler)

    graph = build_canvas_graph(GRAPH).compile()
    final = await graph.ainvoke({"tenant_id": "t1", "inputs": {"query": "问题"}, "outputs": {}, "steps": []})

    return resolve_final_output(FlowGraph.from_dict(GRAPH), final.get("outputs") or {}), executed


@pytest.mark.asyncio
async def test_condition_true_branch_executes(monkeypatch: pytest.MonkeyPatch):
    answer, executed = await _run(monkeypatch, hits=[{"score": 0.9, "content_preview": "片段"}])

    assert answer == "Y"
    assert {"in", "search", "Y", "out"} <= executed
    assert "N" not in executed


@pytest.mark.asyncio
async def test_condition_false_branch_executes(monkeypatch: pytest.MonkeyPatch):
    answer, executed = await _run(monkeypatch, hits=[])

    assert answer == "N"
    assert "Y" not in executed
