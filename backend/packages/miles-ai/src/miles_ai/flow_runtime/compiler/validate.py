"""画布图编译前校验。"""

from typing import Any

from miles_ai.flow_runtime.compiler.report import (
    SUPPORTED_CANVAS_NODE_TYPES,
    FlowCompileReport,
    _compile_error,
    _error_to_str,
    resolve_node_type,
)
from miles_ai.flow_runtime.constants import MAX_LOOP_ITERATIONS, CanvasNodeType
from miles_ai.flow_runtime.graph_analysis import (
    GRADE_BRANCH_HANDLES,
    build_outgoing,
    compute_execution_layers,
    dangling_edge_endpoints,
    find_start_nodes,
    has_cycle,
    normalize_branch_handle,
    normalize_grade_handle,
    topo_order,
)
from miles_ai.flow_runtime.types import FlowGraph
from miles_common.values import as_int

#: LoopNode 未配置 ``max_iterations`` 时的迭代次数。
DEFAULT_LOOP_ITERATIONS = 10


def _node_data(node: dict[str, Any]) -> dict[str, Any]:
    """节点 ``data`` 收敛成 dict；画布可写成数组/字符串/缺省。"""
    data = node.get("data")
    return data if isinstance(data, dict) else {}


def validate_graph_for_compile(graph: dict[str, Any]) -> FlowCompileReport:
    """
    分析画布是否可编译为 LangGraph。

    ``execution_layers``：同层可并行；``parallel_groups`` 为层内节点数 >1 的子集。
    ``engine``：可编译时为 ``langgraph``，否则 ``builtin``（仅诊断，不执行）。
    """
    payload = graph if isinstance(graph, dict) else {}
    fg = FlowGraph.from_dict(payload)
    error_details: list[dict[str, Any]] = []

    def add_error(code: str, message: str, *, node_id: str | None = None) -> None:
        error_details.append(_compile_error(code, message, node_id=node_id))

    # ``FlowGraph.from_dict`` 会丢弃无法识别的节点/连线；此处把「被丢掉」变成可读的
    # 结构化错误。否则用户只会看到「流程图为空」或「缺少入口节点」，与真正的病因无关。
    raw_nodes = payload.get("nodes")
    if raw_nodes is not None and not isinstance(raw_nodes, list):
        add_error("invalid_node", "graph_json.nodes 须为数组")
    elif isinstance(raw_nodes, list) and len(fg.nodes) != len(raw_nodes):
        add_error("invalid_node", "存在无法识别的节点（须为对象且 id 非空），已忽略")
    raw_edges = payload.get("edges")
    if raw_edges is not None and not isinstance(raw_edges, list):
        add_error("invalid_edge", "graph_json.edges 须为数组")
    elif isinstance(raw_edges, list) and len(fg.edges) != len(raw_edges):
        add_error("invalid_edge", "存在无法识别的连线（source/target 须为非空标量），已忽略")

    if not fg.nodes:
        add_error("empty_graph", "流程图为空")
        return FlowCompileReport(
            compilable=False,
            engine="builtin",
            node_order=[],
            node_types=[],
            execution_layers=[],
            parallel_groups=[],
            conditional_nodes=[],
            errors=[_error_to_str(e) for e in error_details],
            error_details=error_details,
        )

    # 连线引用未声明的节点要先报出来：拓扑排序对这类 id 会取不到 in_degree
    for unknown in dangling_edge_endpoints(fg):
        add_error("unknown_edge_endpoint", f"连线引用了不存在的节点: {unknown}", node_id=unknown)

    if has_cycle(fg):
        add_error("cycle", "流程图存在环，无法编译")

    node_map = {n["id"]: n for n in fg.nodes}
    order = topo_order(fg) if not has_cycle(fg) else []
    layers = compute_execution_layers(fg)
    parallel_groups = [layer for layer in layers if len(layer) > 1]
    conditional_nodes: list[str] = []
    outgoing = build_outgoing(fg)

    types: list[str] = []
    for nid in order:
        # ``order`` 与 ``node_map`` 同源于 ``fg``，故必然命中（无环时是拓扑序，
        # 有环时退回声明顺序）。
        node = node_map[nid]
        ntype = resolve_node_type(node)
        types.append(ntype)
        if ntype not in SUPPORTED_CANVAS_NODE_TYPES:
            add_error(
                "unknown_node_type",
                f"节点类型 {ntype!r} 暂不支持 LangGraph 编译",
                node_id=nid,
            )
        if ntype == CanvasNodeType.PLATFORM_TOOL:
            node_data = _node_data(node)
            slug = str(node_data.get("tool_slug") or node_data.get("slug") or "").strip()
            if not slug:
                add_error(
                    "missing_tool_slug",
                    "平台工具节点须配置 tool_slug",
                    node_id=nid,
                )
        if ntype == CanvasNodeType.SUB_FLOW:
            node_data = _node_data(node)
            if not str(node_data.get("sub_flow_id") or "").strip():
                add_error(
                    "missing_sub_flow_id",
                    "SubFlow 节点须配置 sub_flow_id",
                    node_id=nid,
                )
        if ntype == CanvasNodeType.LOOP:
            node_data = _node_data(node)
            if not str(node_data.get("sub_flow_id") or "").strip():
                add_error(
                    "missing_sub_flow_id",
                    "LoopNode 须配置 sub_flow_id",
                    node_id=nid,
                )
            # 画布配置是自由 JSON：``"十次"`` / 数组 / ``true`` 都不能让 int() 抛
            # ValueError（保存流程即 500）。收敛失败（含 0、负数）统一报可读错误。
            raw_iterations = node_data.get("max_iterations")
            iterations = DEFAULT_LOOP_ITERATIONS if raw_iterations in (None, "") else as_int(raw_iterations, 0)
            if iterations < 1 or iterations > MAX_LOOP_ITERATIONS:
                add_error(
                    "invalid_max_iterations",
                    f"LoopNode max_iterations 须为 1–{MAX_LOOP_ITERATIONS} 的整数，当前: {raw_iterations!r}",
                    node_id=nid,
                )
        if ntype == CanvasNodeType.CONDITION:
            conditional_nodes.append(nid)
            handles = {normalize_branch_handle(sh) for _, sh, _ in outgoing.get(nid, [])}
            if "true" not in handles or "false" not in handles:
                add_error(
                    "incomplete_condition_edges",
                    "条件节点须同时连出 sourceHandle=true 与 false 两条边",
                    node_id=nid,
                )
        if ntype == CanvasNodeType.RELEVANCE_GRADE:
            conditional_nodes.append(nid)
            handles = {normalize_grade_handle(sh) for _, sh, _ in outgoing.get(nid, [])}
            missing = GRADE_BRANCH_HANDLES - handles
            if missing:
                add_error(
                    "incomplete_grade_edges",
                    f"相关性评分节点须连出 good/poor/none 分支，缺少: {', '.join(sorted(missing))}",
                    node_id=nid,
                )

    if not find_start_nodes(fg):
        add_error("no_entry", "缺少入口节点（无入边的节点）")

    errors = [_error_to_str(e) for e in error_details]
    compilable = not error_details
    return FlowCompileReport(
        compilable=compilable,
        engine="langgraph" if compilable else "builtin",
        node_order=order,
        node_types=types,
        execution_layers=layers,
        parallel_groups=parallel_groups,
        conditional_nodes=conditional_nodes,
        errors=errors,
        error_details=error_details,
    )


def can_compile_flow_graph(graph: dict[str, Any]) -> bool:
    """快捷判断 compilable。"""
    return validate_graph_for_compile(graph).compilable
