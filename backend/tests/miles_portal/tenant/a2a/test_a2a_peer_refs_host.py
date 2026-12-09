"""A2A peer 引用 / 宿主绑定：入参归一、上限、租户隔离与全量替换。

这批回归对应四处线上可触达问题：

1. ``normalize_peer_refs`` 直接 ``UUID(str(pid))``：非法 ID 抛 ``ValueError`` 漏成 500，
   本应是 400；
2. ``normalize_host_peers`` 先前委托 ``normalize_peer_refs`` 的默认上限（4），
   让宿主「最多 8 个」永远触发不到，且第 5 个时报的是「引用最多 4 个」的误导文案；
3. 绑定的主键是 ``(parent_agent_id, peer_id)``，重复项会在 flush 时撞主键 → 500；
4. 历史实现先 ``delete`` 再逐条 ``db.get`` 校验：非法项留下中间态，且 N 个 peer 打 N 次查询。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.a2a.models import A2aPeerStatus
from miles_core.models.agent import AgentType
from miles_core.tenant import TenantContext
from miles_portal.tenant.a2a.services.host_bindings import (
    MAX_HOST_PEERS,
    MIN_HOST_PEERS,
    apply_host_config,
    list_host_peer_bindings,
    normalize_host_peers,
    validate_and_sync_host_peer_bindings,
)
from miles_portal.tenant.a2a.services.peer_refs import (
    MAX_A2A_PEER_REFS,
    apply_a2a_config,
    list_agent_a2a_peer_refs,
    list_all_agent_a2a_peer_refs,
    normalize_peer_refs,
    validate_and_sync_agent_a2a_peer_refs,
)

TENANT = uuid4()


def make_ctx(*, tenant_id=TENANT) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


class _FakeResult:
    """``db.execute(...)`` 的最小替身：只支持链式 ``scalars().all()``。"""

    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list:
        return self._rows


class _FakeDB:
    """按调用顺序吐结果；同时记录 ``add`` 的实体用于断言。"""

    def __init__(self, *results: list) -> None:
        self._results = list(results)
        self.executed: list = []
        self.added: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        if self._results:
            return _FakeResult(self._results.pop(0))
        return _FakeResult([])

    def add(self, entity) -> None:
        self.added.append(entity)


def make_peer(*, tenant_id=TENANT, status=A2aPeerStatus.ACTIVE, name="外部 Agent", deleted: bool = False):
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_id,
        name=name,
        status=status,
        deleted_at=object() if deleted else None,
    )


def ref(peer_id, *, enabled=True, role_hint=None, keywords=None, sort_order=0):
    return (peer_id, role_hint, keywords or [], sort_order, enabled)


# ── normalize_peer_refs ─────────────────────────────────────────


def test_normalize_skips_non_dict_and_missing_peer_id():
    out = normalize_peer_refs(
        [
            "oops",  # type: ignore[list-item]
            {"role_hint": "无 id"},
            {"peer_id": None},
            {"peer_id": str(uuid4()), "role_hint": "  检索专家  "},
        ]
    )
    assert len(out) == 1
    assert out[0][1] == "检索专家"


def test_normalize_rejects_malformed_uuid_as_bad_request():
    with pytest.raises(BadRequestError, match="格式非法"):
        normalize_peer_refs([{"peer_id": "not-a-uuid"}])


def test_normalize_accepts_uuid_instance_without_reparse():
    pid = uuid4()
    out = normalize_peer_refs([{"peer_id": pid}])
    assert out[0][0] is pid


def test_normalize_dedupes_by_peer_id():
    pid = uuid4()
    out = normalize_peer_refs([{"peer_id": str(pid)}, {"peer_id": str(pid)}])
    assert len(out) == 1


def test_normalize_parses_boolean_strings():
    a, b, c = uuid4(), uuid4(), uuid4()
    out = normalize_peer_refs(
        [
            {"peer_id": str(a), "enabled": "false"},
            {"peer_id": str(b), "enabled": "0"},
            {"peer_id": str(c)},  # 缺省视为开启
        ]
    )
    assert [row[4] for row in out] == [False, False, True]


def test_normalize_treats_explicit_null_enabled_as_default_on():
    out = normalize_peer_refs([{"peer_id": str(uuid4()), "enabled": None}])
    assert out[0][4] is True


def test_normalize_accepts_numeric_enabled_flag():
    a, b = uuid4(), uuid4()
    out = normalize_peer_refs([{"peer_id": str(a), "enabled": 0}, {"peer_id": str(b), "enabled": 1}])
    assert [row[4] for row in out] == [False, True]


def test_normalize_keywords_from_list_and_string():
    out = normalize_peer_refs(
        [
            {"peer_id": str(uuid4()), "trigger_keywords": [" 退款 ", "", "物流"]},
            {"peer_id": str(uuid4()), "trigger_keywords": "退款，物流, 发票"},
        ]
    )
    assert out[0][2] == ["退款", "物流"]
    assert out[1][2] == ["退款", "物流", "发票"]


def test_normalize_keywords_capped_at_20():
    out = normalize_peer_refs([{"peer_id": str(uuid4()), "trigger_keywords": [f"k{i}" for i in range(30)]}])
    assert len(out[0][2]) == 20


def test_normalize_role_hint_truncated_to_64():
    out = normalize_peer_refs([{"peer_id": str(uuid4()), "role_hint": "x" * 100}])
    assert len(out[0][1]) == 64


def test_normalize_default_limit_is_a2a_refs():
    raw = [{"peer_id": str(uuid4())} for _ in range(MAX_A2A_PEER_REFS + 1)]
    with pytest.raises(BadRequestError, match=f"最多 {MAX_A2A_PEER_REFS} 个"):
        normalize_peer_refs(raw)


def test_normalize_empty_returns_empty_list():
    assert normalize_peer_refs(None) == []
    assert normalize_peer_refs([]) == []


# ── normalize_host_peers（上限不得被引用侧提前截断） ─────────────


def test_host_peers_allow_more_than_custom_limit():
    raw = [{"peer_id": str(uuid4())} for _ in range(MAX_HOST_PEERS)]
    assert len(normalize_host_peers(raw)) == MAX_HOST_PEERS


def test_host_peers_reject_over_host_limit_with_host_message():
    raw = [{"peer_id": str(uuid4())} for _ in range(MAX_HOST_PEERS + 1)]
    with pytest.raises(BadRequestError, match=f"宿主最多绑定 {MAX_HOST_PEERS} 个"):
        normalize_host_peers(raw)


# ── validate_and_sync_host_peer_bindings ───────────────────────


@pytest.mark.asyncio
async def test_host_sync_rejects_non_a2a_agent():
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.CUSTOM, config={})
    with pytest.raises(BadRequestError, match="仅 A2A 互联宿主"):
        await validate_and_sync_host_peer_bindings(_FakeDB(), make_ctx(), host, [])


@pytest.mark.asyncio
async def test_host_sync_requires_at_least_one_peer():
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    with pytest.raises(BadRequestError, match=f"至少绑定 {MIN_HOST_PEERS} 个"):
        await validate_and_sync_host_peer_bindings(_FakeDB(), make_ctx(), host, [])


@pytest.mark.asyncio
async def test_host_sync_rejects_over_max_before_hitting_db():
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    db = _FakeDB()
    refs = [ref(uuid4()) for _ in range(MAX_HOST_PEERS + 1)]
    with pytest.raises(BadRequestError, match=f"最多绑定 {MAX_HOST_PEERS} 个"):
        await validate_and_sync_host_peer_bindings(db, make_ctx(), host, refs)
    assert db.executed == []


@pytest.mark.asyncio
async def test_host_sync_rejects_duplicate_peer_ids():
    """绑定表主键 (parent_agent_id, peer_id)：重复项必须在写库前拦下。"""
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    pid = uuid4()
    db = _FakeDB()
    with pytest.raises(BadRequestError, match="不能重复绑定"):
        await validate_and_sync_host_peer_bindings(db, make_ctx(), host, [ref(pid), ref(pid)])
    assert db.executed == []


@pytest.mark.asyncio
async def test_host_sync_rejects_cross_tenant_peer():
    peer = make_peer(tenant_id=uuid4())
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    db = _FakeDB([peer])
    with pytest.raises(NotFoundError, match="外部 A2A Agent 不存在"):
        await validate_and_sync_host_peer_bindings(db, make_ctx(), host, [ref(peer.id)])
    # 校验先于 delete：失败时不应有任何写入
    assert db.added == []
    assert len(db.executed) == 1


@pytest.mark.asyncio
async def test_host_sync_rejects_soft_deleted_peer():
    peer = make_peer(deleted=True)
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    with pytest.raises(NotFoundError):
        await validate_and_sync_host_peer_bindings(_FakeDB([peer]), make_ctx(), host, [ref(peer.id)])


@pytest.mark.asyncio
async def test_host_sync_rejects_peer_not_active():
    peer = make_peer(status=A2aPeerStatus.PENDING)
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    with pytest.raises(BadRequestError, match="须先同步 Agent Card"):
        await validate_and_sync_host_peer_bindings(_FakeDB([peer]), make_ctx(), host, [ref(peer.id)])


@pytest.mark.asyncio
async def test_host_sync_loads_all_peers_in_one_query():
    peers = [make_peer() for _ in range(3)]
    host = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={"keep": 1})
    db = _FakeDB(peers)  # 1 次 select + 1 次 delete
    await validate_and_sync_host_peer_bindings(db, make_ctx(), host, [ref(p.id) for p in peers])

    assert len(db.executed) == 2
    assert len(db.added) == 3
    assert host.config["a2a_host_peer_count"] == 3
    assert host.config["runtime_mode"] == "autonomous"
    assert host.config["planner"] == "a2a_orchestrator"
    assert host.config["keep"] == 1


# ── validate_and_sync_agent_a2a_peer_refs ─────────────────────


@pytest.mark.asyncio
async def test_agent_refs_reject_non_custom_agent():
    agent = SimpleNamespace(id=uuid4(), agent_type=AgentType.A2A, config={})
    with pytest.raises(BadRequestError, match="仅自定义智能体"):
        await validate_and_sync_agent_a2a_peer_refs(_FakeDB(), make_ctx(), agent, [])


@pytest.mark.asyncio
async def test_agent_refs_reject_over_custom_limit():
    agent = SimpleNamespace(id=uuid4(), agent_type=AgentType.CUSTOM, config={})
    refs = [ref(uuid4()) for _ in range(MAX_A2A_PEER_REFS + 1)]
    with pytest.raises(BadRequestError, match=f"最多 {MAX_A2A_PEER_REFS} 个"):
        await validate_and_sync_agent_a2a_peer_refs(_FakeDB(), make_ctx(), agent, refs)


@pytest.mark.asyncio
async def test_agent_refs_cleared_resets_config():
    agent = SimpleNamespace(
        id=uuid4(),
        agent_type=AgentType.CUSTOM,
        config={"a2a_invoke_policy": "rules_only", "max_a2a_calls_per_turn": 2, "a2a_peer_count": 1, "x": 1},
    )
    db = _FakeDB()
    await validate_and_sync_agent_a2a_peer_refs(db, make_ctx(), agent, [])

    assert len(db.executed) == 1  # 只有 delete
    assert agent.config == {"x": 1}


@pytest.mark.asyncio
async def test_agent_refs_success_sets_count_and_defaults():
    peer = make_peer()
    agent = SimpleNamespace(id=uuid4(), agent_type=AgentType.CUSTOM, config={})
    db = _FakeDB([peer])
    await validate_and_sync_agent_a2a_peer_refs(db, make_ctx(), agent, [ref(peer.id, keywords=["退款"])])

    assert len(db.added) == 1
    assert db.added[0].trigger_keywords == ["退款"]
    assert agent.config["a2a_peer_count"] == 1
    assert agent.config["a2a_invoke_policy"] == "rules_then_plan"
    assert agent.config["max_a2a_calls_per_turn"] == 2


@pytest.mark.asyncio
async def test_agent_refs_missing_peer_raises_before_delete():
    agent = SimpleNamespace(id=uuid4(), agent_type=AgentType.CUSTOM, config={})
    db = _FakeDB([])
    with pytest.raises(NotFoundError):
        await validate_and_sync_agent_a2a_peer_refs(db, make_ctx(), agent, [ref(uuid4())])
    assert len(db.executed) == 1
    assert db.added == []


@pytest.mark.asyncio
async def test_agent_refs_rejects_peer_not_active():
    peer = make_peer(status=A2aPeerStatus.ERROR)
    agent = SimpleNamespace(id=uuid4(), agent_type=AgentType.CUSTOM, config={})
    db = _FakeDB([peer])
    with pytest.raises(BadRequestError, match="未同步 Card"):
        await validate_and_sync_agent_a2a_peer_refs(db, make_ctx(), agent, [ref(peer.id)])
    assert db.added == []


# ── config 合并 & 列表查询 ─────────────────────────────────────


def test_apply_host_config_without_peers_strips_keys():
    cfg = apply_host_config(
        {
            "runtime_mode": "autonomous",
            "planner": "a2a_orchestrator",
            "a2a_invoke_policy": "rules_only",
            "max_a2a_calls_per_turn": 3,
            "a2a_host_peer_count": 2,
            "keep": True,
        },
        has_peers=False,
    )
    assert cfg == {"keep": True}


def test_apply_host_config_preserves_user_overrides():
    cfg = apply_host_config({"max_a2a_calls_per_turn": 9}, has_peers=True)
    assert cfg["max_a2a_calls_per_turn"] == 9
    assert cfg["runtime_mode"] == "autonomous"


def test_apply_host_config_handles_none():
    assert apply_host_config(None, has_peers=False) == {}


def test_apply_a2a_config_without_refs_strips_keys():
    cfg = apply_a2a_config({"a2a_invoke_policy": "plan_only", "a2a_peer_count": 2, "keep": 1}, has_a2a_refs=False)
    assert cfg == {"keep": 1}


@pytest.mark.asyncio
async def test_list_host_bindings_enabled_only():
    from miles_portal.tenant.a2a.services import host_bindings as mod

    captured: list = []

    class _DB:
        async def execute(self, stmt):
            captured.append(stmt)
            return _FakeResult([])

    assert await list_host_peer_bindings(_DB(), uuid4(), enabled_only=True) == []
    assert "enabled" in str(captured[0])
    assert mod is not None


@pytest.mark.asyncio
async def test_list_agent_a2a_peer_refs_filters_enabled():
    captured: list = []

    class _DB:
        async def execute(self, stmt):
            captured.append(stmt)
            return _FakeResult([])

    assert await list_agent_a2a_peer_refs(_DB(), uuid4()) == []
    assert await list_all_agent_a2a_peer_refs(_DB(), uuid4()) == []
    enabled_only_where = str(captured[0].whereclause)
    all_refs_where = str(captured[1].whereclause)
    assert "enabled IS true" in enabled_only_where
    assert "enabled" not in all_refs_where
