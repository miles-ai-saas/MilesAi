"""知识库检索审计写入（``kb/services/search_log.py``）边界测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_core.models.kb.search_log import KbSearchLog
from miles_portal.tenant.kb.services.search_log import write_kb_search_log


def _db():
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_write_keeps_query_at_max_length_boundary():
    db = _db()
    query = "a" * 2000

    await write_kb_search_log(
        db,
        tenant_id=uuid4(),
        query=query,
        top_k=5,
        hit_count=2,
        latency_ms=12,
    )

    row = db.add.call_args.args[0]
    assert isinstance(row, KbSearchLog)
    assert row.query == query
    assert row.retrieval_mode == "vector"
    assert row.source == "api"
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_truncates_oversized_query_and_passes_all_fields():
    db = _db()
    tenant_id, kb_id, user_id, agent_id = uuid4(), uuid4(), uuid4(), uuid4()

    await write_kb_search_log(
        db,
        tenant_id=tenant_id,
        query="b" * 2500,
        top_k=8,
        hit_count=3,
        latency_ms=99,
        source="agent",
        kb_id=kb_id,
        kb_ids=[str(kb_id)],
        actor_user_id=user_id,
        agent_id=agent_id,
        request_id="req-1",
        retrieval_mode="hybrid+rerank",
    )

    row = db.add.call_args.args[0]
    assert row.query == "b" * 2000
    assert row.tenant_id == tenant_id
    assert row.kb_id == kb_id
    assert row.kb_ids == [str(kb_id)]
    assert row.top_k == 8
    assert row.hit_count == 3
    assert row.latency_ms == 99
    assert row.source == "agent"
    assert row.actor_user_id == user_id
    assert row.agent_id == agent_id
    assert row.request_id == "req-1"
    assert row.retrieval_mode == "hybrid+rerank"
    db.flush.assert_awaited_once()
