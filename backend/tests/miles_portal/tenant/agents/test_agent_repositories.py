"""智能体仓储层（``agents/repositories/agent.py`` + ``api_key.py``）。

``replace_kb_bindings`` 两处真实缺陷的回归：
1. 先 ``unlink`` 再校验 KB 归属：校验失败（跨租户 / 已删 KB）时原有绑定已经被删掉，
   异常一旦被上层处理后，agent 会「静默丢光知识库」。
2. ``kb_ids`` 未去重：关联表主键是 ``(agent_id, kb_id)``，重复 id 通过集合校验后仍会
   生成重复 INSERT，撞主键 → 500。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import NotFoundError
from miles_core.models.agent.api_key import AgentApiKey
from miles_portal.tenant.agents.repositories.agent import AgentRepository
from miles_portal.tenant.agents.repositories.api_key import AgentApiKeyRepository

TENANT = uuid4()
AGENT = uuid4()


def _params(stmt) -> set:
    """编译后的绑定参数（IN 列表展平），便于断言过滤条件确实带上目标 id。"""
    out = set()
    for value in stmt.compile().params.values():
        if isinstance(value, (list, tuple, set)):
            out.update(value)
        else:
            out.add(value)
    return out


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _DB:
    """记录执行的语句；SELECT 结果按队列弹出。"""

    def __init__(self, *, select_results=None, scalar_value=None):
        self.select_results = list(select_results or [])
        self.scalar_value = scalar_value
        self.calls: list[tuple[str, object, tuple]] = []

    async def execute(self, stmt, *args):
        verb = str(stmt).split()[0].upper()
        self.calls.append((verb, stmt, args))
        if verb == "SELECT":
            return _Result(self.select_results.pop(0) if self.select_results else [])
        return None

    async def scalar(self, stmt):
        self.calls.append(("SELECT", stmt, ()))
        return self.scalar_value

    @property
    def verbs(self):
        return [c[0] for c in self.calls]


# ---------------------------------------------------------------- get_detail


@pytest.mark.asyncio
async def test_get_detail_returns_row_and_filters_soft_delete():
    agent = SimpleNamespace(id=AGENT)
    db = _DB(select_results=[[agent]])

    out = await AgentRepository(db).get_detail(AGENT)  # type: ignore[arg-type]

    assert out is agent
    sql = str(db.calls[0][1])
    assert "deleted_at IS NULL" in sql
    assert AGENT in _params(db.calls[0][1])


@pytest.mark.asyncio
async def test_get_detail_missing_returns_none():
    db = _DB(select_results=[[]])
    assert await AgentRepository(db).get_detail(AGENT) is None  # type: ignore[arg-type]


# ----------------------------------------------------------- replace_kb_bindings


@pytest.mark.asyncio
async def test_replace_validates_tenant_and_dedupes_before_insert():
    a, b = uuid4(), uuid4()
    db = _DB(select_results=[[a, b]])
    repo = AgentRepository(db)  # type: ignore[arg-type]

    await repo.replace_kb_bindings(AGENT, [a, b, a], tenant_id=TENANT)

    assert db.verbs == ["SELECT", "DELETE", "INSERT"]
    select_stmt = db.calls[0][1]
    params = _params(select_stmt)
    assert a in params and b in params
    assert TENANT in params
    assert "deleted_at IS NULL" in str(select_stmt)
    assert "tenant_id" in str(select_stmt)

    # 去重后只插两行，否则主键 (agent_id, kb_id) 冲突
    inserted = db.calls[2][2][0]
    assert inserted == [{"agent_id": AGENT, "kb_id": a}, {"agent_id": AGENT, "kb_id": b}]


@pytest.mark.asyncio
async def test_replace_empty_ids_only_unlinks():
    db = _DB()
    repo = AgentRepository(db)  # type: ignore[arg-type]

    await repo.replace_kb_bindings(AGENT, [], tenant_id=TENANT)

    assert db.verbs == ["DELETE"]
    assert str(db.calls[0][1]).startswith("DELETE")


@pytest.mark.asyncio
async def test_replace_missing_or_foreign_kb_keeps_existing_bindings():
    """校验失败时不得先解绑 —— 否则 agent 会静默丢光知识库。"""
    a, foreign = uuid4(), uuid4()
    db = _DB(select_results=[[a]])  # 只有 a 属于本租户
    repo = AgentRepository(db)  # type: ignore[arg-type]

    with pytest.raises(NotFoundError, match="知识库不存在或无权访问"):
        await repo.replace_kb_bindings(AGENT, [a, foreign], tenant_id=TENANT)

    assert db.verbs == ["SELECT"], "校验失败前不得执行 DELETE / INSERT"


@pytest.mark.asyncio
async def test_replace_duplicate_missing_id_still_validated_once():
    missing = uuid4()
    db = _DB(select_results=[[]])
    repo = AgentRepository(db)  # type: ignore[arg-type]

    with pytest.raises(NotFoundError):
        await repo.replace_kb_bindings(AGENT, [missing, missing], tenant_id=TENANT)

    assert db.verbs == ["SELECT"]


# ------------------------------------------------------------- AgentApiKeyRepository


def _key(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "agent_id": AGENT,
        "key_hash": "hash",
        "revoked_at": None,
        "last_used_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _FlushDB(_DB):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.flushes = 0

    async def flush(self):
        self.flushes += 1


@pytest.mark.asyncio
async def test_api_key_get_by_hash_returns_row_or_none():
    row = _key(key_hash="h1")
    db = _DB(select_results=[[row]])
    repo = AgentApiKeyRepository(db)  # type: ignore[arg-type]

    assert await repo.get_by_hash("h1") is row
    assert "h1" in _params(db.calls[0][1])

    db_empty = _DB(select_results=[[]])
    assert await AgentApiKeyRepository(db_empty).get_by_hash("missing") is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_api_key_count_active_handles_none_and_counts():
    db = _DB(scalar_value=None)
    assert await AgentApiKeyRepository(db).count_active(TENANT, AGENT) == 0  # type: ignore[arg-type]

    db2 = _DB(scalar_value=3)
    assert await AgentApiKeyRepository(db2).count_active(TENANT, AGENT) == 3  # type: ignore[arg-type]
    sql = str(db2.calls[0][1])
    assert "revoked_at IS NULL" in sql, "只统计未吊销密钥"
    params = _params(db2.calls[0][1])
    assert TENANT in params and AGENT in params


@pytest.mark.asyncio
async def test_api_key_list_by_agent_excludes_revoked_by_default():
    row = _key()
    db = _DB(select_results=[[row]])
    repo = AgentApiKeyRepository(db)  # type: ignore[arg-type]

    rows = await repo.list_by_agent(TENANT, AGENT)

    assert rows == [row]
    stmt = db.calls[0][1]
    sql = str(stmt)
    assert "revoked_at IS NULL" in sql
    assert "ORDER BY" in sql.upper() and "DESC" in sql.upper()
    params = _params(stmt)
    assert TENANT in params and AGENT in params


@pytest.mark.asyncio
async def test_api_key_list_by_agent_include_revoked():
    db = _DB(select_results=[[]])
    repo = AgentApiKeyRepository(db)  # type: ignore[arg-type]

    assert await repo.list_by_agent(TENANT, AGENT, include_revoked=True) == []
    assert "revoked_at IS NULL" not in str(db.calls[0][1])


@pytest.mark.asyncio
async def test_api_key_touch_last_used_sets_utc_and_flushes():
    key = _key(last_used_at=None)
    db = _FlushDB()
    repo = AgentApiKeyRepository(db)  # type: ignore[arg-type]
    before = datetime.now(UTC)

    await repo.touch_last_used(key)

    assert key.last_used_at is not None
    assert key.last_used_at.tzinfo is not None
    assert before <= key.last_used_at <= datetime.now(UTC)
    assert db.flushes == 1


def test_agent_api_key_model_has_no_soft_delete():
    """密钥吊销走 revoked_at，模型不带 deleted_at（清理/查询不要误用软删过滤）。"""
    assert not hasattr(AgentApiKey, "deleted_at")
