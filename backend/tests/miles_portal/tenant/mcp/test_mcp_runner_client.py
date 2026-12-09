"""MCP Runner 客户端与 RunSpec 构造。

Runner 是独立服务，API 侧对它的每个失败形态（未配 token、连不上、超时、401、
非 JSON、``ok=false``）都要翻译成 4xx；漏一个就会把基础设施问题变成 500。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.mcp.models import McpService, McpStatus
from miles_core.tenant import TenantContext
from miles_exec.mcp.constants import McpTransport
from miles_exec.mcp.spec import NetworkMode, RunSpec
from miles_portal.tenant.mcp.runner import client as client_mod
from miles_portal.tenant.mcp.runner.client import RunnerClient
from miles_portal.tenant.mcp.runner.spec_build import build_run_spec

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Response:
    def __init__(self, *, status_code: int = 200, json_data=None, text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        return self._json


class _Client:
    def __init__(self, outcome, timeout=None) -> None:
        self._outcome = outcome
        self.timeout = timeout
        self.posts: list[dict] = []

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url, json=None, headers=None):  # noqa: A002
        self.posts.append({"url": url, "json": json, "headers": headers})
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_service(**kw) -> McpService:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "fs",
        "endpoint_url": "stdio://fs",
        "transport": McpTransport.STDIO.value,
        "description": None,
        "connection_config": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]},
        "sync_error": None,
        "tools_cache": [],
        "last_sync_at": None,
        "status": McpStatus.INACTIVE,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return McpService(**{**defaults, **kw})


BASE_SPEC = RunSpec(
    tenant_id=TENANT,
    service_id=uuid4(),
    actor_user_id=uuid4(),
    command="npx",
    args=["-y", "pkg"],
    max_runtime_sec=30,
)


@pytest.fixture
def runner(monkeypatch) -> SimpleNamespace:
    settings = SimpleNamespace(
        mcp_runner_url="http://runner:8080/",
        mcp_runner_token="secret",
    )
    monkeypatch.setattr(client_mod, "get_settings", lambda: settings)
    return SimpleNamespace(client=RunnerClient(), settings=settings)


def _patch_http(monkeypatch, outcome) -> _Client:
    client = _Client(outcome)

    def _factory(**kw):  # noqa: ANN003, ANN202
        client.timeout = kw.get("timeout")
        return client

    monkeypatch.setattr(client_mod.httpx, "AsyncClient", _factory)
    return client


# ── 认证与地址 ─────────────────────────────────────────────────


def test_headers_require_token(runner) -> None:
    runner.settings.mcp_runner_token = ""

    with pytest.raises(BadRequestError, match="未配置 token"):
        runner.client._headers()


def test_headers_carry_token(runner) -> None:
    assert runner.client._headers()["X-Runner-Token"] == "secret"


def test_base_url_strips_trailing_slash(runner) -> None:
    assert runner.client._base_url() == "http://runner:8080"


# ── list_tools ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_tools_returns_tools(runner, monkeypatch) -> None:
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True, "tools": [{"name": "read"}]}))

    tools = await runner.client.list_tools(BASE_SPEC, {"headers": {"X": "1"}})

    assert tools == [{"name": "read"}]
    assert http.posts[0]["url"] == "http://runner:8080/runner/v1/sessions/mcp/list-tools"
    assert http.posts[0]["json"]["connection_config"] == {"headers": {"X": "1"}}


@pytest.mark.asyncio
async def test_list_tools_defaults_missing_tools_to_empty(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data={"ok": True}))

    assert await runner.client.list_tools(BASE_SPEC, None) == []


@pytest.mark.asyncio
async def test_list_tools_error_envelope_becomes_400(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data={"ok": False, "error_code": "E_NPX", "message": "包不在白名单"}))

    with pytest.raises(BadRequestError, match=r"\[E_NPX\] 包不在白名单"):
        await runner.client.list_tools(BASE_SPEC, None)


# ── call_tool ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_call_tool_returns_dict_output(runner, monkeypatch) -> None:
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True, "output": {"text": "内容"}}))

    out = await runner.client.call_tool(BASE_SPEC, "read_file", {"path": "/a"}, None)

    assert out == {"text": "内容"}
    sent = http.posts[0]["json"]
    assert sent["tool_name"] == "read_file"
    assert sent["arguments"] == {"path": "/a"}


@pytest.mark.asyncio
async def test_call_tool_wraps_scalar_output(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data={"ok": True, "output": "纯文本"}))

    assert await runner.client.call_tool(BASE_SPEC, "read_file", {}, None) == {"raw": "纯文本"}


@pytest.mark.asyncio
async def test_call_tool_defaults_empty_arguments(runner, monkeypatch) -> None:
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True, "output": {}}))

    await runner.client.call_tool(BASE_SPEC, "ping", None, None)

    assert http.posts[0]["json"]["arguments"] == {}


@pytest.mark.asyncio
async def test_call_tool_error_envelope_becomes_400(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data={"ok": False}))

    with pytest.raises(BadRequestError, match=r"\[RUNNER_ERROR\] Runner 执行失败"):
        await runner.client.call_tool(BASE_SPEC, "ping", {}, None)


# ── exec_script ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_exec_script_serializes_ids_and_wraps_output(runner, monkeypatch) -> None:
    tool_id = uuid4()
    actor = uuid4()
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True, "output": "done"}))

    out = await runner.client.exec_script(
        tenant_id=TENANT,
        source="print(1)",
        params={"a": 1},
        tool_id=tool_id,
        actor_user_id=actor,
    )

    assert out == {"result": "done"}
    payload = http.posts[0]["json"]
    assert payload["tenant_id"] == str(TENANT)
    assert payload["tool_id"] == str(tool_id)
    assert payload["actor_user_id"] == str(actor)
    assert payload["params"] == {"a": 1}


@pytest.mark.asyncio
async def test_exec_script_omits_null_ids(runner, monkeypatch) -> None:
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True, "output": {}}))

    await runner.client.exec_script(tenant_id=TENANT, source="x", params=None)

    payload = http.posts[0]["json"]
    assert payload["tool_id"] is None
    assert payload["actor_user_id"] is None
    assert payload["params"] == {}


@pytest.mark.asyncio
async def test_exec_script_error_envelope_becomes_400(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data={"ok": False, "message": "脚本超时"}))

    with pytest.raises(BadRequestError, match="脚本超时"):
        await runner.client.exec_script(tenant_id=TENANT, source="x", params={})


# ── _post 失败翻译 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_post_connect_error_message(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, httpx.ConnectError("refused"))

    with pytest.raises(BadRequestError, match="无法连接 MCP Runner"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_timeout_message(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, httpx.ReadTimeout("slow"))

    with pytest.raises(BadRequestError, match="请求超时"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_401_is_auth_error(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(status_code=401, text="unauthorized"))

    with pytest.raises(BadRequestError, match="认证失败"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_error_status_includes_body(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(status_code=502, text="bad gateway"))

    with pytest.raises(BadRequestError, match=r"502|bad gateway"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_error_status_without_body(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(status_code=503, text=""))

    with pytest.raises(BadRequestError, match="503"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_non_json_response_becomes_400(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data=ValueError("not json"), text="<html>"))

    with pytest.raises(BadRequestError, match="不是有效 JSON"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_non_dict_response_becomes_400(runner, monkeypatch) -> None:
    _patch_http(monkeypatch, _Response(json_data=[1, 2]))

    with pytest.raises(BadRequestError, match="格式无效"):
        await runner.client.list_tools(BASE_SPEC, None)


@pytest.mark.asyncio
async def test_post_timeout_follows_run_spec_budget(runner, monkeypatch) -> None:
    spec = BASE_SPEC.model_copy(update={"max_runtime_sec": 90})
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True}))

    await runner.client.list_tools(spec, None)

    # 比容器实际运行上限多留 15s 给传输
    assert http.timeout == 105.0


@pytest.mark.asyncio
async def test_post_timeout_defaults_for_script_payload(runner, monkeypatch) -> None:
    http = _patch_http(monkeypatch, _Response(json_data={"ok": True, "output": {}}))

    await runner.client.exec_script(tenant_id=TENANT, source="x", params={})

    assert http.timeout == 45.0


# ── RunSpec 构造 ───────────────────────────────────────────────


def test_build_run_spec_defaults() -> None:
    spec = build_run_spec(make_service(), make_ctx(), purpose="mcp_sync")

    assert spec.command == "npx"
    assert spec.args == ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
    assert spec.max_runtime_sec == 30
    assert spec.network_mode is NetworkMode.DENY
    assert spec.purpose == "mcp_sync"


def test_build_run_spec_splits_newline_args_and_allows_network() -> None:
    svc = make_service(
        connection_config={
            "command": "node",
            "args": "a.js\n\nb.js",
            "timeout_sec": 10,
            "network_mode": "ALLOW",
            "env": {"PORT": 8080},
        }
    )

    spec = build_run_spec(svc, make_ctx(), purpose="mcp_invoke")

    assert spec.args == ["a.js", "b.js"]
    assert spec.network_mode is NetworkMode.ALLOW
    assert spec.env == {"PORT": "8080"}
    assert spec.purpose == "mcp_invoke"


def test_build_run_spec_clamps_timeout() -> None:
    assert build_run_spec(make_service(connection_config={"command": "node", "timeout_sec": 0}), make_ctx(), purpose="mcp_sync").max_runtime_sec == 1
    assert build_run_spec(make_service(connection_config={"command": "node", "timeout_sec": 999}), make_ctx(), purpose="mcp_sync").max_runtime_sec == 120


def test_build_run_spec_missing_command_raises() -> None:
    with pytest.raises(BadRequestError, match="启动命令"):
        build_run_spec(make_service(connection_config={}), make_ctx(), purpose="mcp_sync")


def test_build_run_spec_maps_bad_timeout_to_400() -> None:
    svc = make_service(connection_config={"command": "node", "timeout_sec": "abc"})

    with pytest.raises(BadRequestError, match="timeout_sec"):
        build_run_spec(svc, make_ctx(), purpose="mcp_sync")


def test_build_run_spec_uses_service_and_actor_ids() -> None:
    svc = make_service()
    ctx = make_ctx()

    spec = build_run_spec(svc, ctx, purpose="mcp_sync")

    assert spec.tenant_id == TENANT
    assert spec.service_id == svc.id
    assert spec.actor_user_id == ctx.user_id


def test_build_run_spec_keeps_unrelated_settings_out() -> None:
    # cwd 在 MVP 不支持，构造侧不应顺手把它透传给 Runner
    svc = make_service(connection_config={"command": "node", "cwd": "/tmp"})

    assert build_run_spec(svc, make_ctx(), purpose="mcp_sync").cwd is None
