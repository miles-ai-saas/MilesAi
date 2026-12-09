"""升格用例：会话全文回填、租户归属与缺字段拒绝。

升格的价值在于把「真实发生的一轮对话」变成可回归的用例。若会话全文取不到，
会把 preview 截断文本当成用例问题/答案，评测就永远只能命中截断前缀。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.tenant import TenantContext
from miles_portal.tenant.eval.services.promote_from_call import promote_case_from_call, resolve_turn_texts

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _One:
    def __init__(self, row) -> None:  # noqa: ANN001
        self._row = row

    def scalar_one_or_none(self):
        return self._row


def _ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def _call(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "agent_id": uuid4(),
        "status": "success",
        "query_preview": "预览问题",
        "answer_preview": "预览答案",
        "conversation_id": "conv-1",
        "trace_id": "trace-1",
        "created_at": NOW,
    }
    return SimpleNamespace(**{**defaults, **kw})


def _msg(**kw) -> SimpleNamespace:
    defaults = {"content": "", "sort_index": 1, "role": "assistant"}
    return SimpleNamespace(**{**defaults, **kw})


# ── resolve_turn_texts ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_session_text_replaces_previews() -> None:
    call = _call()
    assistant = _msg(content="完整答案", sort_index=5, role="assistant")
    user = _msg(content="完整问题", sort_index=4, role="user")
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_One(assistant), _One(user)])

    query, answer, used = await resolve_turn_texts(db, call=call)

    assert (query, answer, used) == ("完整问题", "完整答案", True)


@pytest.mark.asyncio
async def test_trace_lookup_misses_but_time_window_finds_assistant() -> None:
    call = _call(trace_id="trace-1")
    assistant = _msg(content="按时间找到的答案", sort_index=5)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_One(None), _One(assistant), _One(_msg(content="问题", role="user", sort_index=4))])

    query, answer, used = await resolve_turn_texts(db, call=call)

    assert answer == "按时间找到的答案"
    assert query == "问题"
    assert used is True


@pytest.mark.asyncio
async def test_without_trace_skips_first_lookup() -> None:
    call = _call(trace_id=None)
    assistant = _msg(content="答案", sort_index=2)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_One(assistant), _One(_msg(content="问题", sort_index=1, role="user"))])

    await resolve_turn_texts(db, call=call)

    # 无 trace 时只有「时间窗」与「user 消息」两次查询
    assert db.execute.await_count == 2


@pytest.mark.asyncio
async def test_no_session_timestamp_falls_back_to_preview() -> None:
    call = _call(trace_id=None, created_at=None)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_One(None))

    query, answer, used = await resolve_turn_texts(db, call=call)

    assert (query, answer, used) == ("预览问题", "预览答案", False)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_blank_user_message_keeps_preview_query() -> None:
    call = _call()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_One(_msg(content="答案", sort_index=2)), _One(_msg(content="   ", sort_index=1, role="user"))])

    query, answer, used = await resolve_turn_texts(db, call=call)

    assert query == "预览问题"
    assert answer == "答案"
    assert used is True


@pytest.mark.asyncio
async def test_blank_assistant_content_keeps_preview_answer() -> None:
    call = _call()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_One(_msg(content="  ", sort_index=2)), _One(_msg(content="问题", sort_index=1, role="user"))])

    query, answer, _ = await resolve_turn_texts(db, call=call)

    assert query == "问题"
    assert answer == "预览答案"


@pytest.mark.asyncio
async def test_prefer_session_false_uses_previews_only() -> None:
    call = _call()
    db = AsyncMock()

    query, answer, used = await resolve_turn_texts(db, call=call, prefer_session_text=False)

    assert (query, answer, used) == ("预览问题", "预览答案", False)
    db.execute.assert_not_awaited()


# ── promote_case_from_call ─────────────────────────────────────


def _db(call) -> MagicMock:  # noqa: ANN001
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_One(call))
    db.scalar = AsyncMock(return_value=-1)
    db.add = MagicMock()
    db.flush = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_missing_call_raises() -> None:
    db = _db(None)

    with pytest.raises(NotFoundError, match="调用记录"):
        await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=uuid4(), call_id=uuid4())


@pytest.mark.asyncio
async def test_empty_query_rejected() -> None:
    call = _call(query_preview="", conversation_id=None)
    db = _db(call)

    with pytest.raises(BadRequestError, match="用户问题"):
        await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=call.agent_id, call_id=call.id)


@pytest.mark.asyncio
async def test_explicit_tenant_is_used_for_lookup_and_row() -> None:
    target = uuid4()
    call = _call(tenant_id=target, conversation_id=None)
    ctx = _ctx(is_superuser=True)
    db = _db(call)

    row = await promote_case_from_call(
        db,
        ctx,
        dataset_id=uuid4(),
        agent_id=call.agent_id,
        call_id=call.id,
        tenant_id=target,
    )

    assert row.tenant_id == target
    stmt = db.execute.await_args.args[0]
    assert target in stmt.compile().params.values()


@pytest.mark.asyncio
async def test_sort_index_continues_after_max() -> None:
    call = _call(conversation_id=None)
    db = _db(call)
    db.scalar = AsyncMock(return_value=7)

    row = await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=call.agent_id, call_id=call.id)

    assert row.sort_index == 8


@pytest.mark.asyncio
async def test_blank_name_generates_prefixed_name_for_failure() -> None:
    call = _call(status="failed", answer_preview="", query_preview="超长问题" * 30, conversation_id=None)
    db = _db(call)

    row = await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=call.agent_id, call_id=call.id)

    assert row.name.startswith("[failed] ")
    assert len(row.name) <= 128


@pytest.mark.asyncio
async def test_explicit_name_is_trimmed() -> None:
    call = _call(conversation_id=None)
    db = _db(call)

    row = await promote_case_from_call(
        db,
        _ctx(),
        dataset_id=uuid4(),
        agent_id=call.agent_id,
        call_id=call.id,
        name="  自定义  ",
    )

    assert row.name == "自定义"


@pytest.mark.asyncio
async def test_expected_override_keeps_lineage() -> None:
    call = _call(conversation_id=None)
    db = _db(call)

    row = await promote_case_from_call(
        db,
        _ctx(),
        dataset_id=uuid4(),
        agent_id=call.agent_id,
        call_id=call.id,
        expected={"rubric": "应给出依据"},
    )

    assert row.expected["rubric"] == "应给出依据"
    assert row.expected["_source"]["call_id"] == str(call.id)
    assert row.expected["_source"]["trace_id"] == "trace-1"


@pytest.mark.asyncio
async def test_unknown_status_defaults_to_unknown() -> None:
    call = _call(status=None, conversation_id=None)
    db = _db(call)

    row = await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=call.agent_id, call_id=call.id)

    assert row.expected["_source"]["call_status"] == "unknown"


@pytest.mark.asyncio
async def test_status_is_normalized() -> None:
    call = _call(status="  FAILED ", answer_preview="", conversation_id=None)
    db = _db(call)

    row = await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=call.agent_id, call_id=call.id)

    assert row.expected["_source"]["call_status"] == "failed"
    assert row.name.startswith("[failed]")


@pytest.mark.asyncio
async def test_success_without_answer_leaves_expected_empty() -> None:
    call = _call(status="success", answer_preview="", conversation_id=None)
    db = _db(call)

    row = await promote_case_from_call(db, _ctx(), dataset_id=uuid4(), agent_id=call.agent_id, call_id=call.id)

    assert "contains" not in row.expected
    assert row.expected["_source"]["call_status"] == "success"
