"""智能体子视图路由分发、SSE 响应与 deps 工厂测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.agents.schemas.agent import AgentCreate, AgentPackage, AgentUpdate, ChatRequest
from miles_portal.tenant.agents.schemas.api_access import AgentApiKeyCreate
from miles_portal.tenant.agents.schemas.chat_sessions import ChatSessionCreate, ChatSessionUpdate
from miles_portal.tenant.agents.schemas.schedule import AgentScheduleCreate, AgentScheduleUpdate
from miles_portal.tenant.agents.views.agents import (
    api_access,
    call_records,
    chat,
    crud,
    deps,
    memories,
    schedules,
    sessions,
)

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()
REQUEST = SimpleNamespace(
    headers={"user-agent": "UA/1"},
    client=SimpleNamespace(host="1.2.3.4"),
)


def _page(items):
    return PageResult(items=items, total=len(items), page=2, size=5)


# ── crud ─────────────────────────────────────────────────────


@pytest.fixture
def crud_env(monkeypatch):
    agent = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_agents=AsyncMock(return_value=_page(["a"])),
        create_agent=AsyncMock(return_value="created"),
        import_package=AsyncMock(return_value="imported"),
        get_agent=AsyncMock(return_value="agent"),
        update_agent=AsyncMock(return_value="updated"),
        delete_agent=AsyncMock(),
        export_package=AsyncMock(return_value="pkg"),
    )
    stats = SimpleNamespace(overview=AsyncMock(return_value="stats"))
    arch = SimpleNamespace(overview=AsyncMock(return_value="arch"))
    monkeypatch.setattr(crud, "agent_svc", lambda db, ctx: agent)
    monkeypatch.setattr(crud, "stats_svc", lambda db, ctx: stats)
    monkeypatch.setattr(crud, "arch_svc", lambda db, ctx: arch)
    return SimpleNamespace(agent=agent, stats=stats, arch=arch)


@pytest.mark.asyncio
async def test_crud_meta_list_and_create(crud_env):
    category_id, tag = uuid4(), uuid4()

    assert (await crud.agents_meta(ctx=CTX, db=DB)).data == "meta"
    crud_env.agent.get_meta.assert_awaited_once()

    resp = await crud.list_agents(params=PAGE, agent_type=None, category_id=category_id, tag_ids=[tag], ctx=CTX, db=DB)
    crud_env.agent.list_agents.assert_awaited_once_with(PAGE, agent_type=None, category_id=category_id, tag_ids=[tag])
    assert resp.data.items == ["a"] and resp.data.page == 2 and resp.data.size == 5

    body = AgentCreate(name="助手")
    assert (await crud.create_agent(body, ctx=CTX, db=DB)).data == "created"
    crud_env.agent.create_agent.assert_awaited_once_with(body)

    pkg = AgentPackage(agent=body)
    assert (await crud.import_agent(pkg, ctx=CTX, db=DB)).data == "imported"
    crud_env.agent.import_package.assert_awaited_once_with(pkg)


@pytest.mark.asyncio
async def test_crud_get_update_delete(crud_env):
    agent_id = uuid4()
    update = AgentUpdate(name="新名")

    assert (await crud.get_agent(agent_id, ctx=CTX, db=DB)).data == "agent"
    crud_env.agent.get_agent.assert_awaited_once_with(agent_id)

    assert (await crud.update_agent(agent_id, update, ctx=CTX, db=DB)).data == "updated"
    crud_env.agent.update_agent.assert_awaited_once_with(agent_id, update)

    resp = await crud.delete_agent(agent_id, ctx=CTX, db=DB)
    crud_env.agent.delete_agent.assert_awaited_once_with(agent_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_crud_stats_architecture_export(crud_env):
    agent_id = uuid4()

    assert (await crud.agent_stats(agent_id, days=30, ctx=CTX, db=DB)).data == "stats"
    crud_env.stats.overview.assert_awaited_once_with(agent_id, days=30)

    assert (await crud.agent_architecture(agent_id, ctx=CTX, db=DB)).data == "arch"
    crud_env.arch.overview.assert_awaited_once_with(agent_id)

    assert (await crud.export_agent(agent_id, ctx=CTX, db=DB)).data == "pkg"
    crud_env.agent.export_package.assert_awaited_once_with(agent_id)


# ── chat ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_delegates_to_agent_service(monkeypatch):
    svc = SimpleNamespace(chat=AsyncMock(return_value="answer"))
    monkeypatch.setattr(chat, "agent_svc", lambda db, ctx: svc)
    agent_id = uuid4()
    body = ChatRequest(query="你好")

    assert (await chat.chat_agent(agent_id, body, ctx=CTX, db=DB)).data == "answer"
    svc.chat.assert_awaited_once_with(agent_id, body)


@pytest.mark.asyncio
async def test_chat_stream_returns_sse_with_headers(monkeypatch):
    async def fake_iter(ctx, agent_id, body):
        yield "data: 1\n\n"
        yield "data: 2\n\n"

    monkeypatch.setattr(
        "miles_portal.tenant.agents.services.chat_sse.iter_agent_chat_sse",
        fake_iter,
    )
    agent_id = uuid4()

    resp = await chat.chat_agent_stream(agent_id, ChatRequest(query="hi"), ctx=CTX)

    assert resp.media_type == "text/event-stream"
    assert resp.headers["Cache-Control"] == "no-cache"
    assert resp.headers["X-Accel-Buffering"] == "no"
    chunks = [c async for c in resp.body_iterator]
    assert chunks == ["data: 1\n\n", "data: 2\n\n"]


# ── api_access ───────────────────────────────────────────────


@pytest.fixture
def api_access_env(monkeypatch):
    svc = SimpleNamespace(
        create_debug_token=AsyncMock(return_value="debug-token"),
        list_api_keys=AsyncMock(return_value=["k"]),
        create_api_key=AsyncMock(return_value="created-key"),
        revoke_api_key=AsyncMock(return_value="revoked-key"),
    )
    monkeypatch.setattr(api_access, "api_access_svc", lambda db, ctx: svc)
    return svc


@pytest.mark.asyncio
async def test_api_access_debug_token_appends_user_agent(api_access_env):
    agent_id = uuid4()

    resp = await api_access.create_agent_debug_token(agent_id, REQUEST, ctx=CTX, db=DB)

    assert resp.data == "debug-token"
    kwargs = api_access_env.create_debug_token.await_args.kwargs
    assert kwargs["user_agent"] == "agent-api-debug;UA/1"
    assert kwargs["ip"] == "1.2.3.4"


@pytest.mark.asyncio
async def test_api_access_debug_token_without_ua_or_client(api_access_env):
    agent_id = uuid4()
    bare_request = SimpleNamespace(headers={}, client=None)

    await api_access.create_agent_debug_token(agent_id, bare_request, ctx=CTX, db=DB)

    kwargs = api_access_env.create_debug_token.await_args.kwargs
    assert kwargs["user_agent"] == "agent-api-debug"
    assert kwargs["ip"] is None


@pytest.mark.asyncio
async def test_api_access_key_routes(api_access_env):
    agent_id, key_id = uuid4(), uuid4()

    assert (await api_access.list_agent_api_keys(agent_id, include_revoked=True, ctx=CTX, db=DB)).data == ["k"]
    api_access_env.list_api_keys.assert_awaited_once_with(agent_id, include_revoked=True)

    body = AgentApiKeyCreate(name="脚本")
    assert (await api_access.create_agent_api_key(agent_id, body, ctx=CTX, db=DB)).data == "created-key"
    api_access_env.create_api_key.assert_awaited_once_with(agent_id, body)

    assert (await api_access.revoke_agent_api_key(agent_id, key_id, ctx=CTX, db=DB)).data == "revoked-key"
    api_access_env.revoke_api_key.assert_awaited_once_with(agent_id, key_id)


# ── call_records ─────────────────────────────────────────────


@pytest.fixture
def call_record_env(monkeypatch):
    svc = SimpleNamespace(
        list_records=AsyncMock(return_value=_page(["r"])),
        get_record=AsyncMock(return_value="record"),
    )
    monkeypatch.setattr(call_records, "call_record_svc", lambda db, ctx: svc)
    return svc


@pytest.mark.asyncio
async def test_call_records_passes_filters_and_parsed_times(call_record_env):
    agent_id = uuid4()

    resp = await call_records.list_agent_call_records(
        agent_id,
        params=PAGE,
        status="success",
        conversation_id="c1",
        route="rag",
        q="退款",
        from_dt="2026-12-01",
        to_dt="2026-12-18T10:00:00+08:00",
        ctx=CTX,
        db=DB,
    )

    assert resp.data.items == ["r"] and resp.data.page == 2 and resp.data.size == 5
    kwargs = call_record_env.list_records.await_args.kwargs
    assert kwargs["status"] == "success"
    assert kwargs["conversation_id"] == "c1"
    assert kwargs["route"] == "rag"
    assert kwargs["q"] == "退款"
    assert kwargs["from_dt"] is not None and kwargs["to_dt"] is not None


@pytest.mark.asyncio
async def test_call_records_detail(call_record_env):
    agent_id, call_id = uuid4(), uuid4()

    assert (await call_records.get_agent_call_record(agent_id, call_id, ctx=CTX, db=DB)).data == "record"
    call_record_env.get_record.assert_awaited_once_with(agent_id, call_id)


# ── memories ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_memories_routes(monkeypatch):
    svc = SimpleNamespace(
        list_mine=AsyncMock(return_value="list"),
        get_mine=AsyncMock(return_value="item"),
        clear_mine=AsyncMock(return_value=4),
    )
    monkeypatch.setattr(memories, "user_memory_svc", lambda db, ctx: svc)
    agent_id = uuid4()

    assert (await memories.list_agent_user_memories(agent_id, ctx=CTX, db=DB)).data == "list"
    svc.list_mine.assert_awaited_once_with(agent_id)

    assert (await memories.get_agent_user_memory(agent_id, "preference", ctx=CTX, db=DB)).data == "item"
    svc.get_mine.assert_awaited_once_with(agent_id, "preference")

    resp = await memories.clear_agent_user_memories(agent_id, ctx=CTX, db=DB)
    svc.clear_mine.assert_awaited_once_with(agent_id)
    assert resp.data == {"deleted": 4} and resp.message == "已清空"


# ── schedules ────────────────────────────────────────────────


@pytest.fixture
def schedule_env(monkeypatch):
    svc = SimpleNamespace(
        list_schedules=AsyncMock(return_value=_page(["s"])),
        create_schedule=AsyncMock(return_value="created"),
        update_schedule=AsyncMock(return_value="updated"),
        delete_schedule=AsyncMock(),
        list_runs=AsyncMock(return_value=_page(["run"])),
    )
    monkeypatch.setattr(schedules, "schedule_svc", lambda db, ctx: svc)
    return svc


@pytest.mark.asyncio
async def test_schedule_routes(schedule_env):
    agent_id, schedule_id = uuid4(), uuid4()

    resp = await schedules.list_agent_schedules(agent_id, params=PAGE, ctx=CTX, db=DB)
    schedule_env.list_schedules.assert_awaited_once_with(agent_id, PAGE)
    assert resp.data.items == ["s"] and resp.data.page == 2

    create = AgentScheduleCreate(content="日报", cron="0 9 * * *")
    assert (await schedules.create_agent_schedule(agent_id, create, ctx=CTX, db=DB)).data == "created"
    schedule_env.create_schedule.assert_awaited_once_with(agent_id, create)

    update = AgentScheduleUpdate(enabled=False)
    assert (await schedules.update_agent_schedule(agent_id, schedule_id, update, ctx=CTX, db=DB)).data == "updated"
    schedule_env.update_schedule.assert_awaited_once_with(agent_id, schedule_id, update)

    del_resp = await schedules.delete_agent_schedule(agent_id, schedule_id, ctx=CTX, db=DB)
    schedule_env.delete_schedule.assert_awaited_once_with(agent_id, schedule_id)
    assert del_resp.message == "已删除"

    runs = await schedules.list_agent_schedule_runs(agent_id, schedule_id, params=PAGE, ctx=CTX, db=DB)
    schedule_env.list_runs.assert_awaited_once_with(agent_id, schedule_id, PAGE)
    assert runs.data.items == ["run"] and runs.data.page == 2


# ── sessions ─────────────────────────────────────────────────


@pytest.fixture
def session_env(monkeypatch):
    svc = SimpleNamespace(
        list_sessions=AsyncMock(return_value=_page(["cs"])),
        create_session=AsyncMock(return_value="created"),
        get_session=AsyncMock(return_value="detail"),
        update_session=AsyncMock(return_value="updated"),
        delete_session=AsyncMock(),
    )
    monkeypatch.setattr(sessions, "chat_session_svc", lambda db, ctx: svc)
    return svc


@pytest.mark.asyncio
async def test_session_routes(session_env):
    agent_id, session_id = uuid4(), "conv-1"

    resp = await sessions.list_agent_chat_sessions(agent_id, params=PAGE, ctx=CTX, db=DB)
    session_env.list_sessions.assert_awaited_once_with(agent_id, PAGE)
    assert resp.data.items == ["cs"] and resp.data.page == 2

    create = ChatSessionCreate(title="新对话")
    assert (await sessions.create_agent_chat_session(agent_id, create, ctx=CTX, db=DB)).data == "created"
    session_env.create_session.assert_awaited_once_with(agent_id, create)

    assert (await sessions.get_agent_chat_session(agent_id, session_id, before_sort_index=5, limit=20, ctx=CTX, db=DB)).data == "detail"
    session_env.get_session.assert_awaited_once_with(agent_id, session_id, before_sort_index=5, limit=20)

    update = ChatSessionUpdate(title="改名")
    assert (await sessions.update_agent_chat_session(agent_id, session_id, update, ctx=CTX, db=DB)).data == "updated"
    session_env.update_session.assert_awaited_once_with(agent_id, session_id, update)

    del_resp = await sessions.delete_agent_chat_session(agent_id, session_id, ctx=CTX, db=DB)
    session_env.delete_session.assert_awaited_once_with(agent_id, session_id)
    assert del_resp.message == "已删除"


# ── deps 工厂 ────────────────────────────────────────────────


def test_deps_factories_construct_real_services():
    factories = (
        deps.agent_svc,
        deps.user_memory_svc,
        deps.api_access_svc,
        deps.stats_svc,
        deps.arch_svc,
        deps.schedule_svc,
        deps.call_record_svc,
        deps.chat_session_svc,
    )
    for factory in factories:
        assert factory(DB, CTX) is not None
