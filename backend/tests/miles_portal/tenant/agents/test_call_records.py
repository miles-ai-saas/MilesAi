"""对话调用记录：预览/步骤摘要等纯函数、ChatCallRecorder 两条写入路径、查询服务。

这些写入点决定「调用记录里能看到什么」——状态归类、错误码、步骤摘要、关联日志时间窗。
写错不会报错，只是记录失真，故逐条锁定。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.chat_io import ChatRequest, ChatResponse
from miles_core.models.agent.chat_call import AgentChatCall
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.services import call_records as mod
from miles_portal.tenant.agents.services.call_records import (
    AgentCallRecordService,
    ChatCallRecorder,
    build_steps_summary,
    correlation_window,
    count_tool_calls,
    is_compliance_block,
    parse_call_record_datetime,
    preview_text,
    route_allows_user_memory,
)

TENANT = uuid4()


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
        "auth_via": "workbench",
    }
    return TenantContext(**{**defaults, **kw})


# ── 纯函数 ─────────────────────────────────────────────────────


def test_preview_text_strips_and_truncates() -> None:
    assert preview_text("  hi  ") == "hi"
    assert preview_text("") == ""
    assert preview_text(None) == ""  # type: ignore[arg-type]
    assert preview_text("x" * 200) == "x" * 200
    assert preview_text("x" * 201) == f"{'x' * 200}…"
    assert preview_text("abcdef", max_len=3) == "abc…"


def test_build_steps_summary_uses_label_fallbacks_and_caps_at_50() -> None:
    steps = [
        {"type": "tool", "label": "查天气"},
        {"type": "tool", "name": "搜索"},
        {"type": "rag"},
        {"label": "无类型"},
    ]

    assert build_steps_summary(steps) == [
        {"type": "tool", "label": "查天气"},
        {"type": "tool", "label": "搜索"},
        {"type": "rag", "label": "rag"},
        {"type": "step", "label": "无类型"},
    ]
    assert len(build_steps_summary([{"type": "x"}] * 80)) == 50


def test_build_steps_summary_truncates_long_labels() -> None:
    [item] = build_steps_summary([{"type": "tool", "label": "长" * 200}])

    assert len(item["label"]) == 128


def test_build_steps_summary_handles_none() -> None:
    assert build_steps_summary(None) == []


@pytest.mark.parametrize(
    ("step_type", "counted"),
    [
        ("tool", True),
        ("tool_call", True),
        ("tool_invoke", True),
        ("generate_image", True),
        ("generate_video", True),
        ("knowledge_search", True),
        ("rag", False),
        ("step", False),
    ],
)
def test_count_tool_calls_only_counts_tool_step_types(step_type: str, counted: bool) -> None:
    assert count_tool_calls([{"type": step_type}]) == (1 if counted else 0)


def test_count_tool_calls_handles_missing_type_and_none() -> None:
    assert count_tool_calls([{}, {"type": None}]) == 0
    assert count_tool_calls(None) == 0


def test_is_compliance_block_requires_sensitive_word_bad_request() -> None:
    assert is_compliance_block(BadRequestError("命中敏感词：赌博")) is True
    assert is_compliance_block(BadRequestError("参数错误")) is False
    assert is_compliance_block(RuntimeError("敏感词")) is False


def test_correlation_window_pads_before_and_after() -> None:
    created = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    start, end = correlation_window(created, 1500)

    assert start == created - timedelta(seconds=5)
    assert end == created + timedelta(seconds=30) + timedelta(milliseconds=1500)


def test_correlation_window_treats_naive_time_as_utc_and_clamps_negative_latency() -> None:
    start, end = correlation_window(datetime(2026, 1, 1, 12, 0), -999)  # noqa: DTZ001

    assert start.tzinfo is UTC
    assert end == datetime(2026, 1, 1, 12, 0, tzinfo=UTC) + timedelta(seconds=30)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("2026-01-02", datetime(2026, 1, 2, tzinfo=UTC)),
        ("2026-01-02T03:04:05Z", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),
        ("2026-01-02T03:04:05+08:00", datetime(2026, 1, 1, 19, 4, 5, tzinfo=UTC)),
        ("2026-01-02T03:04:05", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),
    ],
)
def test_parse_call_record_datetime(value: str | None, expected: datetime | None) -> None:
    assert parse_call_record_datetime(value) == expected


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("direct_llm", True),
        ("tool_agent", True),
        ("rag", True),
        ("flow", True),
        ("a2a_host", True),
        ("subagent", True),
        ("unknown", False),
        ("", False),
    ],
)
def test_route_allows_user_memory(route: str, expected: bool) -> None:
    assert route_allows_user_memory(route) is expected


# ── ChatCallRecorder ───────────────────────────────────────────


@pytest.fixture
def recorder():
    db = AsyncMock()
    db.add = MagicMock()
    ctx = make_ctx()
    body = ChatRequest(query="hello", conversation_id="conv-1")
    rec = ChatCallRecorder(db, ctx, agent_id=uuid4(), body=body, user_query="hello world", media_count=2)

    with (
        patch.object(mod, "get_chat_usage_totals", lambda: (11, 22)),
        patch.object(mod, "get_trace_id", lambda: "trace-1"),
        patch.object(mod, "persist_chat_turn", AsyncMock()),
        patch.object(mod, "dispatch_task", AsyncMock()),
        patch.object(mod, "user_memory_enabled", lambda _agent: True),
    ):
        db.get = AsyncMock(return_value=SimpleNamespace())
        yield SimpleNamespace(db=db, ctx=ctx, body=body, rec=rec)


@pytest.mark.asyncio
async def test_record_success_writes_expected_fields(recorder) -> None:
    response = ChatResponse(
        answer="答案" * 300,
        steps=[{"type": "tool", "label": "搜索"}, {"type": "rag", "label": "检索"}],
    )
    recorder.rec.set_route("tool_agent")

    await recorder.rec.record_success(response, route="tool_agent")

    row = recorder.db.add.call_args.args[0]
    assert isinstance(row, AgentChatCall)
    assert row.status == "success"
    assert row.route == "tool_agent"
    assert row.tenant_id == recorder.ctx.tenant_id
    assert row.conversation_id == "conv-1"
    assert row.trace_id == "trace-1"
    assert row.actor_user_id == recorder.ctx.user_id
    assert row.query_preview == "hello world"
    assert row.answer_preview == f"{'答案' * 300}"[:200] + "…"
    assert (row.prompt_tokens, row.completion_tokens) == (11, 22)
    assert (row.step_count, row.tool_call_count) == (2, 1)
    assert row.meta == {"media_count": 2}
    assert row.steps_summary == [{"type": "tool", "label": "搜索"}, {"type": "rag", "label": "检索"}]
    assert row.source == "workbench"
    recorder.db.flush.assert_awaited_once()
    mod.persist_chat_turn.assert_awaited_once()
    assert mod.persist_chat_turn.await_args.kwargs["user_query"] == "hello world"


@pytest.mark.asyncio
async def test_record_success_is_idempotent(recorder) -> None:
    response = ChatResponse(answer="a")

    await recorder.rec.record_success(response, route="rag")
    await recorder.rec.record_success(response, route="rag")

    assert recorder.db.add.call_count == 1
    recorder.db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_record_failure_marks_blocked_for_compliance(recorder) -> None:
    await recorder.rec.record_failure(BadRequestError("命中敏感词：赌博"), route="rag")

    row = recorder.db.add.call_args.args[0]
    assert row.status == "blocked"
    # 存异常类名而非 API 信封的 HTTP 码（后者对 AppError 子类恒等于 status_code，信息更少）
    assert row.error_code == "BadRequestError"
    assert row.error_message == "命中敏感词：赌博"
    assert row.steps_summary is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (BadRequestError("x"), "BadRequestError"),
        (ForbiddenError("x"), "ForbiddenError"),
        (NotFoundError("x"), "NotFoundError"),
        (RuntimeError("x"), "RuntimeError"),
        (TimeoutError("x"), "TimeoutError"),
    ],
)
async def test_error_code_is_exception_class_name(recorder, exc: Exception, expected: str) -> None:
    await recorder.rec.record_failure(exc, route="rag")

    assert recorder.db.add.call_args.args[0].error_code == expected


@pytest.mark.asyncio
async def test_record_failure_marks_failed_and_truncates_error(recorder) -> None:
    exc = RuntimeError("x" * 900)
    await recorder.rec.record_failure(exc, route="tool_agent")

    row = recorder.db.add.call_args.args[0]
    assert row.status == "failed"
    assert row.error_code == "RuntimeError"
    assert row.error_message == f"{'x' * 500}…"


@pytest.mark.asyncio
async def test_record_failure_keeps_class_name_even_with_api_code(recorder) -> None:
    """即便异常带了 API 信封用的 ``code``，本列也只存类名，避免两套口径混存。"""
    exc = NotFoundError("nope")
    exc.code = "E_NOT_FOUND"  # type: ignore[attr-defined]
    response = ChatResponse(answer="部分答案", steps=[{"type": "tool"}])

    await recorder.rec.record_failure(exc, route="rag", response=response)

    row = recorder.db.add.call_args.args[0]
    assert row.error_code == "NotFoundError"
    assert row.answer_preview == "部分答案"
    assert row.step_count == 1
    assert mod.persist_chat_turn.await_args.kwargs["response"] is response


@pytest.mark.asyncio
async def test_record_failure_after_success_is_ignored(recorder) -> None:
    await recorder.rec.record_success(ChatResponse(answer="ok"), route="rag")
    await recorder.rec.record_failure(RuntimeError("late"), route="rag")

    assert recorder.db.add.call_count == 1


@pytest.mark.asyncio
async def test_user_memory_dispatch_carries_turn_snapshot(recorder) -> None:
    await recorder.rec.record_success(ChatResponse(answer="答案"), route="rag")

    args = mod.dispatch_task.await_args.kwargs["args"]
    assert args[:3] == [str(recorder.ctx.tenant_id), str(recorder.ctx.user_id), str(recorder.rec.agent_id)]
    assert args[3:] == ["hello world", "答案", "trace-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["unknown", "direct_llm", "subagent"])
async def test_user_memory_dispatch_allowed_routes(recorder, route: str) -> None:
    # subagent 委派自 e338a649 起明确参与长期记忆读写（见 agent-user-memory.md），
    # 不要因为「子智能体的回合」这个直觉把它排除掉。
    await recorder.rec.record_success(ChatResponse(answer="a"), route=route)

    assert mod.dispatch_task.await_count == (0 if route == "unknown" else 1)


@pytest.mark.asyncio
async def test_user_memory_skipped_without_user_or_conversation() -> None:
    for ctx, body in (
        (make_ctx(user_id=None), ChatRequest(query="q", conversation_id="c")),  # type: ignore[arg-type]
        (make_ctx(), ChatRequest(query="q")),
    ):
        db = AsyncMock()
        db.add = MagicMock()
        rec = ChatCallRecorder(db, ctx, agent_id=uuid4(), body=body, user_query="q")
        with (
            patch.object(mod, "get_chat_usage_totals", lambda: (0, 0)),
            patch.object(mod, "get_trace_id", lambda: "t"),
            patch.object(mod, "persist_chat_turn", AsyncMock()),
            patch.object(mod, "dispatch_task", AsyncMock()) as dispatch,
            patch.object(mod, "user_memory_enabled", lambda _a: True),
        ):
            await rec.record_success(ChatResponse(answer="a"), route="rag")
        dispatch.assert_not_awaited()
        db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_user_memory_skipped_when_agent_missing_or_disabled(recorder) -> None:
    recorder.db.get = AsyncMock(return_value=None)
    await recorder.rec.record_success(ChatResponse(answer="a"), route="rag")
    mod.dispatch_task.assert_not_awaited()

    recorder.db.get = AsyncMock(return_value=SimpleNamespace())
    with patch.object(mod, "user_memory_enabled", lambda _a: False):
        await ChatCallRecorder(recorder.db, recorder.ctx, agent_id=uuid4(), body=recorder.body, user_query="q").record_success(
            ChatResponse(answer="a"), route="rag"
        )
    mod.dispatch_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_user_memory_dispatch_failure_is_swallowed(recorder) -> None:
    mod.dispatch_task.side_effect = RuntimeError("broker down")

    await recorder.rec.record_success(ChatResponse(answer="a"), route="rag")

    # 主路径不受影响：记录已写入并落会话
    recorder.db.flush.assert_awaited_once()
    mod.persist_chat_turn.assert_awaited_once()


def test_recorder_route_defaults_to_unknown(recorder) -> None:
    assert recorder.rec.route == "unknown"

    recorder.rec.set_route("rag")

    assert recorder.rec.route == "rag"


def test_recorder_preview_is_truncated(recorder) -> None:
    rec = ChatCallRecorder(recorder.db, recorder.ctx, agent_id=uuid4(), body=ChatRequest(query="q"), user_query="y" * 500)

    assert rec.query_preview == f"{'y' * 200}…"


# ── 查询服务 ───────────────────────────────────────────────────


def make_call(**kw) -> AgentChatCall:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "agent_id": uuid4(),
        "status": "success",
        "route": "rag",
        "query_preview": "q",
        "answer_preview": "a",
        "latency_ms": 100,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "step_count": 0,
        "tool_call_count": 0,
        "created_at": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        "meta": {},
    }
    return AgentChatCall(**{**defaults, **kw})


@pytest.fixture
def service():
    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=_Rows([]))
    db.scalars = AsyncMock(return_value=_Rows([]))
    db.scalar = AsyncMock(return_value=0)
    repo = SimpleNamespace(get_detail=AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT)))
    ctx = make_ctx()
    with patch.object(mod, "AgentRepository", lambda _db: repo):
        svc = AgentCallRecordService(db, ctx)
    yield SimpleNamespace(svc=svc, db=db, repo=repo, ctx=ctx)


@pytest.mark.asyncio
async def test_ensure_agent_rejects_missing_deleted_and_foreign(service) -> None:
    agent_id = uuid4()

    service.repo.get_detail = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await service.svc._ensure_agent(agent_id)

    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT, deleted_at=datetime.now(UTC)))
    with pytest.raises(NotFoundError):
        await service.svc._ensure_agent(agent_id)

    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=uuid4(), deleted_at=None))
    with pytest.raises(ForbiddenError):
        await service.svc._ensure_agent(agent_id)


@pytest.mark.asyncio
async def test_list_records_returns_page_and_attaches_usernames(service) -> None:
    agent_id = uuid4()
    actor = uuid4()
    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT, deleted_at=None))
    service.db.scalar = AsyncMock(return_value=7)
    service.db.scalars = AsyncMock(return_value=_Rows([make_call(agent_id=agent_id, actor_user_id=actor)]))
    service.db.execute = AsyncMock(return_value=_Rows([(actor, "alice")]))

    page = await service.svc.list_records(agent_id, PageParams(page=2, size=5))

    assert (page.total, page.page, page.size) == (7, 2, 5)
    assert page.items[0].actor_username == "alice"


@pytest.mark.asyncio
async def test_list_records_applies_all_filters(service) -> None:
    agent_id = uuid4()
    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT, deleted_at=None))

    await service.svc.list_records(
        agent_id,
        PageParams(page=1, size=10),
        status="failed",
        conversation_id="conv-1",
        route="rag",
        q="  搜索  ",
        from_dt=datetime(2026, 1, 1, tzinfo=UTC),
        to_dt=datetime(2026, 1, 2, tzinfo=UTC),
    )

    sql = " ".join(str(service.db.scalars.await_args.args[0]).split())
    for fragment in (
        "agt_agent_chat_calls.status = ",
        "agt_agent_chat_calls.conversation_id = ",
        "agt_agent_chat_calls.route = ",
        "lower(agt_agent_chat_calls.query_preview) LIKE lower(",
        "lower(agt_agent_chat_calls.answer_preview) LIKE lower(",
        "lower(agt_agent_chat_calls.trace_id) LIKE lower(",
        "agt_agent_chat_calls.created_at >=",
        "agt_agent_chat_calls.created_at <=",
        "ORDER BY agt_agent_chat_calls.created_at DESC",
    ):
        assert fragment in sql, f"缺少过滤条件：{fragment}\n{sql}"
    assert "%搜索%" in service.db.scalars.await_args.args[0].compile().params.values()


@pytest.mark.asyncio
async def test_attach_usernames_skips_query_without_actor_ids(service) -> None:
    rows = [make_call(actor_user_id=None)]

    out = await service.svc._attach_usernames(rows)

    assert out[0].actor_username is None
    service.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_attach_usernames_leaves_unknown_user_blank(service) -> None:
    actor = uuid4()
    service.db.execute = AsyncMock(return_value=_Rows([]))

    out = await service.svc._attach_usernames([make_call(actor_user_id=actor)])

    assert out[0].actor_username is None


@pytest.mark.asyncio
async def test_load_related_hook_logs_short_circuits_without_trace(service) -> None:
    assert await service.svc._load_related_hook_logs(make_call(trace_id=None)) == []
    service.db.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_related_tool_logs_uses_correlation_window(service) -> None:
    row = make_call(latency_ms=2000)
    service.db.scalars = AsyncMock(return_value=_Rows([]))

    with patch.object(mod, "ToolInvocationLogOut", SimpleNamespace(model_validate=lambda i: i)):
        out = await service.svc._load_related_tool_logs(row)

    assert out == []
    stmt = service.db.scalars.await_args.args[0]
    sql = " ".join(str(stmt).split())
    assert "tool_invocation_logs.created_at >=" in sql or "created_at >=" in sql
    assert "LIMIT" in sql.upper()


@pytest.mark.asyncio
async def test_get_record_rejects_missing_or_mismatched_row(service) -> None:
    agent_id = uuid4()
    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT, deleted_at=None))

    service.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await service.svc.get_record(agent_id, uuid4())

    service.db.get = AsyncMock(return_value=make_call(agent_id=uuid4()))
    with pytest.raises(NotFoundError):
        await service.svc.get_record(agent_id, uuid4())


@pytest.mark.asyncio
async def test_get_record_rejects_foreign_tenant_row(service) -> None:
    agent_id = uuid4()
    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT, deleted_at=None))
    service.db.get = AsyncMock(return_value=make_call(agent_id=agent_id, tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await service.svc.get_record(agent_id, uuid4())


@pytest.mark.asyncio
async def test_get_record_returns_detail_with_meta_and_steps(service) -> None:
    agent_id = uuid4()
    row = make_call(agent_id=agent_id, meta={"media_count": 3}, steps_summary=[{"type": "tool"}], trace_id="t1")
    service.repo.get_detail = AsyncMock(return_value=SimpleNamespace(tenant_id=TENANT, deleted_at=None))
    service.db.get = AsyncMock(return_value=row)

    detail = await service.svc.get_record(agent_id, row.id)

    assert detail.id == row.id
    assert detail.meta == {"media_count": 3}
    assert detail.steps_summary == [{"type": "tool"}]
    assert detail.related_tool_logs == []
    assert detail.related_hook_logs == []
