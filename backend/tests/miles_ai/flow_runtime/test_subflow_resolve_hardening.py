"""``subflow.resolve``：脏画布节点、版本策略与子上下文构造。

SubFlow/LoopNode 的 ``node_data`` 与 ``graph_json`` 都是画布上用户可编辑的 JSON：
``sub_flow_id`` 可能写成数组、``pinned_version`` 可能是 ``"v3"``、``nodes`` 可能
不是数组。这些输入此前会分别抛 AttributeError / ValueError（保存或运行即 500），
或让子流程带着错误的 inputs/kb_ids 静默执行。
"""

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from miles_ai.flow_runtime.subflow.resolve import (
    VERSION_POLICY_PINNED,
    build_child_context,
    iter_subflow_nodes,
    parse_pinned_version,
    pick_subflow_output,
    resolve_subflow_graph,
    summarize_child_steps,
)
from miles_ai.flow_runtime.types import RunContext
from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.flow import FlowStatus


class FakeRepo:
    def __init__(self, *, flow: Any = None, version: Any = None) -> None:
        self._flow = flow
        self._version = version
        self.version_calls: list[tuple[Any, int]] = []

    async def get_by_id(self, entity_id: Any, *, include_deleted: bool = False) -> Any:
        return self._flow

    async def get_version(self, flow_id: Any, version: int) -> Any:
        self.version_calls.append((flow_id, version))
        return self._version


def _flow(tenant_id: Any, **overrides: Any) -> SimpleNamespace:
    payload = {
        "id": overrides.pop("id", uuid4()),
        "tenant_id": tenant_id,
        "status": FlowStatus.PUBLISHED,
        "current_version": 1,
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


# ---------------------------------------------------------------- 节点遍历


@pytest.mark.parametrize(
    "graph",
    [
        None,
        "abc",
        {"nodes": "abc"},
        {"nodes": {"a": 1}},
        {"nodes": None},
        {"nodes": [None, "node", {"id": "x", "type": "TextInput"}]},
    ],
)
def test_iter_subflow_nodes_tolerates_dirty_graph(graph: Any):
    assert iter_subflow_nodes(graph) == []


def test_iter_subflow_nodes_normalizes_ids_and_data():
    graph = {
        "nodes": [
            {"id": 7, "type": "SubFlow", "data": {"sub_flow_id": "a"}},
            {"id": "b", "type": "SubFlow", "data": ["x"]},
            {"id": "c", "type": "SubFlow"},
            {"id": "d", "data": {"type": "SubFlow"}},
            {"id": "e", "type": "LoopNode"},
        ]
    }

    items = iter_subflow_nodes(graph)

    assert items == [("7", {"sub_flow_id": "a"}), ("b", {}), ("c", {}), ("d", {"type": "SubFlow"})]


# ---------------------------------------------------------------- pinned 版本


@pytest.mark.parametrize("raw", ["v3", [2], {"a": 1}, "latest", 0, -1, True, ""])
def test_parse_pinned_version_rejects_non_positive_int(raw: Any):
    with pytest.raises(BadRequestError, match="pinned_version 须为正整数"):
        parse_pinned_version(raw)


@pytest.mark.parametrize(("raw", "expected"), [(3, 3), ("4", 4), (5.0, 5), ("6.0", 6)])
def test_parse_pinned_version_accepts_scalars(raw: Any, expected: int):
    assert parse_pinned_version(raw) == expected


@pytest.mark.asyncio
async def test_resolve_pinned_dirty_version_is_readable_400():
    """回归：``pinned_version: "v3"`` 此前 ``int()`` 抛 ValueError → HTTP 500。"""
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(tenant), version=SimpleNamespace(graph_json=None))

    with pytest.raises(BadRequestError, match="pinned_version 须为正整数"):
        await resolve_subflow_graph(
            repo,
            {"sub_flow_id": str(uuid4()), "version_policy": "pinned", "pinned_version": "v3"},
            tenant,
        )


@pytest.mark.asyncio
async def test_resolve_pinned_numeric_string_is_coerced():
    tenant = uuid4()
    sub_id = uuid4()
    repo = FakeRepo(flow=_flow(tenant, id=sub_id), version=SimpleNamespace(graph_json={"nodes": [], "edges": []}))

    graph = await resolve_subflow_graph(
        repo,
        {"sub_flow_id": str(sub_id), "version_policy": " PINNED ", "pinned_version": "2"},
        tenant,
    )

    assert graph == {"nodes": [], "edges": []}
    assert repo.version_calls == [(sub_id, 2)]


@pytest.mark.asyncio
async def test_resolve_pinned_missing_version_reports_version_number():
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(tenant), version=None)

    with pytest.raises(BadRequestError, match="v7 不存在"):
        await resolve_subflow_graph(
            repo,
            {"sub_flow_id": str(uuid4()), "version_policy": "pinned", "pinned_version": 7},
            tenant,
        )


@pytest.mark.asyncio
async def test_resolve_pinned_without_version_field_raises():
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(tenant), version=None)

    with pytest.raises(BadRequestError, match="须配置 pinned_version"):
        await resolve_subflow_graph(repo, {"sub_flow_id": str(uuid4()), "version_policy": "pinned"}, tenant)


# ---------------------------------------------------------------- published 路径


@pytest.mark.asyncio
async def test_resolve_published_without_version_raises():
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(tenant, current_version=0), version=None)

    with pytest.raises(BadRequestError, match="无可用版本"):
        await resolve_subflow_graph(repo, {"sub_flow_id": str(uuid4())}, tenant)


@pytest.mark.asyncio
async def test_resolve_published_version_row_missing_raises():
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(tenant, current_version=3), version=None)

    with pytest.raises(BadRequestError, match="无可用版本"):
        await resolve_subflow_graph(repo, {"sub_flow_id": str(uuid4())}, tenant)


@pytest.mark.asyncio
async def test_resolve_draft_flow_is_rejected():
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(tenant, status=FlowStatus.DRAFT), version=SimpleNamespace(graph_json=None))

    with pytest.raises(BadRequestError, match="未发布"):
        await resolve_subflow_graph(repo, {"sub_flow_id": str(uuid4())}, tenant)


@pytest.mark.asyncio
async def test_resolve_published_returns_current_version_graph():
    tenant = uuid4()
    sub_id = uuid4()
    graph = {"nodes": [{"id": "n1"}], "edges": []}
    repo = FakeRepo(flow=_flow(tenant, id=sub_id, current_version=4), version=SimpleNamespace(graph_json=graph))

    assert await resolve_subflow_graph(repo, {"sub_flow_id": str(sub_id)}, tenant) == graph
    assert repo.version_calls == [(sub_id, 4)]


@pytest.mark.asyncio
async def test_resolve_rejects_missing_and_dirty_sub_flow_id():
    repo = FakeRepo()

    with pytest.raises(BadRequestError, match="须配置 sub_flow_id"):
        await resolve_subflow_graph(repo, {}, uuid4())
    with pytest.raises(BadRequestError, match="格式无效"):
        await resolve_subflow_graph(repo, {"sub_flow_id": ["x"]}, uuid4())


@pytest.mark.asyncio
async def test_resolve_rejects_cross_tenant_and_deleted_flow():
    tenant = uuid4()
    repo = FakeRepo(flow=_flow(uuid4()))

    with pytest.raises(NotFoundError):
        await resolve_subflow_graph(repo, {"sub_flow_id": str(uuid4())}, tenant)

    repo._flow = _flow(tenant, deleted_at=object())
    with pytest.raises(NotFoundError):
        await resolve_subflow_graph(repo, {"sub_flow_id": str(uuid4())}, tenant)


@pytest.mark.asyncio
async def test_resolve_rejects_missing_flow():
    with pytest.raises(NotFoundError):
        await resolve_subflow_graph(FakeRepo(flow=None), {"sub_flow_id": str(uuid4())}, uuid4())


# ---------------------------------------------------------------- 子上下文


def _parent(**overrides: Any) -> RunContext:
    payload: dict[str, Any] = {"tenant_id": str(uuid4())}
    payload.update(overrides)
    return RunContext(**payload)


def test_build_child_context_maps_inputs_with_const_and_skips_non_str():
    parent = _parent(inputs={"q": "父问题", "missing": None})
    child = build_child_context(
        parent,
        {"q": "边上的问题"},
        {
            "input_mapping": {
                "query": "q",
                "fixed": "const:写死",
                "bad_key": 1,
                "bad_value": ["x"],
                "absent": "nope",
            }
        },
        parent_flow_id="p1",
        parent_node_id="n1",
        child_flow_id="c1",
    )

    # 边上的 inputs 优先于父 ctx.inputs；const: 直接取字面量；缺失/非法项跳过
    assert child.inputs == {"query": "边上的问题", "fixed": "写死"}


def test_build_child_context_falls_back_to_parent_inputs():
    parent = _parent(inputs={"deep": 1})

    child = build_child_context(
        parent,
        {},
        {},
        parent_flow_id=None,
        parent_node_id="n1",
        child_flow_id="c1",
    )

    assert child.inputs == {"deep": 1}


def test_build_child_context_mapping_reads_parent_inputs_when_edge_inputs_lack_key():
    """input_mapping 的源 key 只在父 ctx.inputs 里时也要取到（否则该入参静默为空）。"""
    parent = _parent(inputs={"inherited": "父值"})

    child = build_child_context(
        parent,
        {"query": "边上的问题"},
        {"input_mapping": {"query": "query", "extra": "inherited"}},
        parent_flow_id=None,
        parent_node_id="n",
        child_flow_id="c",
    )

    assert child.inputs == {"query": "边上的问题", "extra": "父值"}


def test_build_child_context_picks_first_of_query_or_input():
    parent = _parent(inputs={"query": "父", "input": "父2"})

    child = build_child_context(
        parent,
        {"input": "只给了 input"},
        {},
        parent_flow_id=None,
        parent_node_id="n1",
        child_flow_id="c1",
    )

    # 子流程统一读 query：无论上游连 query 还是 input，都落在 query 上
    assert child.inputs == {"query": "只给了 input"}


def test_build_child_context_kb_override_and_depth():
    parent = _parent(kb_ids=["kb-parent"], subflow_depth=1, variables={"v": 1})

    child = build_child_context(
        parent,
        {"query": "q"},
        {"kb_ids": [uuid4(), "kb-b"]},
        parent_flow_id="p1",
        parent_node_id="n1",
        child_flow_id="c1",
    )

    assert child.kb_ids == [str(x) for x in child.kb_ids]  # 均已字符串化
    assert len(child.kb_ids) == 2
    assert child.kb_ids[1] == "kb-b"
    assert child.subflow_depth == 2
    assert child.parent_flow_id == "p1"
    assert child.parent_node_id == "n1"
    assert child.current_flow_id == "c1"
    assert child.variables == {"v": 1}


def test_build_child_context_empty_kb_override_inherits_parent():
    parent = _parent(kb_ids=["kb-parent"])

    child = build_child_context(parent, {"query": "q"}, {"kb_ids": []}, parent_flow_id=None, parent_node_id="n", child_flow_id="c")

    assert child.kb_ids == ["kb-parent"]


def test_build_child_context_propagates_callbacks():
    """L1 回调漏传一个，子流程里对应能力就静默失效 —— 逐个钉住。"""
    markers = {
        name: object()
        for name in (
            "run_subflow",
            "resolve_model",
            "usage_sink_factory",
            "kb_retrieval",
            "resolve_generative_image",
            "resolve_generative_video",
            "submit_generative_image",
            "submit_generative_video",
            "invoke_platform_tool",
            "resolve_prompt_template",
            "load_scan_words",
            "load_subflow_graph",
            "media_reader",
            "generate_image_sync",
            "generate_video_sync",
        )
    }
    parent = _parent(**markers)

    child = build_child_context(parent, {"query": "q"}, {}, parent_flow_id=None, parent_node_id="n", child_flow_id="c")

    for name, marker in markers.items():
        assert getattr(child, name) is marker, name


def test_build_child_context_copies_mutable_fields():
    """子流程改输入/媒体不得回写父运行（要的是副本）。"""
    parent = _parent(agent_config={"k": 1}, media=[{"attachment_id": "a"}])

    child = build_child_context(parent, {"query": "q"}, {}, parent_flow_id=None, parent_node_id="n", child_flow_id="c")
    child.agent_config["k"] = 2
    child.media.append({"attachment_id": "b"})

    assert parent.agent_config == {"k": 1}
    assert len(parent.media) == 1


# ---------------------------------------------------------------- 结果抽取


def test_pick_subflow_output():
    assert pick_subflow_output({"output": "a", "x": "b"}, None) == "a"
    assert pick_subflow_output({"output": "a", "x": "b"}, "x") == "b"
    # 指定 output_key 但结果里没有：返回 None 而不是退回 output（调用方显式要该字段）
    assert pick_subflow_output({"output": "a"}, "x") is None
    assert pick_subflow_output({"output": "a"}, "x") is None
    assert pick_subflow_output("裸值", None) == "裸值"
    assert pick_subflow_output("裸值", "x") is None


def test_summarize_child_steps_truncates():
    steps = [{"node_id": f"n{i}", "node_type": "LLMCall", "output_preview": "p", "steps": [1]} for i in range(10)]

    summary = summarize_child_steps(steps, limit=3)

    assert [s["node_id"] for s in summary[:3]] == ["n0", "n1", "n2"]
    assert summary[-1] == {"truncated": True, "total": 10}


@pytest.mark.parametrize("steps", [None, "abc", {"a": 1}, 0])
def test_summarize_child_steps_tolerates_non_list(steps: Any):
    assert summarize_child_steps(steps) == []


def test_summarize_child_steps_skips_non_dict_items_without_lying():
    summary = summarize_child_steps([{"node_id": "n1"}, "junk", None])

    assert summary == [
        {"node_id": "n1", "node_type": None, "output_preview": None},
    ]


def test_version_policy_constants():
    assert VERSION_POLICY_PINNED == "pinned"
