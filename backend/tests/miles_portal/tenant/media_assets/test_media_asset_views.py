"""媒体资产视图（``media_assets/views/media_asset.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.media_assets.schemas.media_asset import MediaAssetUpdate, PromoteToKbRequest
from miles_portal.tenant.media_assets.services.media_asset import MediaAssetService
from miles_portal.tenant.media_assets.views import media_asset as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        list_assets=AsyncMock(return_value=PageResult(items=["a"], total=1, page=2, size=5)),
        get=AsyncMock(return_value="asset"),
        update=AsyncMock(return_value="updated"),
        delete=AsyncMock(),
        promote_to_kb=AsyncMock(return_value="promoted"),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), MediaAssetService)


@pytest.mark.asyncio
async def test_list_passes_filters_and_pagination(svc):
    resp = await views.list_media_assets(
        params=PAGE,
        kind="image",
        source="generative",
        has_kb_document=True,
        ctx=CTX,
        db=DB,
    )

    svc.list_assets.assert_awaited_once_with(PAGE, kind="image", source="generative", has_kb_document=True)
    assert resp.data.items == ["a"] and resp.data.page == 2 and resp.data.size == 5


@pytest.mark.asyncio
async def test_get_update_delete(svc):
    asset_id = uuid4()
    body = MediaAssetUpdate(title="封面")

    assert (await views.get_media_asset(asset_id, ctx=CTX, db=DB)).data == "asset"
    svc.get.assert_awaited_once_with(asset_id)

    assert (await views.update_media_asset(asset_id, body, ctx=CTX, db=DB)).data == "updated"
    svc.update.assert_awaited_once_with(asset_id, body)

    resp = await views.delete_media_asset(asset_id, ctx=CTX, db=DB)
    svc.delete.assert_awaited_once_with(asset_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_promote_to_kb(svc):
    asset_id = uuid4()
    body = PromoteToKbRequest(kb_id=uuid4())

    assert (await views.promote_media_asset_to_kb(asset_id, body, ctx=CTX, db=DB)).data == "promoted"
    svc.promote_to_kb.assert_awaited_once_with(asset_id, body)
