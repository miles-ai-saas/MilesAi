"""画布 ``graph_json`` 脏输入：不得抛 500，只出结构化诊断。

画布内容是用户可编辑的自由 JSON（画布编辑器导出、粘贴、脚本生成都算）：
``nodes`` 可能不是数组、节点可能没有 ``id``、``source`` 可能是数组、
``sourceHandle`` 可能是数字、``max_iterations`` 可能写成 ``"十次"``。
这些输入此前的表现分别是 ``TypeError: unhashable type``、``AttributeError:
'int' object has no attribute 'strip'`` 与 ``ValueError: invalid literal for int()``
——保存流程、编译预览与 Agent 对话入口都会直接 500。
"""

from typing import Any

import pytest

from miles_ai.flow_runtime.compiler import can_compile_flow_graph, validate_graph_for_compile
from miles_ai.flow_runtime.compiler.report import resolve_node_type
from miles_ai.flow_runtime.compiler.validate import DEFAULT_LOOP_ITERATIONS
from miles_ai.flow_runtime.constants import MAX_LOOP_ITERATIONS
from miles_ai.flow_runtime.graph_analysis import (
    build_incoming,
    build_outgoing,
    compute_execution_layers,
    has_cycle,
    normalize_branch_handle,
    normalize_grade_handle,
    topo_order,
)
from miles_ai.flow_runtime.types import FlowGraph

# ---------------------------------------------------------------- FlowGraph 归一化


def test_from_dict_rejects_non_list_fields():
    """``nodes``/``edges`` 写成字符串或对象时不能逐字符/逐键迭代成节点。"""
    fg = FlowGraph.from_dict({"nodes": "abc", "edges": {"a": 1}})

    assert fg.nodes == []
    assert fg.edges == []


def test_from_dict_rejects_non_dict_payload():
    assert FlowGraph.from_dict(None).nodes == []  # type: ignore[arg-type]
    assert FlowGraph.from_dict(["x"]).edges == []  # type: ignore[arg-type]


def test_from_dict_drops_nodes_without_usable_id():
    fg = FlowGraph.from_dict(
        {
            "nodes": [
                None,
                "node",
                {"data": {}},
                {"id": "   "},
                {"id": ["a"]},
                {"id": 7, "type": "TextInput"},
            ]
        }
    )

    assert [n["id"] for n in fg.nodes] == ["7"]


def test_from_dict_normalizes_numeric_ids_and_handles():
    """数值 id 与数值句柄统一成字符串：``"1"`` 才能被条件路由识别为 true。"""
    fg = FlowGraph.from_dict(
        {
            "nodes": [{"id": 1, "type": "TextInput"}, {"id": "b", "type": "TextOutput"}],
            "edges": [
                {"source": 1, "target": "b", "sourceHandle": 1, "targetHandle": 0},
                {"source_id": "a", "target_id": "b"},
                {"source": "a", "target": "b", "sourceHandle": "", "targetHandle": True},
                {"source": "a", "target": "b", "sourceHandle": ["x"]},
            ],
        }
    )

    assert [n["id"] for n in fg.nodes] == ["1", "b"]
    assert fg.edges[0]["source"] == "1"
    assert fg.edges[0]["sourceHandle"] == "1"
    assert fg.edges[0]["targetHandle"] == "0"
    # 别名端点转换成规范字段，缺省/非法句柄回退默认值
    assert fg.edges[1]["source"] == "a"
    assert fg.edges[1]["sourceHandle"] == "output"
    assert fg.edges[2]["sourceHandle"] == "output"
    assert fg.edges[2]["targetHandle"] == "input"
    assert fg.edges[3]["sourceHandle"] == "output"


def test_from_dict_drops_edges_without_both_endpoints():
    fg = FlowGraph.from_dict(
        {
            "nodes": [{"id": "a"}, {"id": "b"}],
            "edges": [
                None,
                "edge",
                {"source": "a"},
                {"target": "b"},
                {"source": {"x": 1}, "target": "b"},
                {"source": "a", "target": ["b"]},
                {"source": "a", "target": "b"},
            ],
        }
    )

    assert len(fg.edges) == 1


# ---------------------------------------------------------------- 拓扑分析不崩


def test_dirty_endpoints_do_not_break_topology_helpers():
    fg = FlowGraph.from_dict(
        {
            "nodes": [{"id": "a"}, {"id": "b"}],
            "edges": [{"source": {"a": 1}, "target": "b"}, {"source": "a", "target": "b", "sourceHandle": 1}],
        }
    )

    assert build_outgoing(fg)["a"] == [("b", "1", "input")]
    assert build_incoming(fg)["b"] == [("a", "1", "input")]
    assert topo_order(fg) == ["a", "b"]
    assert not has_cycle(fg)
    assert compute_execution_layers(fg) == [["a"], ["b"]]


def test_cycle_returns_no_layers_and_reports_error():
    """有环时 ``compute_execution_layers`` 早退（此前只有 ``has_cycle`` 被测）。"""
    fg = FlowGraph.from_dict(
        {
            "nodes": [{"id": "a"}, {"id": "b"}],
            "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
        }
    )

    assert has_cycle(fg)
    assert compute_execution_layers(fg) == []

    graph = {"nodes": [{"id": "a"}, {"id": "b"}], "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}]}
    report = validate_graph_for_compile(graph)
    assert not report.compilable
    assert any(e["code"] == "cycle" for e in report.error_details)
    assert report.node_order == []


def test_normalize_handles_accept_dirty_values():
    assert normalize_branch_handle(1) == "true"
    assert normalize_branch_handle(0) == "false"
    assert normalize_branch_handle(None) == "output"
    assert normalize_branch_handle("  YES ") == "true"
    assert normalize_branch_handle(["true"]) == "output"
    assert normalize_grade_handle(" GOOD ") == "good"
    assert normalize_grade_handle(3) == "3"
    assert normalize_grade_handle(None) == ""


# ---------------------------------------------------------------- 编译诊断


def test_validate_reports_non_list_nodes():
    report = validate_graph_for_compile({"nodes": "abc", "edges": []})

    assert not report.compilable
    assert [e["code"] for e in report.error_details] == ["invalid_node", "empty_graph"]
    assert report.engine == "builtin"


def test_validate_reports_non_list_edges():
    report = validate_graph_for_compile({"nodes": [{"id": "a", "type": "TextInput"}], "edges": "abc"})

    assert not report.compilable
    assert any(e["code"] == "invalid_edge" for e in report.error_details)


def test_validate_reports_dropped_nodes_and_edges():
    graph = {
        "nodes": [
            {"id": "a", "type": "TextInput", "data": {}},
            {"type": "TextOutput", "data": {}},
            "garbage",
        ],
        "edges": [
            {"source": "a", "target": ["b"]},
            {"source": "a", "target": "ghost"},
        ],
    }

    report = validate_graph_for_compile(graph)

    codes = [e["code"] for e in report.error_details]
    assert "invalid_node" in codes
    assert "invalid_edge" in codes
    assert not report.compilable


def test_validate_ignores_missing_node_edge_fields():
    """``nodes``/``edges`` 缺省不算「结构非法」，只报空图。"""
    report = validate_graph_for_compile({})

    assert [e["code"] for e in report.error_details] == ["empty_graph"]


def test_validate_accepts_numeric_node_data_and_missing_data():
    """``data`` 非映射（``[]``/缺省）时按空配置解析类型，仍走 ``node.type``。"""
    graph = {
        "nodes": [
            {"id": "a", "type": "TextInput", "data": []},
            {"id": "b", "type": "TextOutput"},
        ],
        "edges": [{"source": "a", "target": "b"}],
    }

    report = validate_graph_for_compile(graph)

    assert report.compilable
    assert report.node_types == ["TextInput", "TextOutput"]
    assert resolve_node_type({"id": "x", "data": ["oops"], "node_type": "LoopNode"}) == "LoopNode"


def test_validate_numeric_endpoint_ids_still_compile():
    """数值 id 归一成字符串后，端点与节点声明必须仍然对得上。"""
    graph = {
        "nodes": [{"id": 1, "type": "TextInput"}, {"id": 2, "type": "TextOutput"}],
        "edges": [{"source": 1, "target": 2}],
    }

    report = validate_graph_for_compile(graph)

    assert report.compilable
    assert report.node_order == ["1", "2"]


# ---------------------------------------------------------------- LoopNode 参数


def _loop_graph(max_iterations: Any) -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "loop", "type": "LoopNode", "data": {"sub_flow_id": "f1", "max_iterations": max_iterations}},
        ],
        "edges": [],
    }


def test_loop_max_iterations_defaults_when_absent():
    report = validate_graph_for_compile(_loop_graph(None))

    assert DEFAULT_LOOP_ITERATIONS == 10
    assert report.compilable
    assert not [e for e in report.error_details if e["code"] == "invalid_max_iterations"]


def test_loop_max_iterations_dirty_string_is_structured_error():
    """``"十次"`` 此前让 ``int()`` 抛 ValueError —— 保存流程即 500。"""
    report = validate_graph_for_compile(_loop_graph("十次"))

    assert not report.compilable
    err = next(e for e in report.error_details if e["code"] == "invalid_max_iterations")
    assert err["node_id"] == "loop"
    assert "十次" in err["message"]


@pytest.mark.parametrize("value", [0, -3, True, [1], MAX_LOOP_ITERATIONS + 1, "3.5x"])
def test_loop_max_iterations_out_of_range(value: Any):
    report = validate_graph_for_compile(_loop_graph(value))

    assert not report.compilable
    assert any(e["code"] == "invalid_max_iterations" for e in report.error_details)


@pytest.mark.parametrize("value", [1, 100, "5", 7.0])
def test_loop_max_iterations_accepts_flexible_scalars(value: Any):
    report = validate_graph_for_compile(_loop_graph(value))

    assert report.compilable
    assert not [e for e in report.error_details if e["code"] == "invalid_max_iterations"]


def test_can_compile_shortcut_on_dirty_graph():
    assert can_compile_flow_graph({"nodes": "abc"}) is False


# ---------------------------------------------------------------- 节点 data 非映射


def test_platform_tool_with_non_dict_data_reports_missing_slug():
    """``data`` 写成数组时按空配置校验，报「须配置 tool_slug」而不是崩掉。"""
    graph = {"nodes": [{"id": "t1", "type": "PlatformTool", "data": ["slug"]}], "edges": []}

    report = validate_graph_for_compile(graph)

    assert not report.compilable
    assert any(e["code"] == "missing_tool_slug" and e["node_id"] == "t1" for e in report.error_details)


def test_sub_flow_with_non_dict_data_reports_missing_id():
    graph = {"nodes": [{"id": "s1", "type": "SubFlow", "data": "f1"}], "edges": []}

    report = validate_graph_for_compile(graph)

    assert not report.compilable
    assert any(e["code"] == "missing_sub_flow_id" and e["node_id"] == "s1" for e in report.error_details)


def test_loop_without_sub_flow_id_reports_both_errors():
    graph = {"nodes": [{"id": "l1", "type": "LoopNode", "data": {"max_iterations": "十次"}}], "edges": []}

    report = validate_graph_for_compile(graph)

    codes = {e["code"] for e in report.error_details}
    assert {"missing_sub_flow_id", "invalid_max_iterations"} <= codes


def test_platform_tool_slug_alias_and_condition_edges():
    """``slug`` 是 ``tool_slug`` 的兼容别名；条件节点两条分支齐全即可编译。"""
    graph = {
        "nodes": [
            {"id": "t1", "type": "PlatformTool", "data": {"slug": "web_search"}},
            {"id": "c1", "type": "ConditionBranch", "data": {}},
            {"id": "out", "type": "TextOutput", "data": {}},
        ],
        "edges": [
            {"source": "t1", "target": "c1"},
            {"source": "c1", "target": "out", "sourceHandle": "true"},
            {"source": "c1", "target": "out", "sourceHandle": "false"},
        ],
    }

    report = validate_graph_for_compile(graph)

    # ConditionBranch 在 NODE_REGISTRY 内，属可编译节点：分支齐全即整体可编译
    assert report.compilable
    assert report.conditional_nodes == ["c1"]
