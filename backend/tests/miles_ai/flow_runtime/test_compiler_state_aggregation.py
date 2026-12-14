"""``compiler/state.py``：入边聚合、终点取值与 RelevanceGrade 路由。

画布上游输出 ``outputs[node_id]`` 可能是裸值，也可能是 ``{"output": ...}`` 这类
节点结构化结果；入边 ``targetHandle`` 与条件分支句柄同样来自用户可编辑 JSON。
聚合逻辑一旦取错层，下游节点会拿到整个结果 dict（例如把 ``{"output": ...,
"hits": [...]}`` 塞进 prompt），因此按 handle 逐条锁定行为。
"""

from typing import Any

import pytest

from miles_ai.flow_runtime.compiler.build import _add_conditional_edges, _make_node_runner
from miles_ai.flow_runtime.compiler.report import FlowCompileReport, _error_to_str
from miles_ai.flow_runtime.compiler.state import (
    gather_node_inputs,
    make_condition_router,
    make_relevance_grade_router,
    merge_outputs,
    resolve_final_output,
)
from miles_ai.flow_runtime.graph_analysis import build_incoming
from miles_ai.flow_runtime.types import FlowGraph

# ---------------------------------------------------------------- reducer / 聚合


def test_merge_outputs_keeps_right_precedence():
    assert merge_outputs({"a": 1, "b": 2}, {"b": 3}) == {"a": 1, "b": 3}


def test_gather_skips_upstream_without_output():
    """上游未产出（分支没走到/失败跳过）时该入边不参与聚合，不能塞 ``None``。"""
    incoming = {"n2": [("n1", "output", "input")]}

    assert gather_node_inputs("n2", incoming, {}) == {}


def test_gather_unwraps_output_envelope():
    incoming = {"n2": [("n1", "output", "prompt")]}
    outputs = {"n1": {"output": "提示词", "hits": [{"id": 1}]}}

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["prompt"] == "提示词"
    # 首个入边同时成为缺省 input；结构化结果里的 hits 作为兜底一并透出
    assert got["input"] == "提示词"
    assert got["hits"] == [{"id": 1}]


def test_gather_handles_raw_scalar_and_input_fallback():
    """没有边显式连到 ``input`` 时，首个入边值兜底 ``input``。"""
    incoming = {"n2": [("n1", "output", "query")]}
    outputs: dict[str, Any] = {"n1": "第一段"}

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["query"] == "第一段"
    assert got["input"] == "第一段"


def test_gather_explicit_input_edge_overrides_fallback():
    """显式连到 ``input`` 的边赢过 setdefault 兜底（按出现顺序后者覆盖）。"""
    incoming = {"n2": [("n1", "output", "query"), ("n3", "output", "input")]}
    outputs: dict[str, Any] = {"n1": "第一段", "n3": {"output": "第二段"}}

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["query"] == "第一段"
    assert got["input"] == "第二段"


def test_gather_branch_handles_keep_whole_result():
    """分支句柄把**整个结果 dict** 交给下游（下游要读 ``condition`` 布尔值）。

    画布上分支写在 ``sourceHandle``；此处额外兼容「分支落在 targetHandle」的
    导入图（n8n / LangFlow 的端口语义），故直接以 th=true/false 构造入边。
    """
    incoming = {"n2": [("c1", "true", "true"), ("c1", "false", "false")]}
    outputs = {"c1": {"output": "是", "condition": True}}

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["true"] == {"output": "是", "condition": True}
    assert got["false"] == {"output": "是", "condition": True}
    assert got["input"] == "是"


def test_gather_grade_handles_and_media():
    incoming = {"n2": [("g1", "good", "good"), ("m1", "output", "media")]}
    outputs = {
        "g1": {"output": "good", "relevance": "good"},
        "m1": [{"attachment_id": "a1"}],
    }

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["good"] == {"output": "good", "relevance": "good"}
    assert got["media"] == [{"attachment_id": "a1"}]


def test_gather_explicit_hits_handle_wins_over_envelope():
    incoming = {"n2": [("n1", "output", "hits")]}
    outputs = {"n1": {"output": "x", "hits": [{"id": "explicit"}]}}

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["hits"] == [{"id": "explicit"}]


def test_gather_hits_handle_from_result_without_output_key():
    """回归：ComplianceCheck 返回 ``{"passed":..., "hits":[...]}``（无 output 键）。

    整块 dict 落到 hits 句柄后，下游 GradeNode / PromptTemplate 会把 dict 当分片
    列表迭代（拿到 ``"passed"``/``"hits"`` 两个键名字符串）。
    """
    incoming = {"n2": [("cp1", "output", "hits")]}
    outputs = {"cp1": {"passed": False, "hits": [{"word": "敏感"}], "hit_count": 1}}

    got = gather_node_inputs("n2", incoming, outputs)

    assert got["hits"] == [{"word": "敏感"}]
    # ``input`` 兜底与所连句柄取同一个值（这条边交付的就是 hits 列表）
    assert got["input"] == [{"word": "敏感"}]


def test_gather_media_handle_keeps_upstream_value():
    """媒体句柄原样透传；上游给单个对象也不改写（由媒体节点自行归一）。"""
    got = gather_node_inputs("n2", {"n2": [("m1", "output", "media")]}, {"m1": {"attachment_id": "a1"}})

    assert got["media"] == {"attachment_id": "a1"}


# ---------------------------------------------------------------- 终点输出


def _fg(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> FlowGraph:
    return FlowGraph.from_dict({"nodes": nodes, "edges": edges or []})


def test_resolve_final_output_prefers_text_output():
    fg = _fg([{"id": "llm", "type": "LLMCall"}, {"id": "out", "type": "TextOutput"}])

    assert resolve_final_output(fg, {"llm": {"output": "草稿"}, "out": {"output": "答案"}}) == "答案"


def test_resolve_final_output_text_output_raw_value():
    fg = _fg([{"id": "out", "type": "TextOutput"}])

    assert resolve_final_output(fg, {"out": "裸字符串"}) == "裸字符串"


def test_resolve_final_output_skips_empty_text_output():
    """TextOutput 未产出（``None``）时不要返回 ``None``，继续找最后节点。"""
    fg = _fg([{"id": "llm", "type": "LLMCall"}, {"id": "out", "type": "TextOutput"}])

    # ``out`` 在末尾且为 None，故「最后节点输出」仍是 None；关键是纯 LLM + TextOutput
    # 组合不会因 TextOutput 空值就把 LLM 答案丢掉。
    assert resolve_final_output(fg, {"out": None, "llm": {"output": "答案"}}) == "答案"


def test_resolve_final_output_empty_text_output_falls_back_to_last_written():
    fg = _fg([{"id": "llm", "type": "LLMCall"}, {"id": "out", "type": "TextOutput"}])

    assert resolve_final_output(fg, {"out": None}) is None


def test_resolve_final_output_falls_back_to_last_node():
    fg = _fg([{"id": "llm", "type": "LLMCall"}])

    assert resolve_final_output(fg, {"llm": {"output": "末节点"}}) == "末节点"
    assert resolve_final_output(fg, {"llm": "裸末节点"}) == "裸末节点"


def test_resolve_final_output_empty_outputs():
    assert resolve_final_output(_fg([{"id": "out", "type": "TextOutput"}]), {}) is None


# ---------------------------------------------------------------- 相关性路由


def _router_outputs(value: object, grade_node: str = "g1") -> dict[str, Any]:
    return {grade_node: value}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"relevance": "good"}, "good"),
        ({"relevance": " GOOD "}, "good"),
        ({"relevance": "poor"}, "poor"),
        ({"relevance": "none"}, "none"),
        # 大小写/空白之外的未知值一律按 none 兜底（走保底话术而非误用低质量命中）
        ({"relevance": "great"}, "none"),
        ({"relevance": ""}, "none"),
        ({}, "none"),
        ("裸值", "none"),
    ],
)
def test_relevance_router_maps_dirty_values(raw: object, expected: str):
    router = make_relevance_grade_router("g1")

    assert router({"outputs": _router_outputs(raw)}) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"branch": "true"}, "true"),
        ({"branch": " FALSE "}, "false"),
        ({"branch": "yes"}, "true"),
        ({"branch": "maybe"}, "false"),
        ({}, "false"),
        ("裸值", "false"),
    ],
)
def test_condition_router_maps_branch(raw: object, expected: str):
    router = make_condition_router("c1")

    assert router({"outputs": {"c1": raw}}) == expected
    assert make_condition_router("c1")({}) == "false"


def test_relevance_router_without_outputs():
    assert make_relevance_grade_router("g1")({}) == "none"
    assert make_relevance_grade_router("g1")({"outputs": None}) == "none"


# ---------------------------------------------------------------- 编译器装配细节


def test_add_conditional_edges_ignores_unknown_conditional_type():
    """既不是 RelevanceGrade 也不是 ConditionBranch 时不接触线（防御）。"""

    class _Graph:
        def add_conditional_edges(self, *args: object, **kwargs: object) -> None:  # pragma: no cover - 不应被调用
            raise AssertionError("未知条件节点不应注册条件边")

    node_map = {"c1": {"id": "c1", "type": "TextInput"}}

    _add_conditional_edges(_Graph(), "c1", node_map, {"c1": [("n2", "true", "input")]})


def test_add_conditional_edges_wires_condition_branches():
    """回归：ConditionBranch 可编译，必须按 true/false 建分支表。

    前一次「删除不可达接线」的重构误以为 Condition 过不了编译校验，删掉了
    true/false 接线；结果该节点的两条出边既不直连、也不在分支表里，编译出的图
    在条件节点处静默断流（下游一个都不执行）。
    """
    routed: list[tuple[str, dict[str, str]]] = []

    class _Graph:
        def add_conditional_edges(self, node: str, router: Any, routes: dict[str, str]) -> None:
            routed.append((node, routes))

    node_map = {"c1": {"id": "c1", "type": "ConditionBranch"}}
    outgoing = {"c1": [("yes", "true", "input"), ("no", "false", "input"), ("x", "maybe", "input")]}

    _add_conditional_edges(_Graph(), "c1", node_map, outgoing)

    assert routed == [("c1", {"true": "yes", "false": "no"})]


def test_add_conditional_edges_skips_unknown_handles():
    routed: list[tuple[Any, Any]] = []

    class _Graph:
        def add_conditional_edges(self, node: str, router: Any, routes: dict[str, str]) -> None:
            routed.append((node, routes))

    node_map = {"g1": {"id": "g1", "type": "RelevanceGrade"}}
    outgoing = {"g1": [("n2", "good", "input"), ("n3", "weird", "input")]}

    _add_conditional_edges(_Graph(), "g1", node_map, outgoing)

    assert routed == [("g1", {"good": "n2"})]


@pytest.mark.asyncio
async def test_run_node_tolerates_non_dict_data(monkeypatch):
    """``node.data`` 写成数组时按空配置执行，而不是 ``dict.__getitem__`` 崩掉。"""
    captured: dict[str, Any] = {}

    async def fake_execute_node(ntype: str, node_data: dict[str, Any], inputs: dict[str, Any], ctx: Any) -> Any:
        captured.update(ntype=ntype, node_data=node_data, inputs=inputs)
        return {"output": "ok"}

    monkeypatch.setattr("miles_ai.flow_runtime.compiler.build.execute_node", fake_execute_node)
    fg = FlowGraph.from_dict(
        {
            "nodes": [{"id": "a", "type": "TextInput", "data": {}}, {"id": "b", "type": "LLMCall", "data": ["x"]}],
            "edges": [{"source": "a", "target": "b"}],
        }
    )
    node_map = {n["id"]: n for n in fg.nodes}
    runner = _make_node_runner("b", node_map, build_incoming(fg))

    state = {"tenant_id": "t1", "outputs": {"a": {"output": "问"}}}
    out = await runner(state, {"configurable": {}})

    assert captured["node_data"] == {}
    assert captured["inputs"]["input"] == "问"
    assert out["outputs"] == {"b": {"output": "ok"}}
    assert out["steps"][0]["node_id"] == "b"


def test_report_to_dict_roundtrip():
    report = FlowCompileReport(
        compilable=False,
        engine="builtin",
        node_order=["a"],
        node_types=["TextInput"],
        execution_layers=[["a"]],
        parallel_groups=[],
        conditional_nodes=[],
        errors=[_error_to_str({"code": "x", "message": "说明", "node_id": "a"})],
        error_details=[{"code": "x", "message": "说明", "node_id": "a"}],
    )

    dumped = report.to_dict()

    assert dumped["compilable"] is False
    assert dumped["errors"] == ["[a] 说明"]
    assert dumped["error_details"][0]["code"] == "x"


def test_error_to_str_without_node_id():
    assert _error_to_str({"code": "x", "message": "无节点"}) == "无节点"
    assert _error_to_str({"code": "x"}) == ""
