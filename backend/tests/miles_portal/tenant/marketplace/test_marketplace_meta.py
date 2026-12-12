"""市场枚举元数据与门面接线（``meta.py`` + ``service.get_meta`` + ``views._svc``）。

meta 是前端下拉与状态徽标的唯一数据源，写错会出现「待审核」和「待平台审核」
两种叫法混用；``review_mode`` 还会改变状态文案与审核权限的判定依据。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_core.models.marketplace.models import MarketplaceAppStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.meta import PENDING_REVIEW_PLATFORM_LABEL, marketplace_meta_dict
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService
from miles_portal.tenant.marketplace.views import marketplace as views


def _labels(meta: dict) -> dict[str, str]:
    """``enum_options`` 返回 pydantic 模型而不是 dict，取值走属性。"""
    return {opt.value: opt.label for opt in meta["app_statuses"]}


def test_platform_mode_renames_pending_label() -> None:
    """平台审核部署下「待审核」应显示为「待平台审核」，否则用户会等错人。"""
    labels = _labels(marketplace_meta_dict(review_mode="platform"))

    assert labels[MarketplaceAppStatus.PENDING_REVIEW.value] == PENDING_REVIEW_PLATFORM_LABEL[0]


def test_tenant_mode_keeps_default_pending_label() -> None:
    labels = _labels(marketplace_meta_dict(review_mode="tenant"))

    assert labels[MarketplaceAppStatus.PENDING_REVIEW.value] == "待审核"


def test_meta_echoes_review_mode_and_schema_version() -> None:
    meta = marketplace_meta_dict(review_mode="off")

    assert meta["review_mode"] == "off"
    assert meta["schema_version"]
    # 三组枚举都必须有值，前端靠它们渲染下拉
    assert meta["app_statuses"] and meta["catalog_sorts"] and meta["visibilities"]


def test_meta_covers_every_status_and_visibility() -> None:
    meta = marketplace_meta_dict()

    assert set(_labels(meta)) == {s.value for s in MarketplaceAppStatus}
    assert {v.value for v in meta["visibilities"]} == {"public", "tenant_only"}


@pytest.mark.asyncio
async def test_service_get_meta_reads_review_mode() -> None:
    from miles_portal.tenant.marketplace.services.marketplace import service as service_mod

    original = service_mod.get_marketplace_review_mode
    service_mod.get_marketplace_review_mode = AsyncMock(return_value="tenant")
    try:
        ctx = TenantContext(
            user_id=uuid4(),
            tenant_id=uuid4(),
            username="t",
            is_superuser=False,
            permissions=frozenset(),
        )
        meta = await MarketplaceService(AsyncMock(), ctx).get_meta()
    finally:
        service_mod.get_marketplace_review_mode = original

    assert meta.review_mode == "tenant"


def test_views_svc_builds_facade_with_context() -> None:
    """``_svc`` 必须把 db 与 ctx 一起注入：漏传 ctx 会变成超级租户视角。"""
    db = object()
    ctx = SimpleNamespace(tenant_id=uuid4())

    svc = views._svc(db, ctx)

    assert isinstance(svc, MarketplaceService)
    assert svc.db is db
    assert svc.ctx is ctx
