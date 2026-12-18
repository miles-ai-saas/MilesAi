"""A2A Agent Card 端点解析（``a2a/client/url.py``）与拉取（``a2a/card_client.py``）测试。

加固点：
- ``agent_card_url`` 非法/为空时 ``_base_from_card_url`` 曾拼出 ``"://"``，作为 RPC 端点
  返回 ``":"`` 这类无意义地址；现返回空串，最终 None。
- 接口 ``url`` 前缀判断由 ``startswith("http")`` 收紧为 ``http://`` / ``https://``，
  避免 ``httpfoo`` 之类被当作端点。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.a2a import card_client
from miles_portal.tenant.a2a.client import url as url_mod


def _peer(**over) -> SimpleNamespace:
    base = dict(agent_card_json=None, base_url="https://peer.example", agent_card_url="")
    base.update(over)
    return SimpleNamespace(**base)


# ── _base_from_card_url ──────────────────────────────────────


def test_base_from_card_url_extracts_scheme_and_netloc():
    assert url_mod._base_from_card_url("https://peer.example:8443/card.json?x=1") == "https://peer.example:8443"


@pytest.mark.parametrize("raw", ["", "not-a-url", "https://"])
def test_base_from_card_url_returns_empty_when_unparseable(raw):
    assert url_mod._base_from_card_url(raw) == ""


# ── _pick_rpc_url ────────────────────────────────────────────


def test_pick_rpc_url_prefers_url_over_transport_label():
    card = {"additionalInterfaces": [{"url": "https://peer.example/rpc/", "transport": "JSONRPC"}]}
    assert url_mod._pick_rpc_url(_peer(agent_card_json=card)) == "https://peer.example/rpc"


def test_pick_rpc_url_supports_v1_supported_interfaces():
    card = {"supported_interfaces": [{"url": "http://peer.local/api", "protocolBinding": "JSONRPC"}]}
    assert url_mod._pick_rpc_url(_peer(agent_card_json=card)) == "http://peer.local/api"


def test_pick_rpc_url_accepts_url_written_in_transport_tag():
    card = {"additionalInterfaces": [{"transport": "https://peer.example/fallback"}]}
    assert url_mod._pick_rpc_url(_peer(agent_card_json=card)) == "https://peer.example/fallback"


def test_pick_rpc_url_ignores_non_http_candidate_and_non_dict_entries():
    card = {
        "additionalInterfaces": [],
        "supportedInterfaces": ["not-a-dict", {"url": "httpx-not-a-url"}, {"protocolBinding": 123}],
    }
    peer = _peer(agent_card_json=card, base_url="https://base.example/")
    assert url_mod._pick_rpc_url(peer) == "https://base.example"


def test_pick_rpc_url_ignores_non_list_interface_fields():
    peer = _peer(agent_card_json={"additionalInterfaces": "bad"}, base_url="https://base.example")
    assert url_mod._pick_rpc_url(peer) == "https://base.example"


def test_pick_rpc_url_falls_back_to_agent_card_url_base_and_strips():
    peer = _peer(agent_card_json={}, base_url="  ", agent_card_url="https://card.example/agent-card.json")
    assert url_mod._pick_rpc_url(peer) == "https://card.example"


def test_pick_rpc_url_returns_none_without_any_valid_source():
    peer = _peer(agent_card_json={}, base_url="", agent_card_url="")
    assert url_mod._pick_rpc_url(peer) is None


# ── resolve_agent_card_url ───────────────────────────────────


def test_resolve_rejects_blank_and_no_netloc():
    with pytest.raises(BadRequestError, match="请填写"):
        card_client.resolve_agent_card_url("   ")
    with pytest.raises(BadRequestError, match="无效的 URL"):
        card_client.resolve_agent_card_url("https://")


def test_resolve_strips_query_for_well_known_path():
    raw = "https://agent.example.com/.well-known/custom?token=1"
    assert card_client.resolve_agent_card_url(raw) == "https://agent.example.com/.well-known/custom"


def test_resolve_strips_query_for_card_json_path():
    raw = "https://agent.example.com/cards/agent-card.json?v=2"
    assert card_client.resolve_agent_card_url(raw) == "https://agent.example.com/cards/agent-card.json"


# ── card_display_name / count_card_skills ────────────────────


def test_card_display_name_fallbacks_truncation_and_none():
    assert card_client.card_display_name({"agentName": "  My Agent  "}) == "My Agent"
    assert card_client.card_display_name({"title": "T" * 300}) == "T" * 256
    assert card_client.card_display_name({"name": "   ", "title": 123}) is None
    assert card_client.card_display_name({}) is None


def test_count_card_skills_non_list_returns_zero():
    assert card_client.count_card_skills({"skills": "oops"}) == 0
    assert card_client.count_card_skills({}) == 0


# ── fetch_agent_card ─────────────────────────────────────────


class _FakeResponse:
    def __init__(self, *, payload=None, json_error=None, status_error=None):
        self._payload = payload
        self._json_error = json_error
        self._status_error = status_error

    def raise_for_status(self):
        if self._status_error is not None:
            raise self._status_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeClient:
    def __init__(self, response=None, get_error=None, **kwargs):
        self.kwargs = kwargs
        self._response = response
        self._get_error = get_error
        self.requested: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None):
        self.requested.append((url, headers))
        if self._get_error is not None:
            raise self._get_error
        return self._response


def _patch_client(response=None, get_error=None):
    created: list[_FakeClient] = []

    def factory(**kwargs):
        client = _FakeClient(response=response, get_error=get_error, **kwargs)
        created.append(client)
        return client

    return patch.object(card_client.httpx, "AsyncClient", factory), created


@pytest.mark.asyncio
async def test_fetch_agent_card_success_with_auth_headers():
    patcher, created = _patch_client(_FakeResponse(payload={"name": "Demo"}))
    with patcher:
        data, card_url = await card_client.fetch_agent_card(
            "agent.example.com",
            auth_config={"bearer_token": "tok-1"},
        )

    assert data == {"name": "Demo"}
    assert card_url == "https://agent.example.com/.well-known/agent-card.json"
    assert created[0].requested[0][1]["Authorization"] == "Bearer tok-1"
    assert created[0].requested[0][1]["Accept"] == "application/json"
    assert created[0].kwargs["follow_redirects"] is True


@pytest.mark.asyncio
async def test_fetch_agent_card_maps_http_status_error():
    req = httpx.Request("GET", "https://agent.example/.well-known/agent-card.json")
    resp = httpx.Response(401, request=req)
    exc = httpx.HTTPStatusError("401", request=req, response=resp)
    patcher, _ = _patch_client(_FakeResponse(status_error=exc))

    with patcher, pytest.raises(BadRequestError, match="HTTP 401"):
        await card_client.fetch_agent_card("https://agent.example")


@pytest.mark.asyncio
async def test_fetch_agent_card_maps_invalid_url():
    patcher, _ = _patch_client(get_error=httpx.InvalidURL("bad url"))

    with patcher, pytest.raises(BadRequestError, match="Agent Card 地址非法"):
        await card_client.fetch_agent_card("https://agent.example")


@pytest.mark.asyncio
async def test_fetch_agent_card_maps_request_error():
    patcher, _ = _patch_client(get_error=httpx.ConnectError("refused"))

    with patcher, pytest.raises(BadRequestError, match="无法连接外部 Agent"):
        await card_client.fetch_agent_card("https://agent.example")


@pytest.mark.asyncio
async def test_fetch_agent_card_maps_invalid_json_and_non_object():
    patcher, _ = _patch_client(_FakeResponse(json_error=ValueError("bad json")))
    with patcher, pytest.raises(BadRequestError, match="不是合法 JSON"):
        await card_client.fetch_agent_card("https://agent.example")

    patcher, _ = _patch_client(_FakeResponse(payload=["not", "a", "dict"]))
    with patcher, pytest.raises(BadRequestError, match="必须为 JSON 对象"):
        await card_client.fetch_agent_card("https://agent.example")
