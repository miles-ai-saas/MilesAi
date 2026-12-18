"""A2A Peer 视图（``a2a/views/peers.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.a2a.schemas.peer import A2aPeerCreate, A2aPeerUpdate
from miles_portal.tenant.a2a.services.peers import A2aPeerService
from miles_portal.tenant.a2a.views import peers as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        list_peers=AsyncMock(return_value=PageResult(items=["p"], total=1, page=2, size=5)),
        create_peer=AsyncMock(return_value="created"),
        probe_url=AsyncMock(return_value="probe"),
        get_meta=AsyncMock(return_value="meta"),
        get_peer=AsyncMock(return_value="peer"),
        update_peer=AsyncMock(return_value="updated"),
        delete_peer=AsyncMock(),
        sync_peer_card=AsyncMock(return_value="synced"),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), A2aPeerService)


@pytest.mark.asyncio
async def test_list_and_create(svc):
    body = A2aPeerCreate(name="外部", base_url="https://a2a.example.com")

    resp = await views.list_a2a_peers(params=PAGE, ctx=CTX, db=DB)
    svc.list_peers.assert_awaited_once_with(PAGE)
    assert resp.data.items == ["p"] and resp.data.page == 2 and resp.data.size == 5

    assert (await views.create_a2a_peer(body, ctx=CTX, db=DB)).data == "created"
    svc.create_peer.assert_awaited_once_with(body)


@pytest.mark.asyncio
async def test_probe_uses_local_request_and_meta(svc):
    body = views.A2aProbeRequest(base_url="https://a2a.example.com")

    assert (await views.probe_a2a_peer(body, ctx=CTX, db=DB)).data == "probe"
    svc.probe_url.assert_awaited_once_with("https://a2a.example.com")

    assert (await views.a2a_peers_meta(ctx=CTX, db=DB)).data == "meta"
    svc.get_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_update_delete_sync(svc):
    peer_id = uuid4()
    update = A2aPeerUpdate(name="新名")

    assert (await views.get_a2a_peer(peer_id, ctx=CTX, db=DB)).data == "peer"
    svc.get_peer.assert_awaited_once_with(peer_id)

    assert (await views.update_a2a_peer(peer_id, update, ctx=CTX, db=DB)).data == "updated"
    svc.update_peer.assert_awaited_once_with(peer_id, update)

    resp = await views.delete_a2a_peer(peer_id, ctx=CTX, db=DB)
    svc.delete_peer.assert_awaited_once_with(peer_id)
    assert resp.message == "已删除"

    assert (await views.sync_a2a_peer_card(peer_id, ctx=CTX, db=DB)).data == "synced"
    svc.sync_peer_card.assert_awaited_once_with(peer_id)
