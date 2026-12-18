"""运营端应用市场审核服务（``AdminMarketplaceReviewService``）覆盖测试。

覆盖：待审核列表分页、详情 manifest 兜底、通过/驳回调用审核核心与平台模式校验，
以及 ``_app_out`` 对 ``rating_avg`` / ``rating_count`` 为 None 与分类为空的兜底。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.services import marketplace_review as review_mod
from miles_admin.app_ops.services.marketplace_review import AdminMarketplaceReviewService
from miles_common.exceptions import NotFoundError
from miles_common.schema import PageParams
from miles_core.models.marketplace import MarketplaceAppStatus


def _app(**over):
    data = {
        "id": uuid4(),
        "name": "客服助手",
        "description": "desc",
        "icon": None,
        "version": "1.0.0",
        "status": MarketplaceAppStatus.PENDING_REVIEW,
        "is_official": False,
        "install_count": 3,
        "rating_avg": 4.567,
        "rating_count": 7,
        "visibility": "public",
        "category_id": None,
        "category": None,
        "review_note": None,
        "submitted_at": datetime.now(UTC),
        "reviewed_at": None,
        "created_at": datetime.now(UTC),
        "manifest": {},
    }
    data.update(over)
    return SimpleNamespace(**data)


def _scalars_all(rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


@pytest.fixture
def allow_platform_review(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(review_mod, "require_platform_review_allowed", mock)
    return mock


@pytest.fixture
def approve_core(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(review_mod, "approve_marketplace_app", mock)
    return mock


@pytest.fixture
def reject_core(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(review_mod, "reject_marketplace_app", mock)
    return mock


def test_app_out_maps_category_and_rounds_rating():
    db = AsyncMock()
    svc = AdminMarketplaceReviewService(db)
    category = SimpleNamespace(name="客服")
    app = _app(category=category, category_id=uuid4(), rating_avg=4.567, rating_count=7)

    out = svc._app_out(app)

    assert out.category_name == "客服"
    assert out.rating_avg == 4.57 and out.rating_count == 7
    assert out.tags == [] and out.installed is False


def test_app_out_handles_missing_category_and_null_ratings():
    db = AsyncMock()
    svc = AdminMarketplaceReviewService(db)
    app = _app(category=None, rating_avg=None, rating_count=None)

    out = svc._app_out(app)

    assert out.category_name is None
    assert out.rating_avg == 0.0 and out.rating_count == 0


@pytest.mark.asyncio
async def test_get_app_or_raise_missing_raises_not_found():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    svc = AdminMarketplaceReviewService(db)

    with pytest.raises(NotFoundError, match="应用不存在"):
        await svc._get_app_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_app_or_raise_returns_app():
    db = AsyncMock()
    app = _app()
    db.scalar = AsyncMock(return_value=app)
    svc = AdminMarketplaceReviewService(db)

    assert await svc._get_app_or_raise(app.id) is app


@pytest.mark.asyncio
async def test_list_pending_requires_platform_mode_and_maps_page(allow_platform_review):
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=2)
    apps = [_app(), _app(rating_avg=None, rating_count=None)]
    db.execute = AsyncMock(return_value=_scalars_all(apps))
    svc = AdminMarketplaceReviewService(db)

    out = await svc.list_pending(PageParams(page=2, size=5))

    allow_platform_review.assert_awaited_once_with(db)
    assert out.total == 2 and out.page == 2 and len(out.items) == 2
    assert out.items[1].rating_avg == 0.0


@pytest.mark.asyncio
async def test_list_pending_total_none_becomes_zero(allow_platform_review):
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=_scalars_all([]))
    svc = AdminMarketplaceReviewService(db)

    out = await svc.list_pending(PageParams(page=1, size=10))

    assert out.total == 0 and out.items == []


@pytest.mark.asyncio
async def test_get_app_detail_checks_mode_and_defaults_manifest(allow_platform_review):
    db = AsyncMock()
    app = _app(manifest=None)
    svc = AdminMarketplaceReviewService(db)
    svc._get_app_or_raise = AsyncMock(return_value=app)

    out = await svc.get_app_detail(app.id)

    allow_platform_review.assert_awaited_once_with(db)
    assert out.manifest == {} and out.id == app.id


@pytest.mark.asyncio
async def test_get_app_detail_preserves_manifest(allow_platform_review):
    db = AsyncMock()
    app = _app(manifest={"flows": [1]})
    svc = AdminMarketplaceReviewService(db)
    svc._get_app_or_raise = AsyncMock(return_value=app)

    out = await svc.get_app_detail(app.id)

    assert out.manifest == {"flows": [1]}


@pytest.mark.asyncio
async def test_approve_calls_core_and_refreshes_category(allow_platform_review, approve_core):
    db = AsyncMock()
    db.refresh = AsyncMock()
    app = _app(status=MarketplaceAppStatus.PUBLISHED)
    svc = AdminMarketplaceReviewService(db)
    svc._get_app_or_raise = AsyncMock(return_value=app)
    admin_id = uuid4()

    out = await svc.approve(app.id, admin_id=admin_id)

    allow_platform_review.assert_awaited_once_with(db)
    approve_core.assert_awaited_once_with(db, app, reviewer_type="admin", reviewer_admin_id=admin_id)
    db.refresh.assert_awaited_once_with(app, ["category"])
    assert out.status == MarketplaceAppStatus.PUBLISHED


@pytest.mark.asyncio
async def test_reject_calls_core_with_note_and_refreshes_category(allow_platform_review, reject_core):
    db = AsyncMock()
    db.refresh = AsyncMock()
    app = _app(status=MarketplaceAppStatus.REJECTED, review_note="资料不全")
    svc = AdminMarketplaceReviewService(db)
    svc._get_app_or_raise = AsyncMock(return_value=app)
    admin_id = uuid4()

    out = await svc.reject(app.id, admin_id=admin_id, note="资料不全")

    reject_core.assert_awaited_once_with(
        db,
        app,
        note="资料不全",
        reviewer_type="admin",
        reviewer_admin_id=admin_id,
    )
    db.refresh.assert_awaited_once_with(app, ["category"])
    assert out.review_note == "资料不全"


@pytest.mark.asyncio
async def test_service_propagates_forbidden_when_mode_not_platform(monkeypatch):
    from miles_common.exceptions import ForbiddenError

    monkeypatch.setattr(review_mod, "require_platform_review_allowed", AsyncMock(side_effect=ForbiddenError("模式不允许")))
    svc = AdminMarketplaceReviewService(AsyncMock())

    with pytest.raises(ForbiddenError, match="模式不允许"):
        await svc.list_pending(PageParams(page=1, size=10))
