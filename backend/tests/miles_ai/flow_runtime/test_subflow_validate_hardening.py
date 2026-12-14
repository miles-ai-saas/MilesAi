"""``subflow.validate``：脏 pinned_version、脏画布与链分析的边界。

保存/发布流程时这组校验跑在用户可编辑的 ``graph_json`` 上。此前 ``pinned_version``
写坏（``"v3"`` / ``[2]``）会让 ``int()`` 抛 ValueError → 保存即 500；``nodes`` 写成
字符串会让 ``iter_subflow_nodes`` 逐字符迭代并 AttributeError。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from miles_ai.flow_runtime.constants import MAX_SUBFLOW_DEPTH
from miles_ai.flow_runtime.subflow.validate import validate_subflow_references
from miles_core.models.flow import FlowStatus


class GraphRepo:
    """按 flow_id 索引流程与当前版本图，记录调用轨迹。"""

    def __init__(self) -> None:
        self.flows: dict[Any, Any] = {}
        self.graphs: dict[Any, Any] = {}
        self.version_calls: list[tuple[Any, int]] = []

    def add(
        self,
        tenant_id: Any,
        graph: Any,
        *,
        status: FlowStatus = FlowStatus.PUBLISHED,
        current_version: int = 1,
        deleted_at: Any = None,
    ) -> Any:
        flow = SimpleNamespace(
            id=uuid4(),
            tenant_id=tenant_id,
            status=status,
            current_version=current_version,
            deleted_at=deleted_at,
        )
        self.flows[flow.id] = flow
        self.graphs[flow.id] = graph
        return flow

    async def get_by_id(self, entity_id: Any, *, include_deleted: bool = False) -> Any:
        return self.flows.get(entity_id)

    async def get_version(self, flow_id: Any, version: int) -> Any:
        self.version_calls.append((flow_id, version))
        graph = self.graphs.get(flow_id)
        return SimpleNamespace(graph_json=graph) if graph is not None else None


def _node(node_id: str, sub_flow_id: Any, **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"type": "SubFlow", "sub_flow_id": sub_flow_id}
    data.update(extra)
    return {"id": node_id, "type": "SubFlow", "data": data}


def _graph_of(*nodes: Any) -> dict[str, Any]:
    return {"nodes": list(nodes), "edges": []}


# ---------------------------------------------------------------- 脏画布


@pytest.mark.parametrize("graph", [None, "abc", {"nodes": "abc"}, {"nodes": [None, "x", {"no_id": 1}]}])
@pytest.mark.asyncio
async def test_dirty_graph_yields_no_errors_instead_of_crashing(graph: Any):
    """无法识别的节点不是本函数的职责（编译校验会报），这里只需不崩。"""
    errors = await validate_subflow_references(GraphRepo(), graph, tenant_id=uuid4(), current_flow_id=None)

    assert errors == []


# ---------------------------------------------------------------- pinned 版本


@pytest.mark.parametrize("pinned", ["v3", [2], {"v": 1}, "latest", 0, -1, True])
@pytest.mark.asyncio
async def test_dirty_pinned_version_is_structured_error(pinned: Any):
    """回归：``int("v3")`` 此前让保存流程抛 500。"""
    tenant = uuid4()
    repo = GraphRepo()
    child = repo.add(tenant, _graph_of())

    errors = await validate_subflow_references(
        repo,
        _graph_of(_node("sf1", str(child.id), version_policy="pinned", pinned_version=pinned)),
        tenant_id=tenant,
        current_flow_id=None,
    )

    assert [e["code"] for e in errors] == ["subflow_pinned_missing"]
    assert "pinned_version 须为正整数" in errors[0]["message"]
    assert repo.version_calls == []


@pytest.mark.asyncio
async def test_pinned_numeric_string_looks_up_coerced_version():
    tenant = uuid4()
    repo = GraphRepo()
    child = repo.add(tenant, _graph_of())

    errors = await validate_subflow_references(
        repo,
        _graph_of(_node("sf1", str(child.id), version_policy="pinned", pinned_version="2")),
        tenant_id=tenant,
        current_flow_id=None,
    )

    assert errors == []
    assert repo.version_calls == [(child.id, 2)]


# ---------------------------------------------------------------- 链分析边界


@pytest.mark.asyncio
async def test_chain_skips_invalid_child_ids():
    """子图里的 ``sub_flow_id`` 写坏时跳过该分支（节点级已报错），不得让深度分析崩。"""
    tenant = uuid4()
    repo = GraphRepo()
    mid = repo.add(tenant, _graph_of(_node("bad", "not-a-uuid"), _node("ok", None)))
    root = repo.add(tenant, _graph_of(_node("sf1", str(mid.id))))

    errors = await validate_subflow_references(
        repo,
        repo.graphs[root.id],
        tenant_id=tenant,
        current_flow_id=root.id,
    )

    assert errors == []


@pytest.mark.asyncio
async def test_cycle_scan_skips_missing_and_deleted_children():
    tenant = uuid4()
    repo = GraphRepo()
    gone = repo.add(tenant, _graph_of(), deleted_at=datetime.now(UTC))
    root = repo.add(tenant, _graph_of())

    errors = await validate_subflow_references(
        repo,
        _graph_of(_node("to_deleted", str(gone.id)), _node("to_nowhere", str(uuid4()))),
        tenant_id=tenant,
        current_flow_id=root.id,
    )

    # 节点级各自报 not_found；环扫描遇到删除/不存在的子流程直接跳过
    assert [e["code"] for e in errors] == ["subflow_not_found", "subflow_not_found"]


@pytest.mark.asyncio
async def test_chain_analysis_handles_child_without_current_version():
    """链上某个已发布流程 ``current_version == 0``：按「无子流程引用」处理。"""
    tenant = uuid4()
    repo = GraphRepo()
    broken = repo.add(tenant, _graph_of(), current_version=0)
    root = repo.add(tenant, _graph_of(_node("sf1", str(broken.id))))

    errors = await validate_subflow_references(
        repo,
        repo.graphs[root.id],
        tenant_id=tenant,
        current_flow_id=root.id,
    )

    # 节点级仍报「无可用版本」（引用方必须显式修掉），深度分析不因此崩溃
    assert [e["code"] for e in errors] == ["subflow_not_published"]
    assert "无可用版本" in errors[0]["message"]


@pytest.mark.asyncio
async def test_indirect_cycle_is_stopped_by_visiting_guard():
    """a → b → a 的间接环：``visiting`` 命中后立即回退，不递归到爆栈。"""
    tenant = uuid4()
    repo = GraphRepo()
    a = repo.add(tenant, _graph_of())
    b = repo.add(tenant, _graph_of(_node("n", str(a.id))))
    repo.graphs[a.id] = _graph_of(_node("n", str(b.id)))

    errors = await validate_subflow_references(
        repo,
        repo.graphs[a.id],
        tenant_id=tenant,
        current_flow_id=a.id,
    )

    # 直接子流程 b 回指 a → subflow_cycle；深度分析在环上收敛（≤ MAX_SUBFLOW_DEPTH）
    assert [e["code"] for e in errors] == ["subflow_cycle"]


@pytest.mark.asyncio
async def test_depth_analysis_shares_cache_across_branches():
    """两个节点引用同一子树时只加载一次（cache 复用，避免链式 N+1 查询）。"""
    tenant = uuid4()
    repo = GraphRepo()
    leaf = repo.add(tenant, _graph_of())
    shared = repo.add(tenant, _graph_of(_node("n", str(leaf.id))))
    root = repo.add(tenant, _graph_of(_node("sf1", str(shared.id)), _node("sf2", str(shared.id))))

    await validate_subflow_references(
        repo,
        repo.graphs[root.id],
        tenant_id=tenant,
        current_flow_id=root.id,
    )

    shared_loads = [flow_id for flow_id, _ in repo.version_calls if flow_id == shared.id]
    assert len(shared_loads) == 1


@pytest.mark.asyncio
async def test_depth_exactly_at_limit_passes():
    tenant = uuid4()
    repo = GraphRepo()
    # root → a → b → c：深度 3 == MAX_SUBFLOW_DEPTH，不应报错
    c = repo.add(tenant, _graph_of())
    b = repo.add(tenant, _graph_of(_node("n", str(c.id))))
    a = repo.add(tenant, _graph_of(_node("n", str(b.id))))
    root = repo.add(tenant, _graph_of(_node("sf1", str(a.id))))

    errors = await validate_subflow_references(
        repo,
        repo.graphs[root.id],
        tenant_id=tenant,
        current_flow_id=root.id,
    )

    assert MAX_SUBFLOW_DEPTH == 3
    assert errors == []
