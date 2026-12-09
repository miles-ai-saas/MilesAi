"""Streamable HTTP 传输：响应体双形态（JSON / SSE）、会话头、状态码翻译。

这条路径是「单 URL POST」主路，失败形态比 legacy SSE 少但每个都得落到 4xx：
202（异步接收）、4xx/5xx、不支持的 Content-Type、超时、连接失败。
"""

from __future__ import annotations

import json

import httpx
import pytest

from miles_common.exceptions import BadRequestError
from miles_exec.mcp.constants import MCP_SESSION_HEADER
from miles_portal.tenant.mcp import sse_transport as mod

ENDPOINT = "https://mcp.example.com/mcp"


class _Resp:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict | None = None,
        body: bytes = b"",
        lines: list[str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {})
        self._body = body
        self._lines = lines

    async def aread(self) -> bytes:
        return self._body

    async def aiter_lines(self):
        for line in self._lines or []:
            yield line

    async def aiter_text(self):
        """``httpx_sse`` 实际走的是 ``aiter_text``；这里按 SSE 行序拼回文本。"""
        if self._lines:
            yield "\n".join(self._lines) + "\n"


class _StreamCtx:
    def __init__(self, resp: _Resp | None, error: Exception | None = None) -> None:
        self._resp = resp
        self._error = error

    async def __aenter__(self) -> _Resp:
        if self._error is not None:
            raise self._error
        assert self._resp is not None
        return self._resp

    async def __aexit__(self, *exc) -> bool:
        return False


class _Client:
    def __init__(self, resp: _Resp | None = None, error: Exception | None = None) -> None:
        self._resp = resp
        self._error = error
        self.calls: list[dict] = []
        self.timeout = None

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def stream(self, method, url, json=None, headers=None):  # noqa: A002
        self.calls.append({"method": method, "url": url, "json": json, "headers": headers})
        return _StreamCtx(self._resp, self._error)


def _patch(monkeypatch, *, resp: _Resp | None = None, error: Exception | None = None) -> _Client:
    client = _Client(resp, error)

    def _factory(**kw):  # noqa: ANN003, ANN202
        client.timeout = kw.get("timeout")
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    return client


def _sse_lines(*events: tuple[str | None, str]) -> list[str]:
    """把 (event, data) 序列渲染成 SSE 文本行。"""
    out: list[str] = []
    for event, data in events:
        if event:
            out.append(f"event: {event}")
        out.append(f"data: {data}")
        out.append("")
    return out


# ── SSE data 解析 ──────────────────────────────────────────────


def test_json_from_sse_data_accepts_object() -> None:
    assert mod._json_from_sse_data('{"id": 1}') == {"id": 1}


def test_json_from_sse_data_rejects_broken_json() -> None:
    with pytest.raises(BadRequestError, match="不是有效 JSON"):
        mod._json_from_sse_data("{not json")


def test_json_from_sse_data_rejects_non_object() -> None:
    with pytest.raises(BadRequestError, match="格式无效"):
        mod._json_from_sse_data("[1, 2]")


# ── 响应体为 JSON ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_streamable_json_body_returns_result(monkeypatch) -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}).encode()
    client = _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json"}, body=body))

    out = await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {}, timeout=5)

    assert out == {"tools": []}
    assert client.calls[0]["method"] == "POST"
    assert client.calls[0]["json"]["method"] == "tools/list"


@pytest.mark.asyncio
async def test_streamable_json_body_maps_remote_error(monkeypatch) -> None:
    body = json.dumps({"error": {"message": "方法不存在"}}).encode()
    _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json"}, body=body))

    with pytest.raises(BadRequestError, match="方法不存在"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})


# ── 响应体为 SSE ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_streamable_sse_body_waits_for_matching_id(monkeypatch) -> None:
    monkeypatch.setattr(mod, "_next_rpc_id", lambda: 42)
    lines = _sse_lines(
        (None, json.dumps({"jsonrpc": "2.0", "id": 41, "result": "旧消息"})),
        ("message", json.dumps({"jsonrpc": "2.0", "id": 42, "result": {"tools": [{"name": "a"}]}})),
    )
    _patch(monkeypatch, resp=_Resp(headers={"content-type": "text/event-stream"}, lines=lines))

    out = await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})

    assert out == {"tools": [{"name": "a"}]}


@pytest.mark.asyncio
async def test_streamable_sse_body_without_response_raises(monkeypatch) -> None:
    _patch(
        monkeypatch,
        resp=_Resp(headers={"content-type": "text/event-stream"}, lines=_sse_lines((None, '{"id": 999}'))),
    )

    with pytest.raises(BadRequestError, match="流结束"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_read_sse_until_response_skips_keepalive_and_other_events() -> None:
    lines = _sse_lines(
        ("ping", '{"id": 7, "result": "不该被采纳"}'),
        (None, ""),
        (None, json.dumps({"id": 7, "result": "对"})),
    )
    resp = _Resp(headers={"content-type": "text/event-stream"}, lines=lines)

    msg = await mod._read_sse_until_response(resp, 7, read_timeout=5)  # type: ignore[arg-type]

    assert msg["result"] == "对"


@pytest.mark.asyncio
async def test_read_sse_until_response_enforces_deadline() -> None:
    resp = _Resp(headers={"content-type": "text/event-stream"}, lines=_sse_lines((None, '{"id": 1}')))

    with pytest.raises(BadRequestError, match="超时"):
        await mod._read_sse_until_response(resp, 1, read_timeout=-1)  # type: ignore[arg-type]


# ── 会话头与请求头 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_streamable_writes_back_session_id(monkeypatch) -> None:
    body = json.dumps({"result": 1}).encode()
    _patch(
        monkeypatch,
        resp=_Resp(headers={"content-type": "application/json", MCP_SESSION_HEADER: "sess-2"}, body=body),
    )
    cfg: dict = {}

    await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {}, connection_config=cfg)

    assert cfg["session_id"] == "sess-2"


@pytest.mark.asyncio
async def test_streamable_ignores_session_header_without_config(monkeypatch) -> None:
    body = json.dumps({"result": 1}).encode()
    _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json", MCP_SESSION_HEADER: "s"}, body=body))

    assert await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {}, connection_config=None) == 1


@pytest.mark.asyncio
async def test_streamable_sends_existing_session_id(monkeypatch) -> None:
    body = json.dumps({"result": 1}).encode()
    client = _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json"}, body=body))

    await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {}, connection_config={"session_id": "sess-1"})

    assert client.calls[0]["headers"][MCP_SESSION_HEADER] == "sess-1"


@pytest.mark.asyncio
async def test_streamable_accepts_both_response_types(monkeypatch) -> None:
    body = json.dumps({"result": 1}).encode()
    client = _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json"}, body=body))

    await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})

    assert "text/event-stream" in client.calls[0]["headers"]["Accept"]
    assert client.calls[0]["headers"]["Content-Type"] == "application/json"


@pytest.mark.asyncio
async def test_streamable_merges_custom_headers(monkeypatch) -> None:
    body = json.dumps({"result": 1}).encode()
    client = _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json"}, body=body))

    await mod.streamable_http_json_rpc(
        ENDPOINT,
        "tools/list",
        {},
        connection_config={"headers": {"Authorization": "Bearer t"}},
    )

    assert client.calls[0]["headers"]["Authorization"] == "Bearer t"


# ── 状态码翻译 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_streamable_202_means_async_not_supported(monkeypatch) -> None:
    _patch(monkeypatch, resp=_Resp(status_code=202))

    with pytest.raises(BadRequestError, match="202"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/call", {})


@pytest.mark.asyncio
async def test_streamable_http_error_includes_body_snippet(monkeypatch) -> None:
    _patch(monkeypatch, resp=_Resp(status_code=400, body=b"invalid params"))

    with pytest.raises(BadRequestError, match="invalid params"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_streamable_rejects_unknown_content_type(monkeypatch) -> None:
    _patch(monkeypatch, resp=_Resp(headers={"content-type": "text/html"}, body=b"<html>"))

    with pytest.raises(BadRequestError, match="Content-Type"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_streamable_missing_content_type_is_reported(monkeypatch) -> None:
    _patch(monkeypatch, resp=_Resp())

    with pytest.raises(BadRequestError, match=r"\(empty\)"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_streamable_timeout_is_400(monkeypatch) -> None:
    _patch(monkeypatch, error=httpx.ReadTimeout("slow"))

    with pytest.raises(BadRequestError, match="请求超时"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {}, timeout=3)


@pytest.mark.asyncio
async def test_streamable_connect_error_is_400(monkeypatch) -> None:
    _patch(monkeypatch, error=httpx.ConnectError("refused"))

    with pytest.raises(BadRequestError, match="连接失败"):
        await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_streamable_rejects_stdio_endpoint(monkeypatch) -> None:
    _patch(monkeypatch, resp=_Resp())

    with pytest.raises(BadRequestError, match="STDIO"):
        await mod.streamable_http_json_rpc("stdio://fs", "tools/list", {})


@pytest.mark.asyncio
async def test_streamable_timeout_budget_caps_connect(monkeypatch) -> None:
    body = json.dumps({"result": 1}).encode()
    client = _patch(monkeypatch, resp=_Resp(headers={"content-type": "application/json"}, body=body))

    await mod.streamable_http_json_rpc(ENDPOINT, "tools/list", {}, timeout=120)

    assert isinstance(client.timeout, httpx.Timeout)
    assert client.timeout.connect == 30.0
    assert client.timeout.read == 120


# ── RPC id 递增 ────────────────────────────────────────────────


def test_rpc_ids_increment() -> None:
    first = mod._next_rpc_id()
    second = mod._next_rpc_id()

    assert second == first + 1
