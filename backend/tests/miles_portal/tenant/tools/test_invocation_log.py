"""工具调用审计写入（``tools/invocation_log.py``）测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_core.models.tool.models import ToolInvocationLog
from miles_portal.tenant.tools.invocation_log import write_tool_invocation_log


@pytest.mark.asyncio
async def test_write_tool_invocation_log_minimal_defaults():
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    tenant_id = uuid4()

    await write_tool_invocation_log(
        db,
        tenant_id=tenant_id,
        tool_slug="calc",
        source="api",
        status="ok",
        params={"x": 1},
    )

    row = db.add.call_args.args[0]
    assert isinstance(row, ToolInvocationLog)
    assert row.tenant_id == tenant_id
    assert row.tool_slug == "calc"
    assert row.source == "api"
    assert row.status == "ok"
    assert row.params == {"x": 1}
    assert row.latency_ms == 0
    assert row.invoke_source == "api"
    assert row.tool_id is None
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_tool_invocation_log_passes_all_optional_fields():
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    tenant_id, tool_id, user_id, agent_id = uuid4(), uuid4(), uuid4(), uuid4()

    await write_tool_invocation_log(
        db,
        tenant_id=tenant_id,
        tool_slug="search",
        source="agent",
        status="error",
        params={"q": "hi"},
        latency_ms=42,
        tool_id=tool_id,
        output={"n": 3},
        error_message="timeout",
        actor_user_id=user_id,
        agent_id=agent_id,
        invoke_source="workflow",
        trace_id="trace-1",
    )

    row = db.add.call_args.args[0]
    assert row.tool_id == tool_id
    assert row.output == {"n": 3}
    assert row.error_message == "timeout"
    assert row.latency_ms == 42
    assert row.actor_user_id == user_id
    assert row.agent_id == agent_id
    assert row.invoke_source == "workflow"
    assert row.trace_id == "trace-1"
    db.flush.assert_awaited_once()
