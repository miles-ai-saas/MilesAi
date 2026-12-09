"""Legacy SSE 的「连不上」与「endpoint 缺失」分支。

已有测试覆盖握手/配对/超时，但外层把 httpx 异常翻译成 4xx 的两条分支
（连接超时、连接失败）没被走到——配错 URL 类型时用户看到的就是它们。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.mcp import sse_transport as mod

ENDPOINT = "https://mcp.example.com/sse"


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self):
        raise self._error

    async def __aexit__(self, *exc) -> bool:
        return False


def _patch_client(monkeypatch, error: Exception) -> None:
    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: _FailingClient(error))


class _ReadySession:
    """endpoint 事件「已就绪」但没带 POST URL 的会话替身。"""

    def __init__(self, **kw) -> None:  # noqa: ANN003
        self.post_url = None
        self.failure = None
        self.endpoint_ready = asyncio.Event()
        self.endpoint_ready.set()

    async def read_events(self, client) -> None:  # noqa: ANN001, ARG002
        return None

    async def roundtrip(self, *a, **kw):  # noqa: ANN002, ANN003, ANN201
        raise AssertionError("endpoint 缺失时不应发起 roundtrip")


class _NoopClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


@pytest.mark.asyncio
async def test_legacy_connect_timeout_is_400(monkeypatch) -> None:
    _patch_client(monkeypatch, httpx.ConnectTimeout("slow"))

    with pytest.raises(BadRequestError, match="连接超时"):
        await mod.legacy_sse_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_legacy_connect_error_is_400(monkeypatch) -> None:
    _patch_client(monkeypatch, httpx.ConnectError("refused"))

    with pytest.raises(BadRequestError, match="连接失败"):
        await mod.legacy_sse_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_legacy_missing_post_url_is_reported(monkeypatch) -> None:
    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: _NoopClient())
    monkeypatch.setattr(mod, "_LegacySseSession", _ReadySession)

    with pytest.raises(BadRequestError, match="缺少 POST URL"):
        await mod.legacy_sse_json_rpc(ENDPOINT, "tools/list", {})


@pytest.mark.asyncio
async def test_legacy_rejects_stdio_endpoint() -> None:
    with pytest.raises(BadRequestError, match="STDIO"):
        await mod.legacy_sse_json_rpc("stdio://fs", "tools/list", {})
