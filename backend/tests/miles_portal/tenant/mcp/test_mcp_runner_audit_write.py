"""Runner 审计写入：args 只落摘要、错误串截断、脚本审计不记 service_id。"""

from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_exec.mcp.spec import RunSpec
from miles_portal.tenant.mcp.runner import audit as mod

TENANT = uuid4()


def _spec(**kw) -> RunSpec:
    defaults = {
        "tenant_id": TENANT,
        "service_id": uuid4(),
        "actor_user_id": uuid4(),
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "/data"],
        "purpose": "mcp_sync",
    }
    return RunSpec(**{**defaults, **kw})


def _db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    return db


def test_args_digest_is_deterministic_and_order_sensitive() -> None:
    # 同一个 argv 必须得到同一个摘要（审计可比对），顺序不同则是不同命令
    assert mod._args_digest(["a", "b"]) == mod._args_digest(["a", "b"])
    assert mod._args_digest(["b", "a"]) != mod._args_digest(["a", "b"])


def test_args_digest_does_not_leak_plaintext() -> None:
    digest = mod._args_digest(["--token", "s3cret"])

    assert "s3cret" not in digest
    assert len(digest) == 32


def test_args_digest_distinguishes_args() -> None:
    assert mod._args_digest(["/data"]) != mod._args_digest(["/etc"])


@pytest.mark.asyncio
async def test_write_mcp_runner_session_persists_digest_only() -> None:
    db = _db()
    spec = _spec()

    await mod.write_mcp_runner_session(db, spec=spec, status="success", duration_ms=120, exit_code=0)

    row = db.add.call_args.args[0]
    assert row.tenant_id == TENANT
    assert row.service_id == spec.service_id
    assert row.actor_user_id == spec.actor_user_id
    assert row.purpose == "mcp_sync"
    assert row.command == "npx"
    assert row.args_digest == mod._args_digest(spec.args)
    assert row.status == "success"
    assert row.duration_ms == 120
    assert row.error_message is None
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_mcp_runner_session_truncates_error_message() -> None:
    db = _db()

    await mod.write_mcp_runner_session(
        db,
        spec=_spec(),
        status="error",
        duration_ms=1,
        error_message="x" * 5000,
        tool_name="read_file",
    )

    row = db.add.call_args.args[0]
    assert len(row.error_message) == 2000
    assert row.tool_name == "read_file"


@pytest.mark.asyncio
async def test_write_mcp_runner_session_blank_error_becomes_none() -> None:
    db = _db()

    await mod.write_mcp_runner_session(db, spec=_spec(), status="success", duration_ms=1, error_message="")

    assert db.add.call_args.args[0].error_message is None


@pytest.mark.asyncio
async def test_write_script_runner_session_has_no_service_id() -> None:
    db = _db()
    actor = uuid4()

    await mod.write_script_runner_session(
        db,
        tenant_id=TENANT,
        actor_user_id=actor,
        source="print(1)",
        status="success",
        duration_ms=7,
    )

    row = db.add.call_args.args[0]
    assert row.service_id is None
    assert row.purpose == "script_exec"
    assert row.command == "python3"
    assert row.actor_user_id == actor
    assert row.args_digest == hashlib.sha256(b"print(1)").hexdigest()[:32]
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_script_runner_session_digests_source() -> None:
    db = _db()

    await mod.write_script_runner_session(
        db,
        tenant_id=TENANT,
        actor_user_id=None,
        source="print(1)",
        status="error",
        duration_ms=7,
        error_message="boom",
        tool_name="my_tool",
    )

    row = db.add.call_args.args[0]
    assert row.args_digest == hashlib.sha256(b"print(1)").hexdigest()[:32]
    assert "print" not in row.args_digest
    assert row.error_message == "boom"
    assert row.tool_name == "my_tool"
    assert row.exit_code is None


@pytest.mark.asyncio
async def test_write_script_runner_session_handles_missing_source() -> None:
    db = _db()

    await mod.write_script_runner_session(
        db,
        tenant_id=TENANT,
        actor_user_id=None,
        source=None,  # type: ignore[arg-type]
        status="success",
        duration_ms=1,
    )

    # 源码缺失时按空串摘要，不能让 None 走到 .encode()
    assert db.add.call_args.args[0].args_digest == hashlib.sha256(b"").hexdigest()[:32]


@pytest.mark.asyncio
async def test_record_runner_session_rejects_injected_kwargs() -> None:
    with pytest.raises(TypeError, match="status"):
        async with mod.record_runner_session(
            mod.write_script_runner_session,
            _db(),
            tenant_id=TENANT,
            actor_user_id=None,
            source="x",
            status="success",
        ):
            pass


def test_elapsed_ms_is_monotonic_derived() -> None:
    assert mod._elapsed_ms(1000.0) >= 0
