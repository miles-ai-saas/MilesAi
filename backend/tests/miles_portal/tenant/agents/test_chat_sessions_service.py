"""会话 CRUD 与读取路径：列表批量计数、创建复用、详情翻页、删除级联。

这些接口都不改业务结果，但写错会造成「会话列表消息数恒为 0」「详情翻页丢消息」
「删除留下孤儿消息」这类静默故障，故逐条锁定。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.chat_io import ChatArtifact
from miles_core.models.agent.chat_session import AgentChatMessage, AgentChatSession
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.chat_sessions import ChatSessionCreate, ChatSessionUpdate
from miles_portal.tenant.agents.services import chat_sessions as mod
from miles_portal.tenant.agents.services.chat_sessions import (
    MAX_SESSION_TITLE,
    AgentChatSessionService,
    _artifacts_payload,
    _derive_title,
)

TENANT = uuid4()
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


class _Scalars:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Scalars:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_session(**kw) -> AgentChatSession:
    defaults = {
        "id": "conv-1",
        "tenant_id": TENANT,
        "agent_id": uuid4(),
        "title": "新对话",
        "created_at": NOW,
        "updated_at": NOW,
    }
    return AgentChatSession(**{**defaults, **kw})


def make_message(**kw) -> AgentChatMessage:
    defaults = {
        "id": uuid4(),
        "session_id": "conv-1",
        "tenant_id": TENANT,
        "agent_id": uuid4(),
        "role": "user",
        "content": "hi",
        "sort_index": 0,
        "created_at": NOW,
    }
    return AgentChatMessage(**{**defaults, **kw})


def make_service(*, agent=None, session=None, total=0, counts=None, rows=None, max_sort=-1, next_sorted=0):
    db = AsyncMock()
    db.add = MagicMock()
    db.delete = AsyncMock()
    db.get = AsyncMock(return_value=session)
    db.scalar = AsyncMock(side_effect=[max_sort, total, next_sorted])
    db.scalars = AsyncMock(return_value=_Scalars(rows or []))
    db.execute = AsyncMock(return_value=_Rows(list((counts or {}).items())))
    svc = AgentChatSessionService(db, make_ctx())
    svc._agent_repo = SimpleNamespace(get_detail=AsyncMock(return_value=agent or SimpleNamespace(tenant_id=TENANT, deleted_at=None)))
    return SimpleNamespace(svc=svc, db=db)


# ── 纯函数 ─────────────────────────────────────────────────────


def test_derive_title_only_for_default_title() -> None:
    assert _derive_title("已有标题", "新问题") == "已有标题"


def test_derive_title_truncates_with_ellipsis() -> None:
    assert _derive_title("新对话", "查一下最近的订单情况") == "查一下最近的订单情况"
    assert _derive_title("新对话", "长" * 30) == f"{'长' * 28}…"


def test_derive_title_keeps_blank_query() -> None:
    assert _derive_title("新对话", "   ") == "新对话"


def test_artifacts_payload_returns_none_when_empty() -> None:
    from miles_common.schemas.chat_io import ChatResponse

    assert _artifacts_payload(ChatResponse(answer="a")) is None


def test_artifacts_payload_dumps_artifacts() -> None:
    from miles_common.schemas.chat_io import ChatResponse

    response = ChatResponse(answer="a", artifacts=[ChatArtifact(kind="image", attachment_id=uuid4(), caption="完成")])

    payload = _artifacts_payload(response)

    assert payload is not None
    assert payload[0]["kind"] == "image"
    assert payload[0]["caption"] == "完成"


def test_artifacts_payload_adds_job_placeholders_and_dedupes() -> None:
    from miles_common.schemas.chat_io import ChatResponse

    jid = str(uuid4())
    response = ChatResponse(
        answer="a",
        artifacts=[ChatArtifact(kind="image", job_id=jid)],
        generative_jobs=[
            {"id": jid, "kind": "image", "status": "running"},  # 已由 artifacts 覆盖
            {"id": "job-2", "kind": "video", "status": "weird"},
            {"id": "", "kind": "image"},
        ],
    )

    payload = _artifacts_payload(response)

    assert [a.get("job_id") for a in payload] == [jid, "job-2"]
    # 未知状态降级为 pending，避免前端按未知状态渲染
    assert payload[1] == {"kind": "video", "job_id": "job-2", "status": "pending"}


def test_artifacts_payload_reads_job_objects_by_attribute() -> None:
    from miles_common.schemas.chat_io import ChatResponse

    job = SimpleNamespace(id="job-3", kind="image", status="success")

    # 契约是 list[dict]，但运行期也可能拿到 ORM/对象，故绕过校验构造
    payload = _artifacts_payload(ChatResponse.model_construct(answer="a", generative_jobs=[job]))

    assert payload == [{"kind": "image", "job_id": "job-3", "status": "success"}]


# ── 列表 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_sessions_uses_one_batch_count_query() -> None:
    agent_id = uuid4()
    rows = [make_session(id="c1", agent_id=agent_id), make_session(id="c2", agent_id=agent_id)]
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), counts={"c1": 3}, rows=rows)
    harness.db.scalar = AsyncMock(return_value=5)

    page = await harness.svc.list_sessions(agent_id, PageParams(page=2, size=2))

    assert (page.total, page.page, page.size) == (5, 2, 2)
    assert [i.message_count for i in page.items] == [3, 0]
    # 一次 GROUP BY 覆盖两个会话，而不是每会话一次 count
    harness.db.execute.assert_awaited_once()
    sql = " ".join(str(harness.db.execute.await_args.args[0]).split())
    assert "GROUP BY" in sql.upper()
    assert "agt_chat_messages.session_id IN" in sql
    assert "ORDER BY agt_chat_sessions.updated_at DESC" in " ".join(str(harness.db.scalars.await_args.args[0]).split())


@pytest.mark.asyncio
async def test_list_sessions_rejects_missing_agent() -> None:
    harness = make_service(agent=None)
    harness.svc._agent_repo.get_detail = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError):
        await harness.svc.list_sessions(uuid4(), PageParams(page=1, size=10))


@pytest.mark.asyncio
async def test_message_counts_skips_empty_and_casts_to_int() -> None:
    harness = make_service(counts={"c1": "7"})

    assert await harness.svc._message_counts([]) == {}
    assert await harness.svc._message_counts(["c1"]) == {"c1": 7}


@pytest.mark.asyncio
async def test_next_sort_index_defaults_to_zero() -> None:
    harness = make_service(max_sort=None)

    assert await harness.svc._next_sort_index("c1") == 0


# ── 创建 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_session_generates_id_and_defaults_title() -> None:
    agent_id = uuid4()
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=None)

    out = await harness.svc.create_session(agent_id, ChatSessionCreate())

    row = harness.db.add.call_args.args[0]
    assert UUID(str(out.id))  # 自动生成的 id 是合法 UUID 字符串
    assert row.title == "新对话"
    assert row.tenant_id == TENANT
    assert row.agent_id == agent_id
    assert row.created_at == row.updated_at
    harness.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_create_session_truncates_title() -> None:
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=None)

    await harness.svc.create_session(uuid4(), ChatSessionCreate(title="长" * MAX_SESSION_TITLE))

    assert len(harness.db.add.call_args.args[0].title) == MAX_SESSION_TITLE


@pytest.mark.asyncio
async def test_create_session_rejects_blank_id() -> None:
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=None)

    with pytest.raises(BadRequestError, match="会话 ID 无效"):
        await harness.svc.create_session(uuid4(), ChatSessionCreate(id="   "))


@pytest.mark.asyncio
async def test_create_session_reuses_existing_same_agent() -> None:
    agent_id = uuid4()
    existing = make_session(id="fixed", agent_id=agent_id)
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=existing, counts={"fixed": 2})

    out = await harness.svc.create_session(agent_id, ChatSessionCreate(id="fixed"))

    assert out.id == "fixed"
    assert out.message_count == 2
    harness.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_session_rejects_id_taken_by_other_agent() -> None:
    existing = make_session(id="fixed", agent_id=uuid4())
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=existing)

    with pytest.raises(BadRequestError, match="会话 ID 已被其他智能体使用"):
        await harness.svc.create_session(uuid4(), ChatSessionCreate(id="fixed"))


@pytest.mark.asyncio
async def test_create_session_rejects_foreign_tenant_id() -> None:
    existing = make_session(id="fixed", tenant_id=uuid4())
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=existing)

    with pytest.raises(ForbiddenError):
        await harness.svc.create_session(uuid4(), ChatSessionCreate(id="fixed"))


# ── 详情 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_session_returns_ascending_page_with_cursor() -> None:
    agent_id = uuid4()
    row = make_session(agent_id=agent_id)
    # desc 返回 limit+1 条 → 说明还有更早的
    rows = [make_message(sort_index=9), make_message(sort_index=8), make_message(sort_index=7)]
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=row, rows=rows)
    harness.db.execute = AsyncMock(return_value=_Rows([("conv-1", 3)]))

    detail = await harness.svc.get_session(agent_id, "conv-1", before_sort_index=10, limit=2)

    assert detail.has_more is True
    # 只返回前 2 条，并按 sort_index 升序（前端直接渲染）
    assert [m.sort_index for m in detail.messages] == [8, 9]
    assert detail.message_count == 3
    sql = " ".join(str(harness.db.scalars.await_args.args[0]).split())
    assert "agt_chat_messages.sort_index < " in sql
    assert "ORDER BY agt_chat_messages.sort_index DESC" in sql
    assert "LIMIT" in sql.upper()


@pytest.mark.asyncio
async def test_get_session_without_cursor_omits_cursor_filter() -> None:
    agent_id = uuid4()
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=make_session(agent_id=agent_id), rows=[])

    detail = await harness.svc.get_session(agent_id, "conv-1")

    assert detail.has_more is False
    assert detail.messages == []
    sql = " ".join(str(harness.db.scalars.await_args.args[0]).split())
    assert "sort_index < " not in sql


@pytest.mark.asyncio
async def test_get_session_hydrates_artifacts() -> None:
    agent_id = uuid4()
    msg = make_message(artifacts=[{"job_id": str(uuid4()), "status": "pending"}])
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=make_session(agent_id=agent_id), rows=[msg])
    hydrate = AsyncMock(return_value=False)

    import miles_portal.tenant.agents.services.chat_sessions as cs

    original = cs.hydrate_chat_messages_artifacts
    cs.hydrate_chat_messages_artifacts = hydrate
    try:
        await harness.svc.get_session(agent_id, "conv-1")
    finally:
        cs.hydrate_chat_messages_artifacts = original

    hydrate.assert_awaited_once_with(harness.db, [msg])


@pytest.mark.asyncio
async def test_get_session_rejects_unknown_or_mismatched_session() -> None:
    agent_id = uuid4()

    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=None)
    with pytest.raises(NotFoundError):
        await harness.svc.get_session(agent_id, "missing")

    other = make_session(agent_id=uuid4())
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=other)
    with pytest.raises(NotFoundError):
        await harness.svc.get_session(agent_id, other.id)

    foreign = make_session(agent_id=agent_id, tenant_id=uuid4())
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=foreign)
    with pytest.raises(ForbiddenError):
        await harness.svc.get_session(agent_id, foreign.id)


# ── 更新与删除 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_session_strips_title_and_touches_time() -> None:
    agent_id = uuid4()
    row = make_session(agent_id=agent_id, title="旧")
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=row, counts={"conv-1": 1})

    out = await harness.svc.update_session(agent_id, "conv-1", ChatSessionUpdate(title="  新标题  "))

    assert out.title == "新标题"
    assert row.updated_at > NOW
    harness.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_update_session_rejects_unknown() -> None:
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=None)

    with pytest.raises(NotFoundError):
        await harness.svc.update_session(uuid4(), "missing", ChatSessionUpdate(title="x"))


@pytest.mark.asyncio
async def test_delete_session_removes_messages_then_row() -> None:
    agent_id = uuid4()
    row = make_session(agent_id=agent_id)
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=row)

    await harness.svc.delete_session(agent_id, "conv-1")

    sql = str(harness.db.execute.await_args.args[0])
    assert "DELETE FROM agt_chat_messages" in sql
    assert "agt_chat_messages.session_id = " in sql
    harness.db.delete.assert_awaited_once_with(row)
    harness.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_delete_session_rejects_foreign_or_missing() -> None:
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=None)
    with pytest.raises(NotFoundError):
        await harness.svc.delete_session(uuid4(), "missing")

    foreign = make_session(tenant_id=uuid4())
    harness = make_service(agent=SimpleNamespace(tenant_id=TENANT, deleted_at=None), session=foreign)
    with pytest.raises(ForbiddenError):
        await harness.svc.delete_session(foreign.agent_id, foreign.id)


@pytest.mark.asyncio
async def test_persist_chat_turn_delegates_to_service(monkeypatch) -> None:
    """便捷入口只做转发，不要在这里另写一份写库逻辑。"""
    db = AsyncMock()
    ctx = make_ctx()
    agent_id = uuid4()
    body = SimpleNamespace(conversation_id="conv-1")
    spy = AsyncMock()
    monkeypatch.setattr(mod.AgentChatSessionService, "persist_turn", spy)

    await mod.persist_chat_turn(db, ctx, agent_id, body, response=None, trace_id="t1", user_query="q")

    spy.assert_awaited_once()
    assert spy.await_args.args == (agent_id, body)
    assert spy.await_args.kwargs == {"response": None, "trace_id": "t1", "user_query": "q"}
