"""工具装配与公共错误构造的护栏。

- ``load_custom_tool_specs`` 过滤停用/软删工具，``tool_type`` 既可能是枚举也可能是字符串；
- ``assemble_agent_tools`` 必须同时装上自定义与 MCP 工具；
- ``code_exec`` 的沙箱上限与失败脱敏；
- ``outbound_error`` 的异常分类。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from miles_common.exceptions import AppError
from miles_core.models.tool.models import ToolType
from miles_portal.tenant.tools import errors as errors_mod
from miles_portal.tenant.tools.handlers import code_exec as code_exec_mod
from miles_portal.tenant.tools.services import agent_tool_assembly as assemble_mod

# --------------------------------------------------------------------------- #
# agent_tool_assembly
# --------------------------------------------------------------------------- #


def test_load_custom_specs_maps_rows() -> None:
    import asyncio

    rows = [
        SimpleNamespace(
            slug="a",
            name="A",
            description=None,
            tool_type=ToolType.HTTP,
            parameters=[{"name": "q"}],
        ),
        SimpleNamespace(slug="b", name="B", description="d", tool_type="script", parameters=None),
    ]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: rows)))

    specs = asyncio.run(assemble_mod.load_custom_tool_specs(db, SimpleNamespace(tenant_id=uuid4(), is_superuser=False)))

    assert [s.slug for s in specs] == ["a", "b"]
    assert specs[0].tool_type == ToolType.HTTP.value
    assert specs[1].tool_type == "script", "非枚举 tool_type 原样转字符串"
    assert specs[1].parameters == []


def test_assemble_includes_custom_and_mcp(monkeypatch) -> None:  # noqa: ANN001
    import asyncio

    from miles_portal.tenant.tools.services import mcp_tools as mcp_tools_mod

    custom = [SimpleNamespace(slug="c")]
    mcp_specs = [SimpleNamespace(slug="m")]
    seen: dict = {}

    async def fake_load(db, ctx):  # noqa: ANN001, ANN202
        return custom

    async def fake_mcp(db, ctx, cfg):  # noqa: ANN001, ANN202
        seen["cfg"] = cfg
        return mcp_specs

    def fake_build(cfg, specs, mcp):  # noqa: ANN001, ANN202
        seen.update(cfg=cfg, specs=specs, mcp=mcp)
        return ["tool"]

    monkeypatch.setattr(assemble_mod, "load_custom_tool_specs", fake_load)
    monkeypatch.setattr(mcp_tools_mod, "load_mcp_tool_specs", fake_mcp)
    monkeypatch.setattr(assemble_mod, "build_platform_tools", fake_build)

    cfg = {"mcp_service_ids": ["x"]}
    out = asyncio.run(assemble_mod.assemble_agent_tools(AsyncMock(), SimpleNamespace(tenant_id=uuid4()), cfg))

    assert out == ["tool"]
    assert seen["specs"] is custom
    assert seen["mcp"] is mcp_specs
    assert seen["cfg"] is cfg


# --------------------------------------------------------------------------- #
# code_exec
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_execute_code_requires_code() -> None:
    with pytest.raises(Exception, match="需要 code"):
        await code_exec_mod.execute_code("   ")


@pytest.mark.asyncio
async def test_execute_code_timeout_is_reported(monkeypatch) -> None:  # noqa: ANN001
    async def fake_run(source, *, params, max_runtime_sec, max_memory_mb):  # noqa: ANN001, ANN202
        raise TimeoutError

    monkeypatch.setattr(code_exec_mod, "run_python_script", fake_run)

    out = await code_exec_mod.execute_code("print(1)", timeout_sec=7)

    assert out["exit_code"] == -1
    assert "7s" in out["stderr"]


@pytest.mark.asyncio
async def test_execute_code_failure_is_sanitized(monkeypatch) -> None:  # noqa: ANN001
    """沙箱异常原文含 Runner 地址，不能回填进对话（模型会复述）。"""

    async def fake_run(source, *, params, max_runtime_sec, max_memory_mb):  # noqa: ANN001, ANN202
        raise RuntimeError("runner unavailable at http://10.1.2.3:8088")

    monkeypatch.setattr(code_exec_mod, "run_python_script", fake_run)

    out = await code_exec_mod.execute_code("print(1)")

    assert out["exit_code"] == -1
    assert "10.1.2.3" not in out["stderr"]
    assert "RuntimeError" in out["stderr"]


@pytest.mark.asyncio
async def test_execute_code_clamps_limits(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake_run(source, *, params, max_runtime_sec, max_memory_mb):  # noqa: ANN001, ANN202
        seen.update(runtime=max_runtime_sec, memory=max_memory_mb)
        return SimpleNamespace(exit_code=0, stdout="ok", stderr="")

    monkeypatch.setattr(code_exec_mod, "run_python_script", fake_run)

    await code_exec_mod.execute_code("x", timeout_sec=0, max_memory_mb=1)
    assert seen == {"runtime": code_exec_mod.MIN_TIMEOUT_SEC, "memory": code_exec_mod.MIN_MEMORY_MB}

    await code_exec_mod.execute_code("x", timeout_sec=9999, max_memory_mb=99999)
    assert seen == {"runtime": code_exec_mod.MAX_TIMEOUT_SEC, "memory": code_exec_mod.MAX_MEMORY_MB}


@pytest.mark.asyncio
async def test_execute_code_truncates_output(monkeypatch) -> None:  # noqa: ANN001
    async def fake_run(source, *, params, max_runtime_sec, max_memory_mb):  # noqa: ANN001, ANN202
        return SimpleNamespace(exit_code=0, stdout="x" * 9000, stderr="y" * 3000)

    monkeypatch.setattr(code_exec_mod, "run_python_script", fake_run)

    out = await code_exec_mod.execute_code("x")

    assert len(out["stdout"]) == code_exec_mod.MAX_STDOUT_CHARS
    assert len(out["stderr"]) == code_exec_mod.MAX_STDERR_CHARS


@pytest.mark.asyncio
async def test_execute_code_wraps_into_run_function(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake_run(source, *, params, max_runtime_sec, max_memory_mb):  # noqa: ANN001, ANN202
        seen["source"] = source
        return SimpleNamespace(exit_code=0, stdout="", stderr=None)

    monkeypatch.setattr(code_exec_mod, "run_python_script", fake_run)

    out = await code_exec_mod.execute_code("a = 1\nprint(a)")

    assert seen["source"].startswith("\ndef run(params):\n    a = 1\n    print(a)")
    assert out["stdout"] == ""
    assert out["stderr"] == ""


# --------------------------------------------------------------------------- #
# outbound_error
# --------------------------------------------------------------------------- #


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.example.com/x")
    return httpx.HTTPStatusError("bad", request=request, response=httpx.Response(code, request=request))


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (httpx.ReadTimeout("slow"), "请求超时"),
        (httpx.ConnectError("no route"), "连接失败"),
        (_status_error(503), "上游返回 HTTP 503"),
        (RuntimeError("boom"), "请求失败"),
    ],
)
def test_outbound_error_classifies_and_masks(exc: Exception, reason: str) -> None:
    error = errors_mod.outbound_error("HTTP 工具", exc)

    assert isinstance(error, AppError)
    assert error.status_code == errors_mod.TOOL_UPSTREAM_STATUS
    assert reason in error.message
    assert "boom" not in error.message and "no route" not in error.message
