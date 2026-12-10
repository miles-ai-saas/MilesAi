"""A2A 引用/绑定的级联清理（``agt_agent_a2a_peer_refs`` / ``agt_a2a_peer_bindings``）。

这两张表**没有 tenant_id 列**，因此：

1. 进不了 ``purge_tenant_data`` 的按租户清理；
2. 躲过了 ``test_tenant_purge_coverage`` 的静态守卫（该守卫只比对带 tenant_id 的表）。

删 Agent 或软删 Peer 都不触发 FK 级联（项目按无物理外键部署，且软删不级联），
所以只剩业务层这一条清理路径。历史实现完全没清，留下两类悬空行：

- 指向已删智能体的宿主绑定 / 引用：管理页与调试接口之外无人回收；
- 指向已软删 Peer 的引用：对话编排仍按 ``enabled`` 取到它并逐轮尝试调用。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_portal.deletion.cascade import (
    before_delete_agent,
    clear_agents_published_flow_ref,
    delete_flow_versions,
    delete_hook_bindings_for_target,
    nullify_app_install_refs,
    unlink_agent_a2a_refs,
    unlink_agent_kb_bindings,
    unlink_sub_agent_bindings,
)


class _RecordingDB:
    """只记录执行的 SQL 文本，用来确认「删了哪张表、按哪列过滤」。"""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, stmt):
        self.statements.append(str(stmt))
        return None


def _sql(db: _RecordingDB) -> str:
    return " | ".join(db.statements)


@pytest.mark.asyncio
async def test_unlink_is_noop_without_ids():
    db = _RecordingDB()
    await unlink_agent_a2a_refs(db)
    assert db.statements == []


@pytest.mark.asyncio
async def test_unlink_by_agent_clears_both_tables():
    agent_id = uuid4()
    db = _RecordingDB()
    await unlink_agent_a2a_refs(db, agent_id=agent_id)

    assert len(db.statements) == 2
    sql = _sql(db)
    assert "agt_agent_a2a_peer_refs" in sql
    assert "agt_a2a_peer_bindings" in sql
    # 引用表按 agent_id 过滤，绑定表按 parent_agent_id 过滤
    assert "agent_id" in db.statements[0]
    assert "parent_agent_id" in db.statements[1]


@pytest.mark.asyncio
async def test_unlink_by_peer_filters_both_tables_on_peer_id():
    db = _RecordingDB()
    await unlink_agent_a2a_refs(db, peer_id=uuid4())

    assert len(db.statements) == 2
    for stmt in db.statements:
        assert "peer_id" in stmt


@pytest.mark.asyncio
async def test_unlink_with_both_ids_builds_compound_conditions():
    db = _RecordingDB()
    await unlink_agent_a2a_refs(db, agent_id=uuid4(), peer_id=uuid4())

    assert len(db.statements) == 2
    assert all("peer_id" in stmt for stmt in db.statements)


@pytest.mark.asyncio
async def test_before_delete_agent_also_unlinks_a2a(monkeypatch):
    """删智能体必须清 A2A 引用，否则宿主绑定行永久悬空。"""
    from unittest.mock import AsyncMock as _AsyncMock

    from miles_portal.deletion import cascade

    agent_id = uuid4()
    db = AsyncMock()
    calls: list = []

    async def _fake_unlink(_db, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(cascade, "unlink_agent_a2a_refs", _fake_unlink)
    monkeypatch.setattr(cascade, "unlink_sub_agent_bindings", _AsyncMock())
    monkeypatch.setattr(cascade, "unlink_agent_kb_bindings", _AsyncMock())
    monkeypatch.setattr(cascade, "nullify_app_install_refs", _AsyncMock())
    monkeypatch.setattr(cascade, "delete_hook_bindings_for_target", _AsyncMock())
    monkeypatch.setattr(cascade, "mark_deleted_where", _AsyncMock())

    await before_delete_agent(db, agent_id)

    assert calls == [{"agent_id": agent_id}]


# ── 其它级联助手：入参缺省时不发 SQL ─────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda db: unlink_sub_agent_bindings(db),
        lambda db: unlink_agent_kb_bindings(db),
        lambda db: nullify_app_install_refs(db),
    ],
)
async def test_helpers_noop_without_ids(call):
    db = _RecordingDB()
    await call(db)
    assert db.statements == []


@pytest.mark.asyncio
async def test_unlink_sub_agent_bindings_filters_either_side():
    db = _RecordingDB()
    await unlink_sub_agent_bindings(db, parent_agent_id=uuid4())
    await unlink_sub_agent_bindings(db, child_agent_id=uuid4())
    await unlink_sub_agent_bindings(db, parent_agent_id=uuid4(), child_agent_id=uuid4())

    assert len(db.statements) == 3
    assert "parent_agent_id" in db.statements[0]
    assert "parent_agent_id" not in db.statements[1]
    assert "child_agent_id" in db.statements[2]


@pytest.mark.asyncio
async def test_unlink_agent_kb_bindings_filters_either_column():
    db = _RecordingDB()
    await unlink_agent_kb_bindings(db, agent_id=uuid4())
    await unlink_agent_kb_bindings(db, kb_id=uuid4())

    assert len(db.statements) == 2
    assert "agt_kb_bindings.agent_id" in db.statements[0]
    assert "agt_kb_bindings.kb_id" in db.statements[1]


@pytest.mark.asyncio
async def test_nullify_app_install_refs_sets_only_given_columns():
    db = _RecordingDB()
    await nullify_app_install_refs(db, flow_id=uuid4())

    assert len(db.statements) == 1
    stmt = db.statements[0]
    assert "flow_id" in stmt
    assert "agent_id" not in stmt.split("WHERE")[1]


@pytest.mark.asyncio
async def test_clear_agents_published_flow_ref_clears_pointer():
    db = _RecordingDB()
    await clear_agents_published_flow_ref(db, uuid4())
    assert "published_flow_id" in db.statements[0]


@pytest.mark.asyncio
async def test_delete_hook_bindings_for_target_passes_scope_and_target():
    from miles_core.models.hook.models import HookScope

    target = uuid4()
    with patch("miles_portal.deletion.cascade.mark_deleted_where", new_callable=AsyncMock) as md:
        await delete_hook_bindings_for_target(AsyncMock(), HookScope.AGENT, target)

    args = md.await_args.args
    from miles_core.models.hook.models import HookBinding

    assert args[1] is HookBinding
    assert "target_id" in str(args[3])
    # 软删只命中未删行（重复调用不重复写 deleted_at）
    assert "deleted_at IS NULL" in str(args[4])


@pytest.mark.asyncio
async def test_delete_flow_versions_targets_version_table():
    flow_id = uuid4()
    with patch("miles_portal.deletion.cascade.mark_deleted_where", new_callable=AsyncMock) as md:
        await delete_flow_versions(AsyncMock(), flow_id)

    from miles_core.models.flow import FlowVersion

    assert md.await_args.args[1] is FlowVersion


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent_id", "flow_id", "kb_id"])
async def test_nullify_app_install_refs_handles_each_resource(kind):
    db = _RecordingDB()
    await nullify_app_install_refs(db, **{kind: uuid4()})

    stmt = db.statements[0]
    set_part, where_part = stmt.split("WHERE")
    # 只置空被删资源那一列，另外两列保持原样（否则会误清无关安装记录）
    assert f"{kind}=" in set_part
    assert sum(f"{other}=" in set_part for other in {"agent_id", "flow_id", "kb_id"} - {kind}) == 0
    assert where_part.count("=") == 1
