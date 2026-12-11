"""生成任务结果回写聊天消息：artifacts 构造、匹配回写、孤儿消息补写、读取时校正。

这些路径出错时用户看到的是「任务中心有结果、会话里没有图」，且没有任何报错，
故逐条锁定：状态映射、job_id 精确匹配（SQL 是子串匹配，必须二次校验）、
孤儿补写用的 sort_index / agent_id / 文案，以及 hydrate 的跳过与去重规则。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_core.models.agent.chat_session import AgentChatMessage, AgentChatSession
from miles_core.models.model.generative_job import GenerativeJob, GenerativeJobStatus
from miles_portal.tenant.agents.services import chat_artifact_sync as sync

TENANT = uuid4()


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


def make_job(**kw) -> GenerativeJob:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "kind": "image",
        "status": GenerativeJobStatus.SUCCESS,
        "source": "chat",
        "params": {},
        "result": None,
    }
    return GenerativeJob(**{**defaults, **kw})


def make_message(**kw) -> AgentChatMessage:
    defaults = {
        "session_id": "conv-1",
        "tenant_id": TENANT,
        "agent_id": uuid4(),
        "role": "assistant",
        "content": "",
        "artifacts": [],
        "steps": [],
        "sort_index": 0,
    }
    return AgentChatMessage(**{**defaults, **kw})


def make_db(*, messages: list | None = None, session=None, max_sort=None) -> AsyncMock:
    db = AsyncMock()
    db.scalars = AsyncMock(return_value=_Rows(messages or []))
    db.scalar = AsyncMock(return_value=max_sort)
    db.get = AsyncMock(return_value=session)
    # db.add 是同步方法，用 AsyncMock 会留下未 await 的协程
    db.add = MagicMock()
    return db


# ── artifacts 构造 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (GenerativeJobStatus.PENDING, "pending"),
        (GenerativeJobStatus.RUNNING, "running"),
        (GenerativeJobStatus.FAILED, "failed"),
        (GenerativeJobStatus.CANCELLED, "cancelled"),
    ],
)
def test_non_success_status_maps_to_single_pending_like_artifact(status: GenerativeJobStatus, expected: str) -> None:
    job = make_job(status=status)

    arts = sync.artifacts_payload_from_job(job)

    assert len(arts) == 1
    assert arts[0]["status"] == expected
    assert arts[0]["job_id"] == str(job.id)
    assert "attachment_id" not in arts[0]


@pytest.mark.parametrize(("kind", "expected"), [("image", "image"), ("video", "video"), ("audio", "video")])
def test_kind_falls_back_to_video_for_non_image(kind: str, expected: str) -> None:
    arts = sync.artifacts_payload_from_job(make_job(kind=kind))

    assert arts[0]["kind"] == expected


def test_unknown_status_passes_through_raw_value() -> None:
    """将来新增的状态（或历史遗留非枚举值）不能被误标成 success。"""
    arts = sync.artifacts_payload_from_job(make_job(status="queued"))  # type: ignore[arg-type]

    assert arts[0]["status"] == "queued"


def test_success_with_multiple_attachments_maps_media_asset_ids_by_position() -> None:
    job = make_job(
        result={
            "kind": "video",
            "mime_type": "video/mp4",
            "attachment_ids": ["a1", "a2"],
            "media_asset_ids": ["m1"],
        }
    )

    arts = sync.artifacts_payload_from_job(job)

    assert [a["attachment_id"] for a in arts] == ["a1", "a2"]
    # 第一个有对应 media_asset，第二个回退到第一个
    assert [a["media_asset_id"] for a in arts] == ["m1", "m1"]
    assert all(a["status"] == "success" and a["kind"] == "video" for a in arts)
    assert all(a["mime_type"] == "video/mp4" for a in arts)


def test_success_maps_each_media_asset_one_to_one() -> None:
    job = make_job(
        result={
            "kind": "image",
            "attachment_ids": ["a1", "a2"],
            "media_asset_ids": ["m1", "m2"],
            "mime_type": "image/png",
        },
        progress_percent=100,
        progress_message="已完成",
    )

    arts = sync.artifacts_payload_from_job(job)

    assert [a["attachment_id"] for a in arts] == ["a1", "a2"]
    assert [a["media_asset_id"] for a in arts] == ["m1", "m2"]
    # 进度字段原样透传给前端轮询
    assert all(a["progress_percent"] == 100 and a["progress_message"] == "已完成" for a in arts)


def test_success_accepts_singular_id_fields() -> None:
    job = make_job(result={"attachment_id": "a1", "media_asset_id": "m1"})

    arts = sync.artifacts_payload_from_job(job)

    assert len(arts) == 1
    assert arts[0]["attachment_id"] == "a1"
    assert arts[0]["media_asset_id"] == "m1"


def test_success_without_attachments_yields_caption_only() -> None:
    arts = sync.artifacts_payload_from_job(make_job(result={}))

    assert len(arts) == 1
    assert arts[0]["status"] == "success"
    assert arts[0]["caption"] == "生成完成"
    assert "attachment_id" not in arts[0]


def test_non_dict_result_is_treated_as_empty() -> None:
    arts = sync.artifacts_payload_from_job(make_job(result=["not", "a", "dict"]))  # type: ignore[arg-type]

    assert len(arts) == 1
    assert arts[0]["caption"] == "生成完成"


# ── 匹配辅助 ───────────────────────────────────────────────────


def test_job_id_in_payload_handles_none_and_nested_structures() -> None:
    job_id = str(uuid4())

    assert sync._job_id_in_payload(None, job_id) is False
    assert sync._job_id_in_payload([{"nested": {"job_id": job_id}}], job_id) is True
    assert sync._job_id_in_payload([{"job_id": "other"}], job_id) is False


def test_replace_job_artifacts_keeps_other_jobs_and_drops_stale_entries() -> None:
    existing = [
        {"job_id": "a", "status": "running"},
        {"job_id": "b", "status": "success"},
        {"job_id": "a", "status": "success"},
        "not-a-dict",
    ]

    merged = sync._replace_job_artifacts(existing, "a", [{"job_id": "a", "status": "success"}])

    assert merged == [{"job_id": "b", "status": "success"}, {"job_id": "a", "status": "success"}]


def test_replace_job_artifacts_handles_none() -> None:
    assert sync._replace_job_artifacts(None, "a", [{"job_id": "a"}]) == [{"job_id": "a"}]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, None),
        (None, None),
        ("not-a-dict", None),
        ({"conversation_id": "c1"}, "c1"),
        ({"conversation_id": "  c1  "}, "c1"),
        ({"conversation_id": "   "}, None),
        ({"agent_config": {"_conversation_id": "c2"}}, "c2"),
        ({"agent_config": "not-a-dict"}, None),
    ],
)
def test_conversation_id_from_job_params(params: object, expected: str | None) -> None:
    assert sync.conversation_id_from_job_params(params) == expected


# ── 会话标识回退 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_conversation_id_prefers_params_without_querying() -> None:
    db = make_db()

    got = await sync._resolve_conversation_id(db, make_job(params={"conversation_id": "c1"}))

    assert got == "c1"
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_conversation_id_falls_back_to_trace_id_call() -> None:
    db = make_db()
    db.scalar = AsyncMock(return_value=MagicMock(conversation_id="  c9  "))

    got = await sync._resolve_conversation_id(db, make_job(trace_id="t1"))

    assert got == "c9"


@pytest.mark.asyncio
async def test_resolve_conversation_id_returns_none_when_call_has_blank_conversation() -> None:
    db = make_db()
    db.scalar = AsyncMock(return_value=MagicMock(conversation_id="   "))

    assert await sync._resolve_conversation_id(db, make_job(trace_id="t1")) is None


@pytest.mark.asyncio
async def test_resolve_conversation_id_returns_none_when_no_call_found() -> None:
    db = make_db()
    db.scalar = AsyncMock(return_value=None)

    assert await sync._resolve_conversation_id(db, make_job(trace_id="t1")) is None


@pytest.mark.asyncio
async def test_resolve_conversation_id_without_trace_skips_query() -> None:
    db = make_db()

    assert await sync._resolve_conversation_id(db, make_job()) is None
    db.scalar.assert_not_awaited()


# ── 回写已有消息 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_non_terminal_job_is_ignored_without_querying() -> None:
    db = make_db()

    assert await sync.sync_job_result_to_chat_messages(db, make_job(status=GenerativeJobStatus.RUNNING)) == 0
    db.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_patches_message_and_preserves_other_job_artifacts() -> None:
    job = make_job(result={"attachment_id": "a1"})
    msg = make_message(
        artifacts=[{"job_id": str(job.id), "status": "pending"}, {"job_id": "other", "status": "success"}],
        steps=[{"type": "generative_job", "job_id": str(job.id)}],
    )
    db = make_db(messages=[msg])

    patched = await sync.sync_job_result_to_chat_messages(db, job)

    assert patched == 1
    assert [a["job_id"] for a in msg.artifacts] == ["other", str(job.id)]
    assert msg.artifacts[-1]["attachment_id"] == "a1"
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_counts_each_patched_message_once() -> None:
    job = make_job()
    msgs = [make_message(artifacts=[{"job_id": str(job.id)}]) for _ in range(3)]
    db = make_db(messages=msgs)

    assert await sync.sync_job_result_to_chat_messages(db, job) == 3


@pytest.mark.asyncio
async def test_sql_substring_match_is_reverified_in_python() -> None:
    """SQL 用 contains 做子串匹配，命中行不一定真含该 job_id —— 必须二次校验。"""
    job = make_job()
    # artifacts 里是 job_id 的前缀，SQL contains(倒过来) 才可能误命中；这里模拟"查询返回了不相干的行"
    stray = make_message(artifacts=[{"job_id": str(job.id)[:-1]}], steps=[])
    db = make_db(messages=[stray])

    assert await sync.sync_job_result_to_chat_messages(db, job) == 0
    db.flush.assert_not_awaited()


# ── 孤儿消息补写 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_orphan_job_appends_assistant_message_with_next_sort_index() -> None:
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=uuid4(), title="t")
    job = make_job(trace_id="t1", params={"conversation_id": "conv-1", "prompt": "画一只猫"})
    db = make_db(messages=[], session=session, max_sort=6)

    appended = await sync.sync_job_result_to_chat_messages(db, job)

    assert appended == 1
    new_msg = db.add.call_args.args[0]
    assert new_msg.session_id == "conv-1"
    assert new_msg.role == "assistant"
    assert new_msg.sort_index == 7
    assert new_msg.content == "已根据「画一只猫」生成完成"
    assert new_msg.trace_id == "t1"
    assert new_msg.artifacts[0]["job_id"] == str(job.id)
    assert new_msg.steps[0]["type"] == "generative_job"
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_orphan_job_without_prompt_uses_generic_content() -> None:
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=uuid4(), title="t")
    db = make_db(messages=[], session=session, max_sort=None)

    await sync.sync_job_result_to_chat_messages(db, make_job(params={"conversation_id": "conv-1"}))

    new_msg = db.add.call_args.args[0]
    assert new_msg.content == "已生成完成"
    assert new_msg.sort_index == 0


@pytest.mark.asyncio
async def test_orphan_job_truncates_long_prompt() -> None:
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=uuid4(), title="t")
    db = make_db(messages=[], session=session, max_sort=0)

    await sync.sync_job_result_to_chat_messages(db, make_job(params={"conversation_id": "conv-1", "prompt": "长" * 200}))

    new_msg = db.add.call_args.args[0]
    assert new_msg.content == f"已根据「{'长' * 80}」生成完成"


@pytest.mark.asyncio
async def test_orphan_job_prefers_agent_id_from_params() -> None:
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=uuid4(), title="t")
    agent_id = uuid4()
    db = make_db(messages=[], session=session, max_sort=0)

    await sync.sync_job_result_to_chat_messages(db, make_job(params={"conversation_id": "conv-1", "agent_id": str(agent_id)}))

    assert db.add.call_args.args[0].agent_id == agent_id


@pytest.mark.asyncio
async def test_orphan_job_invalid_agent_id_falls_back_to_session_agent() -> None:
    session_agent = uuid4()
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=session_agent, title="t")
    db = make_db(messages=[], session=session, max_sort=0)

    await sync.sync_job_result_to_chat_messages(db, make_job(params={"conversation_id": "conv-1", "agent_id": "not-a-uuid"}))

    assert db.add.call_args.args[0].agent_id == session_agent


@pytest.mark.asyncio
async def test_orphan_job_uses_source_ref_when_params_lack_agent() -> None:
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=uuid4(), title="t")
    source_agent = uuid4()
    db = make_db(messages=[], session=session, max_sort=0)

    await sync.sync_job_result_to_chat_messages(
        db,
        make_job(params={"conversation_id": "conv-1"}, source_ref_type="agent", source_ref_id=source_agent),
    )

    assert db.add.call_args.args[0].agent_id == source_agent


@pytest.mark.asyncio
async def test_orphan_append_only_for_success() -> None:
    session = AgentChatSession(id="conv-1", tenant_id=TENANT, agent_id=uuid4(), title="t")
    db = make_db(messages=[], session=session)

    appended = await sync.sync_job_result_to_chat_messages(db, make_job(status=GenerativeJobStatus.FAILED, params={"conversation_id": "conv-1"}))

    assert appended == 0
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_orphan_append_skips_missing_or_foreign_session() -> None:
    job = make_job(params={"conversation_id": "conv-1"})

    assert await sync.sync_job_result_to_chat_messages(make_db(session=None), job) == 0

    foreign = AgentChatSession(id="conv-1", tenant_id=uuid4(), agent_id=uuid4(), title="t")
    db = make_db(session=foreign)
    assert await sync.sync_job_result_to_chat_messages(db, job) == 0
    db.add.assert_not_called()


# ── 读取时校正 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hydrate_skips_terminal_artifacts_without_querying() -> None:
    msgs = [
        make_message(artifacts=[{"job_id": str(uuid4()), "status": "success", "attachment_id": "a1"}]),
        make_message(artifacts=[{"job_id": str(uuid4()), "status": "failed"}]),
    ]
    db = make_db()

    assert await sync.hydrate_chat_messages_artifacts(db, msgs) is False
    db.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_hydrate_ignores_non_uuid_job_ids() -> None:
    db = make_db()

    changed = await sync.hydrate_chat_messages_artifacts(db, [make_message(artifacts=[{"job_id": "legacy", "status": "pending"}])])

    assert changed is False
    db.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_hydrate_keeps_artifacts_for_running_jobs() -> None:
    jid = uuid4()
    msg = make_message(artifacts=[{"job_id": str(jid), "status": "pending"}])
    db = make_db(messages=[make_job(id=jid, status=GenerativeJobStatus.RUNNING)])

    assert await sync.hydrate_chat_messages_artifacts(db, [msg]) is False
    assert msg.artifacts == [{"job_id": str(jid), "status": "pending"}]


@pytest.mark.asyncio
async def test_hydrate_keeps_artifact_when_job_row_missing() -> None:
    jid = uuid4()
    msg = make_message(artifacts=[{"job_id": str(jid), "status": "running"}])
    db = make_db(messages=[])

    assert await sync.hydrate_chat_messages_artifacts(db, [msg]) is False
    assert msg.artifacts == [{"job_id": str(jid), "status": "running"}]


@pytest.mark.asyncio
async def test_hydrate_replaces_terminal_job_and_collapses_duplicates() -> None:
    jid = uuid4()
    other_id = uuid4()
    msg = make_message(
        artifacts=[
            {"job_id": str(jid), "status": "running"},
            {"job_id": str(jid), "status": "running"},
            {"job_id": str(other_id), "status": "success", "attachment_id": "keep"},
        ]
    )
    db = make_db(messages=[make_job(id=jid, status=GenerativeJobStatus.SUCCESS, result={"attachment_id": "a1"})])

    changed = await sync.hydrate_chat_messages_artifacts(db, [msg])

    assert changed is True
    assert [a["job_id"] for a in msg.artifacts] == [str(jid), str(other_id)]
    assert msg.artifacts[0]["attachment_id"] == "a1"
    assert msg.artifacts[1]["attachment_id"] == "keep"
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_hydrate_ignores_malformed_artifacts() -> None:
    """非 dict 项、缺 job_id 项都要跳过；整条消息没有可用 artifact 时不触发查询。"""
    msg = make_message(artifacts=["not-a-dict", {"status": "pending"}, {"job_id": None}])
    db = make_db()

    assert await sync.hydrate_chat_messages_artifacts(db, [msg]) is False
    db.scalars.assert_not_awaited()
    assert msg.artifacts == ["not-a-dict", {"status": "pending"}, {"job_id": None}]


@pytest.mark.asyncio
async def test_hydrate_skips_message_without_artifacts() -> None:
    jid = uuid4()
    with_art = make_message(artifacts=[{"job_id": str(jid), "status": "pending"}])
    without_art = make_message(artifacts=[])
    db = make_db(messages=[make_job(id=jid, status=GenerativeJobStatus.FAILED)])

    assert await sync.hydrate_chat_messages_artifacts(db, [with_art, without_art]) is True
    assert without_art.artifacts == []


@pytest.mark.asyncio
async def test_hydrate_queries_each_job_id_once_across_messages() -> None:
    jid = uuid4()
    msgs = [make_message(artifacts=[{"job_id": str(jid), "status": "pending"}]) for _ in range(2)]
    db = make_db(messages=[make_job(id=jid, status=GenerativeJobStatus.FAILED)])

    await sync.hydrate_chat_messages_artifacts(db, msgs)

    stmt = db.scalars.await_args.args[0]
    params = stmt.compile().params
    flat: list = []
    for value in params.values():
        flat.extend(value if isinstance(value, (list, tuple, set)) else [value])
    # job_id 只出现一次（跨消息去重）；租户过滤参数也一并存在，避免把别家任务渲染进来。
    assert [v for v in flat if v == jid] == [jid]
    assert TENANT in flat
