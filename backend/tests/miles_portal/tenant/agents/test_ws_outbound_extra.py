"""``agents/ws`` 模块补充测试（outbound / redis_snapshot / job_watch 外围）。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_portal.tenant.agents.ws import job_watch, outbound, redis_snapshot
from miles_portal.tenant.agents.ws import protocol as proto
from miles_portal.tenant.agents.ws.event_buffer import SessionEventBuffer
from miles_portal.tenant.agents.ws.outbound import WsOutbound
from miles_portal.tenant.agents.ws.redis_snapshot import load_events, persist_event
from tests.conftest import make_tenant_ctx

# ── outbound ─────────────────────────────────────────────────


class _Ws:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    async def send_json(self, data: dict) -> None:
        if self.fail:
            raise RuntimeError("closed")
        self.sent.append(data)


@pytest.mark.asyncio
async def test_outbound_send_record_false_skips_buffer_and_redis(monkeypatch):
    persisted = AsyncMock()
    monkeypatch.setattr(outbound, "persist_event", persisted)
    ws = _Ws()
    buf = SessionEventBuffer(max_size=8)
    out = WsOutbound(ws, buf, session_key="sk")

    env = await out.send(proto.CHAT_DELTA, {"text": "a"}, record=False)

    assert list(buf.events) == []
    persisted.assert_not_awaited()
    assert ws.sent == [env]
    assert out.alive is True


@pytest.mark.asyncio
async def test_outbound_send_dead_returns_envelope_without_sending(monkeypatch):
    monkeypatch.setattr(outbound, "persist_event", AsyncMock())
    ws = _Ws()
    out = WsOutbound(ws, SessionEventBuffer(max_size=8), session_key="sk")
    out.alive = False

    env = await out.send(proto.CHAT_DELTA, {"text": "a"})

    assert ws.sent == []
    assert env["type"] == proto.CHAT_DELTA


@pytest.mark.asyncio
async def test_outbound_send_failure_marks_dead_and_stops_future_sends(monkeypatch):
    monkeypatch.setattr(outbound, "persist_event", AsyncMock())
    ws = _Ws(fail=True)
    out = WsOutbound(ws, SessionEventBuffer(max_size=8), session_key="sk")

    first = await out.send(proto.CHAT_DELTA, {"text": "a"})
    second = await out.send(proto.CHAT_DONE, {"answer": "b"})

    assert out.alive is False
    assert first["type"] == proto.CHAT_DELTA
    assert second["type"] == proto.CHAT_DONE
    assert len(ws.sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_recorded_and_failure_paths():
    ws = _Ws()
    out = WsOutbound(ws, SessionEventBuffer(max_size=8), session_key="sk")
    env = proto.envelope(proto.CHAT_DELTA, {"text": "x"})

    await out.send_recorded(env)
    assert ws.sent == [env]

    out.alive = False
    await out.send_recorded(env)
    assert len(ws.sent) == 1

    failing = WsOutbound(_Ws(fail=True), SessionEventBuffer(max_size=8), session_key="sk")
    await failing.send_recorded(env)
    assert failing.alive is False


def test_outbound_context_var_set_get_reset():
    assert outbound.get_outbound() is None
    fake = object()
    token = outbound.set_outbound(fake)  # type: ignore[arg-type]
    assert outbound.get_outbound() is fake
    outbound.reset_outbound(token)
    assert outbound.get_outbound() is None


# ── redis_snapshot ───────────────────────────────────────────


def test_redis_snapshot_limits_clamp_and_enabled_flag(monkeypatch):
    monkeypatch.setattr(
        redis_snapshot,
        "get_settings",
        lambda: SimpleNamespace(
            agent_chat_ws_event_buffer_size=1,
            agent_chat_ws_event_buffer_ttl_sec=5,
            agent_chat_ws_redis_snapshot_enabled=True,
        ),
    )
    assert redis_snapshot._limits() == (8, 30)
    assert redis_snapshot.redis_snapshot_enabled() is True


@pytest.mark.asyncio
async def test_persist_event_skips_blank_key_and_swallows_errors(monkeypatch):
    monkeypatch.setattr(
        redis_snapshot,
        "get_settings",
        lambda: SimpleNamespace(
            agent_chat_ws_event_buffer_size=8,
            agent_chat_ws_event_buffer_ttl_sec=60,
            agent_chat_ws_redis_snapshot_enabled=True,
        ),
    )
    pipe = MagicMock()
    pipe.execute = AsyncMock(side_effect=RuntimeError("redis down"))
    redis = MagicMock()
    redis.pipeline.return_value = pipe

    with patch("miles_core.infra.redis.get_redis", return_value=redis):
        await persist_event("", {"id": "1"})
        pipe.execute.assert_not_awaited()
        await persist_event("sk", {"id": "1"})  # 不抛出


@pytest.mark.asyncio
async def test_load_events_disabled_blank_and_error_paths(monkeypatch):
    monkeypatch.setattr(
        redis_snapshot,
        "get_settings",
        lambda: SimpleNamespace(agent_chat_ws_redis_snapshot_enabled=False),
    )
    assert await load_events("sk") == []

    monkeypatch.setattr(
        redis_snapshot,
        "get_settings",
        lambda: SimpleNamespace(agent_chat_ws_redis_snapshot_enabled=True),
    )
    assert await load_events("") == []

    redis = MagicMock()
    redis.lrange = AsyncMock(
        return_value=[
            json.dumps({"id": "e1", "payload": {"text": "ok"}}),
            "{corrupt",
            json.dumps(["not", "dict"]),
            json.dumps({"no_id": True}),
            "123",
        ]
    )
    with patch("miles_core.infra.redis.get_redis", return_value=redis):
        items = await load_events("sk")
    assert items == [{"id": "e1", "payload": {"text": "ok"}}]

    redis.lrange = AsyncMock(side_effect=RuntimeError("down"))
    with patch("miles_core.infra.redis.get_redis", return_value=redis):
        assert await load_events("sk") == []


# ── job_watch 外围 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_spawn_job_watchers_registers_and_discards_tasks(monkeypatch):
    watched: list = []

    async def fake_watch(ws, ctx, job_id):  # noqa: ANN001
        watched.append(job_id)

    monkeypatch.setattr(job_watch, "watch_generative_job", fake_watch)
    tasks: set[asyncio.Task] = set()
    job_ids = [uuid4(), uuid4()]

    job_watch.spawn_job_watchers(MagicMock(), make_tenant_ctx(), job_ids, tasks)
    assert len(tasks) == 2

    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert sorted(str(x) for x in watched) == sorted(str(x) for x in job_ids)
    assert tasks == set()


@pytest.mark.asyncio
async def test_cancel_generative_job_ws_returns_view(monkeypatch):
    job = SimpleNamespace(id=uuid4())

    class _FakeSvc:
        def __init__(self, db, ctx) -> None:  # noqa: ANN001
            pass

        async def cancel_job(self, job_id):  # noqa: ANN001
            assert job_id == job.id
            return job

    class _FakeOut:
        @staticmethod
        def model_validate(obj):  # noqa: ANN001
            assert obj is job
            return "job-out"

    monkeypatch.setattr(job_watch, "GenerativeJobService", _FakeSvc)
    monkeypatch.setattr(job_watch, "GenerativeJobOut", _FakeOut)

    result = await job_watch.cancel_generative_job_ws(AsyncMock(), make_tenant_ctx(), job.id)

    assert result == "job-out"
