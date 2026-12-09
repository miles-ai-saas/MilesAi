"""MCP 协议客户端：超时/请求头归一化、降级链、tools/list 与 tools/call。

这里的降级链（Legacy SSE → Streamable HTTP → 简单 POST）是「自建 MCP 服务兼容」
的全部指望，分支写错的后果是：标准服务正常、非标准服务一律 400，或者反过来
把鉴权/协议错误吞掉降级成一次无意义的 POST，最终报出与真实原因无关的错误。
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from miles_common.exceptions import BadRequestError
from miles_exec.mcp.constants import McpTransport
from miles_portal.tenant.mcp import client as mod

ENDPOINT = "https://mcp.example.com/mcp"


class _Response:
    def __init__(self, *, status_code: int = 200, json_data=None, text: str = "", headers: dict | None = None) -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.headers = headers or {}

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        return self._json


class _Client:
    """替身 ``httpx.AsyncClient``：记录请求并按配置返回/抛错。"""

    def __init__(self, *, post=None, get=None, timeout: float | None = None) -> None:
        self._post = post
        self._get = get
        self.timeout = timeout
        self.posts: list[dict] = []
        self.gets: list[dict] = []

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url, json=None, headers=None):  # noqa: A002
        self.posts.append({"url": url, "json": json, "headers": headers})
        outcome = self._post(url, json, headers) if callable(self._post) else self._post
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def get(self, url, headers=None):
        self.gets.append({"url": url, "headers": headers})
        outcome = self._get(url, headers) if callable(self._get) else self._get
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _patch_client(monkeypatch, *, post=None, get=None) -> _Client:
    client = _Client(post=post, get=get)

    def _factory(**kw):  # noqa: ANN003, ANN202
        client.timeout = kw.get("timeout")
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    return client


# ── 超时与请求头 ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("cfg", "default", "expected"),
    [
        (None, 10.0, 10.0),
        ({}, 10.0, 10.0),
        ({"timeout_sec": None}, 10.0, 10.0),
        ({"timeout_sec": 0}, 10.0, 10.0),
        ({"timeout_sec": -5}, 10.0, 10.0),
        ({"timeout_sec": "30"}, 10.0, 10.0),
        ({"timeout_sec": True}, 10.0, 10.0),
        ({"timeout_sec": 5}, 10.0, 5.0),
        ({"timeout_sec": 5.5}, 10.0, 5.5),
        ({"timeout_sec": 600}, 10.0, 120.0),
    ],
)
def test_client_timeout(cfg, default, expected) -> None:
    assert mod._client_timeout(cfg, default) == expected


def test_request_headers_defaults() -> None:
    assert mod._request_headers(None) == {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def test_request_headers_merges_extra_and_skips_blank() -> None:
    headers = mod._request_headers({"headers": {"Authorization": "Bearer t", "": "x", "Skip": None}})

    assert headers["Authorization"] == "Bearer t"
    assert "Skip" not in headers
    assert "" not in headers


def test_request_headers_ignores_non_dict() -> None:
    assert mod._request_headers({"headers": ["Authorization: t"]})["Accept"] == "application/json"


# ── 简单 POST 降级 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_simple_post_returns_result(monkeypatch) -> None:
    client = _patch_client(monkeypatch, post=_Response(json_data={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}))

    out = await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {}, timeout=7)

    assert out == {"tools": []}
    assert client.posts[0]["json"] == {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    assert client.timeout == 7


@pytest.mark.asyncio
async def test_simple_post_uses_config_timeout(monkeypatch) -> None:
    client = _patch_client(monkeypatch, post=_Response(json_data={"result": 1}))

    await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {}, connection_config={"timeout_sec": 3})

    assert client.timeout == 3


@pytest.mark.asyncio
async def test_simple_post_maps_timeout_to_400(monkeypatch) -> None:
    _patch_client(monkeypatch, post=httpx.ConnectTimeout("slow"))

    with pytest.raises(BadRequestError, match=r"超时（60\.0s）"):
        await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_simple_post_maps_request_error_to_400(monkeypatch) -> None:
    _patch_client(monkeypatch, post=httpx.ConnectError("refused"))

    with pytest.raises(BadRequestError, match="连接失败"):
        await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_simple_post_includes_status_and_truncated_body(monkeypatch) -> None:
    _patch_client(monkeypatch, post=_Response(status_code=401, text="x" * 500))

    with pytest.raises(BadRequestError) as excinfo:
        await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {})

    assert "401" in excinfo.value.message
    # 错误体只截 200 字符，避免把整页 HTML 写进响应
    assert len(excinfo.value.message) < 250


@pytest.mark.asyncio
async def test_simple_post_rejects_non_json(monkeypatch) -> None:
    _patch_client(monkeypatch, post=_Response(json_data=ValueError("bad")))

    with pytest.raises(BadRequestError, match="有效 JSON"):
        await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_simple_post_surfaces_jsonrpc_error(monkeypatch) -> None:
    _patch_client(monkeypatch, post=_Response(json_data={"error": {"message": "boom", "code": -32601}}))

    with pytest.raises(BadRequestError, match="boom"):
        await mod._simple_post_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_simple_post_rejects_stdio_endpoint(monkeypatch) -> None:
    _patch_client(monkeypatch, post=_Response(json_data={"result": 1}))

    with pytest.raises(BadRequestError, match="STDIO"):
        await mod._simple_post_json_rpc("stdio://fs", "tools/list", {})


# ── mcp_json_rpc 路由与降级 ────────────────────────────────────


@pytest.mark.asyncio
async def test_json_rpc_rejects_stdio() -> None:
    with pytest.raises(BadRequestError, match="STDIO"):
        await mod.mcp_json_rpc("stdio://fs", "tools/list", {}, transport=McpTransport.STDIO)


@pytest.mark.asyncio
async def test_json_rpc_custom_uses_adapter_url(monkeypatch) -> None:
    simple = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(mod, "_simple_post_json_rpc", simple)

    out = await mod.mcp_json_rpc(
        ENDPOINT,
        "tools/list",
        {},
        transport=McpTransport.CUSTOM,
        connection_config={"adapter_url": "https://adapter.example/rpc"},
    )

    assert out == {"ok": True}
    assert simple.await_args.args[0] == "https://adapter.example/rpc"


@pytest.mark.asyncio
async def test_json_rpc_custom_falls_back_to_endpoint(monkeypatch) -> None:
    simple = AsyncMock(return_value={})
    monkeypatch.setattr(mod, "_simple_post_json_rpc", simple)

    await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.CUSTOM)

    assert simple.await_args.args[0] == ENDPOINT


@pytest.mark.asyncio
async def test_json_rpc_sse_prefers_legacy(monkeypatch) -> None:
    legacy = AsyncMock(return_value={"tools": [{"name": "a"}]})
    streamable = AsyncMock()
    monkeypatch.setattr(mod, "legacy_sse_json_rpc", legacy)
    monkeypatch.setattr(mod, "streamable_http_json_rpc", streamable)

    out = await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.SSE, timeout=4)

    assert out == {"tools": [{"name": "a"}]}
    legacy.assert_awaited_once_with(ENDPOINT, "tools/list", {}, connection_config={}, timeout=4)
    streamable.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["未收到 endpoint 事件", "SSE GET 失败"])
async def test_json_rpc_sse_downgrades_on_endpoint_failure(monkeypatch, message) -> None:
    monkeypatch.setattr(mod, "legacy_sse_json_rpc", AsyncMock(side_effect=BadRequestError(message)))
    streamable = AsyncMock(return_value={"tools": []})
    monkeypatch.setattr(mod, "streamable_http_json_rpc", streamable)

    out = await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.SSE)

    assert out == {"tools": []}
    streamable.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["MCP HTTP 401: 无权限", "MCP 远程错误: 未授权"])
async def test_json_rpc_sse_does_not_mask_auth_errors(monkeypatch, message) -> None:
    monkeypatch.setattr(mod, "legacy_sse_json_rpc", AsyncMock(side_effect=BadRequestError(message)))
    streamable = AsyncMock()
    monkeypatch.setattr(mod, "streamable_http_json_rpc", streamable)

    with pytest.raises(BadRequestError, match=r"401|未授权"):
        await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.SSE)
    streamable.assert_not_awaited()


@pytest.mark.asyncio
async def test_json_rpc_streamable_error_is_not_downgraded(monkeypatch) -> None:
    monkeypatch.setattr(mod, "legacy_sse_json_rpc", AsyncMock(side_effect=BadRequestError("未收到 endpoint 事件")))
    monkeypatch.setattr(mod, "streamable_http_json_rpc", AsyncMock(side_effect=BadRequestError("MCP HTTP 500")))
    simple = AsyncMock()
    monkeypatch.setattr(mod, "_simple_post_json_rpc", simple)

    with pytest.raises(BadRequestError, match="500"):
        await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.SSE)
    simple.assert_not_awaited()


@pytest.mark.asyncio
async def test_json_rpc_sse_falls_back_to_simple_post_on_unexpected_error(monkeypatch) -> None:
    monkeypatch.setattr(mod, "legacy_sse_json_rpc", AsyncMock(side_effect=BadRequestError("未收到 endpoint 事件")))
    monkeypatch.setattr(mod, "streamable_http_json_rpc", AsyncMock(side_effect=RuntimeError("炸了")))
    simple = AsyncMock(return_value={"tools": []})
    monkeypatch.setattr(mod, "_simple_post_json_rpc", simple)

    out = await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.SSE)

    assert out == {"tools": []}
    simple.assert_awaited_once()


@pytest.mark.asyncio
async def test_json_rpc_http_skips_legacy_sse(monkeypatch) -> None:
    legacy = AsyncMock()
    monkeypatch.setattr(mod, "legacy_sse_json_rpc", legacy)
    streamable = AsyncMock(return_value={"tools": []})
    monkeypatch.setattr(mod, "streamable_http_json_rpc", streamable)

    await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.HTTP)

    legacy.assert_not_awaited()
    streamable.assert_awaited_once()


@pytest.mark.asyncio
async def test_json_rpc_http_falls_back_to_simple_post_on_unexpected_error(monkeypatch) -> None:
    monkeypatch.setattr(mod, "streamable_http_json_rpc", AsyncMock(side_effect=ValueError("weird")))
    simple = AsyncMock(return_value={"tools": []})
    monkeypatch.setattr(mod, "_simple_post_json_rpc", simple)

    assert await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.HTTP) == {"tools": []}


@pytest.mark.asyncio
async def test_json_rpc_default_timeout_is_invoke_timeout(monkeypatch) -> None:
    streamable = AsyncMock(return_value={})
    monkeypatch.setattr(mod, "streamable_http_json_rpc", streamable)

    await mod.mcp_json_rpc(ENDPOINT, "tools/list", {}, transport=McpTransport.HTTP)

    assert streamable.await_args.kwargs["timeout"] == mod.DEFAULT_INVOKE_TIMEOUT


# ── tools/list ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_tools_short_circuits_stdio(monkeypatch) -> None:
    rpc = AsyncMock()
    monkeypatch.setattr(mod, "mcp_json_rpc", rpc)

    assert await mod.fetch_mcp_tools("stdio://fs") == []
    rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_tools_from_dict_result(monkeypatch) -> None:
    monkeypatch.setattr(
        mod,
        "mcp_json_rpc",
        AsyncMock(return_value={"tools": [{"name": "search", "description": "搜"}]}),
    )

    assert await mod.fetch_mcp_tools(ENDPOINT) == [{"name": "search", "description": "搜"}]


@pytest.mark.asyncio
async def test_fetch_tools_from_list_result(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(return_value=[{"name": "search"}]))

    tools = await mod.fetch_mcp_tools(ENDPOINT)
    assert tools[0]["name"] == "search"


@pytest.mark.asyncio
async def test_fetch_tools_uses_list_timeout(monkeypatch) -> None:
    rpc = AsyncMock(return_value={"tools": [{"name": "a"}]})
    monkeypatch.setattr(mod, "mcp_json_rpc", rpc)

    await mod.fetch_mcp_tools(ENDPOINT, connection_config={"timeout_sec": 3})

    assert rpc.await_args.kwargs["timeout"] == 3


@pytest.mark.asyncio
async def test_fetch_tools_reraises_bad_request(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(side_effect=BadRequestError("MCP HTTP 403")))
    client = _patch_client(monkeypatch, get=_Response(json_data={"tools": [{"name": "x"}]}))

    with pytest.raises(BadRequestError, match="403"):
        await mod.fetch_mcp_tools(ENDPOINT)
    # 协议层明确报错时不应再盲目 GET 一次
    assert client.gets == []


@pytest.mark.asyncio
async def test_fetch_tools_falls_back_to_get(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(side_effect=RuntimeError("非标准服务")))
    client = _patch_client(
        monkeypatch,
        get=_Response(json_data={"tools": [{"name": "legacy"}]}, headers={"content-type": "application/json"}),
    )

    tools = await mod.fetch_mcp_tools(ENDPOINT)

    assert tools == [{"name": "legacy", "description": ""}]
    assert client.gets[0]["headers"] == {"Accept": "application/json"}


@pytest.mark.asyncio
async def test_fetch_tools_get_without_json_content_type_returns_empty(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(return_value={"tools": []}))
    _patch_client(monkeypatch, get=_Response(json_data={"tools": [{"name": "x"}]}, headers={"content-type": "text/html"}))

    assert await mod.fetch_mcp_tools(ENDPOINT) == []


@pytest.mark.asyncio
async def test_fetch_tools_get_error_status_returns_empty(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(return_value={}))
    _patch_client(monkeypatch, get=_Response(status_code=404, headers={"content-type": "application/json"}))

    assert await mod.fetch_mcp_tools(ENDPOINT) == []


@pytest.mark.asyncio
async def test_fetch_tools_get_exception_returns_empty(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(return_value={}))
    _patch_client(monkeypatch, get=httpx.ConnectError("boom"))

    assert await mod.fetch_mcp_tools(ENDPOINT) == []


@pytest.mark.asyncio
async def test_fetch_tools_normalizes_empty_names(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(return_value={"tools": [{"description": "无名字"}]}))
    _patch_client(monkeypatch, get=_Response(status_code=404))

    # 无 name 的历史数据保留下来（归一为 tool），否则缓存里会凭空少一条
    assert await mod.fetch_mcp_tools(ENDPOINT) == [{"name": "tool", "description": "无名字"}]


# ── tools/call ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invoke_tool_returns_normalized_output(monkeypatch) -> None:
    rpc = AsyncMock(
        return_value={"content": [{"type": "text", "text": "晴"}], "isError": False},
    )
    monkeypatch.setattr(mod, "mcp_json_rpc", rpc)

    out = await mod.invoke_mcp_tool(ENDPOINT, "get_weather", {"city": "上海"}, transport=McpTransport.HTTP)

    assert out["text"] == "晴"
    assert out["isError"] is False
    assert rpc.await_args.args[:3] == (ENDPOINT, "tools/call", {"name": "get_weather", "arguments": {"city": "上海"}})


@pytest.mark.asyncio
async def test_invoke_tool_defaults_empty_arguments(monkeypatch) -> None:
    rpc = AsyncMock(return_value={"content": []})
    monkeypatch.setattr(mod, "mcp_json_rpc", rpc)

    await mod.invoke_mcp_tool(ENDPOINT, "ping", None)

    assert rpc.await_args.args[2]["arguments"] == {}


@pytest.mark.asyncio
async def test_invoke_tool_uses_config_timeout(monkeypatch) -> None:
    rpc = AsyncMock(return_value={"content": []})
    monkeypatch.setattr(mod, "mcp_json_rpc", rpc)

    await mod.invoke_mcp_tool(ENDPOINT, "ping", {}, connection_config={"timeout_sec": 9})

    assert rpc.await_args.kwargs["timeout"] == 9


@pytest.mark.asyncio
async def test_invoke_tool_raises_on_is_error(monkeypatch) -> None:
    monkeypatch.setattr(
        mod,
        "mcp_json_rpc",
        AsyncMock(return_value={"content": [{"type": "text", "text": "文件不存在"}], "isError": True}),
    )

    with pytest.raises(BadRequestError, match="文件不存在"):
        await mod.invoke_mcp_tool(ENDPOINT, "read_file", {})


@pytest.mark.asyncio
async def test_invoke_tool_is_error_without_text(monkeypatch) -> None:
    monkeypatch.setattr(mod, "mcp_json_rpc", AsyncMock(return_value={"isError": True, "content": []}))

    with pytest.raises(BadRequestError, match="工具执行返回错误"):
        await mod.invoke_mcp_tool(ENDPOINT, "read_file", {})


@pytest.mark.asyncio
async def test_invoke_tool_passes_transport_through(monkeypatch) -> None:
    rpc = AsyncMock(return_value={"content": []})
    monkeypatch.setattr(mod, "mcp_json_rpc", rpc)

    await mod.invoke_mcp_tool(ENDPOINT, "ping", {}, transport="custom")

    assert rpc.await_args.kwargs["transport"] is McpTransport.CUSTOM


def test_defaults_are_module_level_constants() -> None:
    # 上层（sync 与试调用）依赖这两个默认值区分「列表 10s / 调用 60s」
    assert mod.DEFAULT_LIST_TIMEOUT == 10.0
    assert mod.DEFAULT_INVOKE_TIMEOUT == 60.0
