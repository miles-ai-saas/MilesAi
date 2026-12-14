"""``graph_analysis``：执行层、终点判定与答案流式节点识别。

这些函数决定「哪些节点并行」「哪些节点可以往对话气泡推 token」。流式节点选错
要么把中间 LLMCall 的草稿吐给用户，要么让答案节点不再流式（退化成整段返回）。
"""

from typing import Any

from miles_ai.flow_runtime.compiler.report import resolve_node_type
from miles_ai.flow_runtime.graph_analysis import (
    compute_execution_layers,
    dangling_edge_endpoints,
    find_answer_stream_llm_nodes,
    find_end_nodes,
    find_start_nodes,
    has_cycle,
    topo_order,
)
from miles_ai.flow_runtime.types import FlowGraph


def _fg(nodes: list[str | dict[str, Any]], edges: list[tuple[str, str]]) -> FlowGraph:
    return FlowGraph.from_dict(
        {
            "nodes": [n if isinstance(n, dict) else {"id": n} for n in nodes],
            "edges": [{"source": s, "target": t} for s, t in edges],
        }
    )


def test_execution_layers_group_parallel_branches():
    fg = _fg(["a", "b", "c", "d"], [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")])

    assert compute_execution_layers(fg) == [["a"], ["b", "c"], ["d"]]
    assert topo_order(fg)[0] == "a"
    assert not has_cycle(fg)
    assert find_start_nodes(fg) == ["a"]


def test_topology_ignores_edges_to_undeclared_nodes():
    """指向未声明节点的边只由 ``dangling_edge_endpoints`` 报错，拓扑计算要跳过。"""
    fg = _fg(["a"], [("a", "ghost"), ("ghost", "a")])

    assert dangling_edge_endpoints(fg) == ["ghost"]
    assert topo_order(fg) == ["a"]
    assert compute_execution_layers(fg) == [["a"]]


def test_partial_cycle_is_detected():
    """回归：``a→b→c→b`` 这种「有入口但有环」的图必须判定不可编译。

    旧实现用 ``topo_order`` 判环，而 ``topo_order`` 有环时会补全成节点声明顺序，
    长度恒等 -> 永远返回 False，图会一路进 LangGraph，直到递归上限抛
    ``GraphRecursionError``（HTTP 500）。
    """
    fg = _fg(["a", "b", "c"], [("a", "b"), ("b", "c"), ("c", "b")])

    assert has_cycle(fg)
    assert compute_execution_layers(fg) == []
    # 有环时 topo_order 仍给声明顺序（供诊断展示）
    assert topo_order(fg) == ["a", "b", "c"]


def test_duplicate_node_ids_do_not_fake_a_cycle():
    """重复 id 让去重后的节点数变少，不能被误判成环。"""
    fg = _fg(["a", "a", "b"], [("a", "b")])

    assert not has_cycle(fg)


def test_find_end_nodes_prefers_nodes_without_outgoing_edges():
    fg = _fg([{"id": "llm", "type": "LLMCall"}, {"id": "out", "type": "TextOutput"}], [("llm", "out")])

    assert find_end_nodes(fg, resolve_node_type) == ["out"]


def test_find_end_nodes_falls_back_to_text_output_when_all_have_outgoing():
    """全节点都有出边（例如终点指回入口的画布）时按 TextOutput 类型兜底。"""
    fg = _fg([{"id": "out", "type": "TextOutput"}, {"id": "x", "type": "LLMCall"}], [("out", "x"), ("x", "out")])

    assert find_end_nodes(fg, resolve_node_type) == ["out"]


def test_answer_stream_targets_llm_at_end():
    fg = _fg([{"id": "llm", "type": "LLMCall", "data": {}}, {"id": "x", "type": "PromptTemplate"}], [])
    # 终点集合 = 无出边节点 = llm + x；其中 LLMCall 直接可流式
    assert find_answer_stream_llm_nodes(fg, resolve_node_type) == frozenset({"llm"})


def test_answer_stream_targets_llm_feeding_text_output():
    """LLM 只喂 TextOutput 时也要能流式（终端是 TextOutput 而非 LLM 的常见画布）。"""
    fg = _fg(
        [{"id": "llm", "type": "LLMCall"}, {"id": "out", "type": "TextOutput"}],
        [("llm", "out")],
    )

    assert find_answer_stream_llm_nodes(fg, resolve_node_type) == frozenset({"llm"})


def test_answer_stream_ignores_midstream_llm():
    """中间 LLMCall（后面还接节点）不得推 token，否则草稿会混进对话气泡。"""
    fg = _fg(
        [
            {"id": "llm1", "type": "LLMCall"},
            {"id": "llm2", "type": "LLMCall"},
            {"id": "out", "type": "TextOutput"},
        ],
        [("llm1", "llm2"), ("llm2", "out")],
    )

    assert find_answer_stream_llm_nodes(fg, resolve_node_type) == frozenset({"llm2"})


def test_answer_stream_ignores_text_output_fed_by_non_llm():
    fg = _fg(
        [{"id": "tool", "type": "PlatformTool"}, {"id": "out", "type": "TextOutput"}],
        [("tool", "out")],
    )

    assert find_answer_stream_llm_nodes(fg, resolve_node_type) == frozenset()


def test_answer_stream_without_any_candidate():
    fg = _fg([{"id": "t", "type": "TextInput"}], [])

    assert find_answer_stream_llm_nodes(fg, resolve_node_type) == frozenset()
