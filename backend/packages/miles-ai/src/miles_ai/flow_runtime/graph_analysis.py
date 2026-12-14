"""
画布 ``graph_json`` 结构分析（环检测、并行层、条件边）。

供 ``flow_runtime.compiler`` 在编译前校验拓扑：
- ``has_cycle`` / ``topo_order``：可否 DAG 编译
- ``compute_execution_layers``：同层节点可并行（报告 ``parallel_groups``）
- ``normalize_branch_handle``：ConditionBranch 的 sourceHandle → true/false
- ``find_start_nodes`` / ``find_end_nodes``：接 START / END
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from miles_ai.flow_runtime.constants import TEXT_OUTPUT_NODE_TYPES
from miles_ai.flow_runtime.types import (
    DEFAULT_SOURCE_HANDLE,
    DEFAULT_TARGET_HANDLE,
    FlowGraph,
    as_handle,
    as_node_id,
)
from miles_ai.rag.graph.constants import GRADE_BRANCH_HANDLES


def _edge_endpoints(edge: dict[str, Any]) -> tuple[str, str, str, str]:
    """统一 React Flow 边字段（source/target + Handle），并收敛成字符串。

    ``sourceHandle`` 写成数字时若原样传出，``normalize_branch_handle`` 里的
    ``.strip()`` 会抛 ``AttributeError``；端点写成数组时又会成为不可哈希的 dict key。
    两种都是画布 JSON 的脏输入，统一在入口收敛。
    """
    src = as_node_id(edge.get("source") or edge.get("source_id"))
    tgt = as_node_id(edge.get("target") or edge.get("target_id"))
    sh = as_handle(edge.get("sourceHandle"), DEFAULT_SOURCE_HANDLE)
    th = as_handle(edge.get("targetHandle"), DEFAULT_TARGET_HANDLE)
    return src, tgt, sh, th


def build_outgoing(fg: FlowGraph) -> dict[str, list[tuple[str, str, str]]]:
    """source -> [(target, sourceHandle, targetHandle)]。"""
    outgoing: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for edge in fg.edges:
        src, tgt, sh, th = _edge_endpoints(edge)
        if src and tgt:
            outgoing[src].append((tgt, sh, th))
    return outgoing


def build_incoming(fg: FlowGraph) -> dict[str, list[tuple[str, str, str]]]:
    """target -> [(source, sourceHandle, targetHandle)]"""
    incoming: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for edge in fg.edges:
        src, tgt, sh, th = _edge_endpoints(edge)
        if src and tgt:
            incoming.setdefault(tgt, []).append((src, sh, th))
    return incoming


def dangling_edge_endpoints(fg: FlowGraph) -> list[str]:
    """被连线引用却未在 ``nodes`` 里声明的节点 id（去重、保持出现顺序）。

    画布是前端可编辑的自由结构，连线可以先于节点出现；调用方应据此报结构化错误，
    而不是让拓扑排序对未声明的 id 做 ``deps[child] -= 1``（会抛 ``KeyError``）。
    """
    node_ids = {n["id"] for n in fg.nodes}
    unknown: dict[str, None] = {}
    for edge in fg.edges:
        src, tgt, _, _ = _edge_endpoints(edge)
        for endpoint in (src, tgt):
            if endpoint and endpoint not in node_ids:
                unknown.setdefault(endpoint, None)
    return list(unknown)


def _in_degrees(fg: FlowGraph) -> dict[str, int]:
    """已声明节点的入度；**端点未声明的边不计入**。

    画布连线可以先于节点出现（用户删了节点但留下连线）。若把这类边算进入度，
    目标节点永远进不了队列，``_kahn_order`` 少一个节点，``has_cycle`` 就会把
    「有悬空连线的正常图」误报成「有环」（用户看到「流程图存在环」而非
    「连线引用了不存在的节点」）。
    """
    declared = {n["id"] for n in fg.nodes}
    deps = dict.fromkeys(declared, 0)
    for edge in fg.edges:
        src, tgt, _, _ = _edge_endpoints(edge)
        if src in deps and tgt in deps:
            deps[tgt] += 1
    return deps


def _kahn_order(fg: FlowGraph) -> list[str]:
    """Kahn 拓扑排序的**真实**结果：有环时返回环之前的部分顺序（不补全）。"""
    deps = _in_degrees(fg)
    queue = [nid for nid, d in deps.items() if d == 0]
    order: list[str] = []
    children: dict[str, list[str]] = defaultdict(list)
    for edge in fg.edges:
        src, tgt, _, _ = _edge_endpoints(edge)
        if src and tgt:
            children[src].append(tgt)
    while queue:
        nid = queue.pop(0)
        order.append(nid)
        for child in children.get(nid, []):
            if child not in deps:
                # 指向未声明的节点：忽略（由 dangling_edge_endpoints 报错）
                continue
            deps[child] -= 1
            if deps[child] == 0:
                queue.append(child)
    return order


def topo_order(fg: FlowGraph) -> list[str]:
    """Kahn 拓扑排序；有环时退回节点声明顺序。"""
    order = _kahn_order(fg)
    node_ids = {n["id"] for n in fg.nodes}
    return order if len(order) == len(node_ids) else [n["id"] for n in fg.nodes]


def has_cycle(fg: FlowGraph) -> bool:
    """是否存在有向环（不可编译 LangGraph）。

    不能用 ``topo_order`` 判断：它在有环时会补全成「节点声明顺序」，长度恒等于
    节点数，于是环永远检测不到（旧实现即如此，``cycle`` 诊断因此是死代码，
    带环的画布会一路进 LangGraph，运行到递归上限才报 ``GraphRecursionError``）。
    """
    return len(_kahn_order(fg)) != len({n["id"] for n in fg.nodes})


def compute_execution_layers(fg: FlowGraph) -> list[list[str]]:
    """按依赖分批；同层节点可并行执行。"""
    if has_cycle(fg):
        return []

    children: dict[str, list[str]] = defaultdict(list)
    for edge in fg.edges:
        src, tgt, _, _ = _edge_endpoints(edge)
        if src and tgt:
            children[src].append(tgt)

    in_degree = _in_degrees(fg)
    # 用去重后的声明顺序：画布复制节点时偶发重复 id，重复项会让分层多出一层同名节点。
    node_ids = list(in_degree)
    layers: list[list[str]] = []
    queue = [nid for nid in node_ids if in_degree[nid] == 0]

    while queue:
        layers.append(list(queue))
        next_queue: list[str] = []
        for nid in queue:
            for child in children.get(nid, []):
                if child not in in_degree:
                    # 指向未声明的节点：忽略（由 dangling_edge_endpoints 报错）
                    continue
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_queue.append(child)
        queue = next_queue

    # 有环已在上方早退，Kahn 必然处理完全部节点。
    return layers


def normalize_branch_handle(handle: object) -> str:
    """条件边 sourceHandle 归一化为 true/false。"""
    h = as_handle(handle, DEFAULT_SOURCE_HANDLE).lower()
    if h in ("true", "yes", "1", "branch_true"):
        return "true"
    if h in ("false", "no", "0", "branch_false"):
        return "false"
    return h


def normalize_grade_handle(handle: object) -> str:
    """RelevanceGrade 条件边 sourceHandle → good / poor / none。"""
    h = as_handle(handle, "").lower()
    if h in GRADE_BRANCH_HANDLES:
        return h
    return h


def find_start_nodes(fg: FlowGraph) -> list[str]:
    """无入边的节点（流程入口）。"""
    incoming = build_incoming(fg)
    return [n["id"] for n in fg.nodes if not incoming.get(n["id"])]


def find_end_nodes(fg: FlowGraph, resolve_type) -> list[str]:
    """无出边节点，或 TextOutput 类型节点。"""
    outgoing = build_outgoing(fg)
    ends = [n["id"] for n in fg.nodes if not outgoing.get(n["id"])]
    if ends:
        return ends
    return [n["id"] for n in fg.nodes if resolve_type(n) in TEXT_OUTPUT_NODE_TYPES]


def find_answer_stream_llm_nodes(fg: FlowGraph, resolve_type) -> frozenset[str]:
    """可对 ``on_delta`` 推送的 LLM 节点：终点 LLM，或直接喂入 TextOutput 的 LLM。

    避免中间 LLMCall 污染对话气泡；找不到则返回空集（该次运行不流式）。
    """
    from miles_ai.flow_runtime.constants import CanvasNodeType

    node_map = {n["id"]: n for n in fg.nodes if n.get("id")}
    ends = find_end_nodes(fg, resolve_type)
    llm_ends = {nid for nid in ends if nid in node_map and resolve_type(node_map[nid]) == CanvasNodeType.LLM_CALL}
    if llm_ends:
        return frozenset(llm_ends)

    incoming = build_incoming(fg)
    feeders: set[str] = set()
    for eid in ends:
        if eid not in node_map or resolve_type(node_map[eid]) not in TEXT_OUTPUT_NODE_TYPES:
            continue
        for src, _, _ in incoming.get(eid, []):
            if src in node_map and resolve_type(node_map[src]) == CanvasNodeType.LLM_CALL:
                feeders.add(src)
    return frozenset(feeders)
