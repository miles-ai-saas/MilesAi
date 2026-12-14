"""应用评分与租户审核（``ratings.py`` + ``review.py``）。

边界关注点：
- 均分统计在「无评分」时必须是 0 而不是 None / NaN；
- 评分仅限已上架应用，且必须先安装（否则任何人都能刷分）；
- 同一用户重复评分走更新而不是插入（唯一约束会炸 500）；
- 删除不存在的评分是 404，而不是静默成功；
- 审核模式的三种取值（platform / off / tenant）各自的可/不可审核分支。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.marketplace import AppRatingCreate
from miles_core.models.marketplace.models import MarketplaceAppStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import review as review_mod
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def fake_app(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "name": "报表助手",
        "version": "1.0.0",
        "status": MarketplaceAppStatus.PUBLISHED.value,
        "publisher_tenant_id": TENANT,
        "rating_avg": None,
        "rating_count": None,
        "description": None,
        "system_prompt": None,
        "manifest": {},
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_rating(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "app_id": uuid4(),
        "tenant_id": TENANT,
        "user_id": uuid4(),
        "score": 4,
        "comment": "不错",
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "updated_at": datetime(2026, 12, 9, tzinfo=UTC),
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env(monkeypatch):  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock()

    async def _flush() -> None:
        # 模拟 DB 默认值：flush 后 ORM 行才有 id / created_at / updated_at
        row = db.add.call_args.args[0] if db.add.called else None
        if row is not None and getattr(row, "id", None) is None:
            row.id = uuid4()
            row.created_at = datetime(2026, 12, 9, tzinfo=UTC)
            row.updated_at = datetime(2026, 12, 9, tzinfo=UTC)

    db.flush = AsyncMock(side_effect=_flush)
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env) -> MarketplaceService:  # noqa: ANN001
    return MarketplaceService(env.db, env.ctx)


def one(value) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(one=lambda: value)


# --------------------------------------------------------------------------- #
# refresh_rating_stats
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_refresh_stats_rounds_average(env) -> None:
    app = fake_app()
    env.db.execute = AsyncMock(return_value=one((4.333, 3)))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.refresh_rating_stats(app.id)

    assert app.rating_avg == 4.33
    assert app.rating_count == 3
    env.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_refresh_stats_zero_when_no_ratings(env) -> None:
    """``AVG`` 在空集合上返回 NULL：必须落成 0，而不是 None（前端会显示 NaN）。"""
    app = fake_app()
    env.db.execute = AsyncMock(return_value=one((None, None)))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.refresh_rating_stats(app.id)

    assert app.rating_avg == 0
    assert app.rating_count == 0


# --------------------------------------------------------------------------- #
# list_app_ratings
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_ratings_requires_published(env) -> None:
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(status=MarketplaceAppStatus.DRAFT.value))

    with pytest.raises(NotFoundError, match="未上架"):
        await svc.list_app_ratings(uuid4(), PageParams(page=1, size=10))


@pytest.mark.asyncio
async def test_list_ratings_paginates(env) -> None:
    rows = [fake_rating(), fake_rating(score=5)]
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows)))
    env.db.scalar = AsyncMock(return_value=7)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())

    page = await svc.list_app_ratings(uuid4(), PageParams(page=2, size=2))

    assert page.total == 7
    assert len(page.items) == 2
    assert page.page == 2
    # 分页偏移必须真的下推到 SQL，否则第二页会重复第一页
    stmt = env.db.execute.await_args.args[0]
    assert "OFFSET" in str(stmt).upper() or "LIMIT" in str(stmt).upper()


@pytest.mark.asyncio
async def test_list_ratings_total_none_becomes_zero(env) -> None:
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())

    page = await svc.list_app_ratings(uuid4(), PageParams(page=1, size=10))

    assert page.total == 0


# --------------------------------------------------------------------------- #
# upsert_rating
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rating_requires_published(env) -> None:
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(status=MarketplaceAppStatus.PENDING_REVIEW.value))

    with pytest.raises(BadRequestError, match="仅已上架应用可评分"):
        await svc.upsert_rating(uuid4(), AppRatingCreate(score=5))


@pytest.mark.asyncio
async def test_rating_requires_install(env) -> None:
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.require_installed = AsyncMock(side_effect=BadRequestError("安装该应用后才可评分"))

    with pytest.raises(BadRequestError, match="安装该应用后才可评分"):
        await svc.upsert_rating(uuid4(), AppRatingCreate(score=5))


@pytest.mark.asyncio
async def test_rating_updates_existing_row(env) -> None:
    """同一用户重复评分必须走更新：插入会撞 ``uk_mkt_ratings_tenant_app_user``。"""
    existing = fake_rating(score=3)
    env.db.scalar = AsyncMock(return_value=existing)
    env.db.execute = AsyncMock(return_value=one((5.0, 1)))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.require_installed = AsyncMock()

    out = await svc.upsert_rating(existing.app_id, AppRatingCreate(score=5, comment="改主意"))

    assert existing.score == 5
    assert existing.comment == "改主意"
    assert out.score == 5
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_rating_inserts_first_time_with_tenant_scope(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=one((5.0, 1)))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.require_installed = AsyncMock()
    app_id = uuid4()

    await svc.upsert_rating(app_id, AppRatingCreate(score=5))

    row = env.db.add.call_args.args[0]
    assert row.tenant_id == TENANT, "评分必须带租户，否则跨租户可读"
    assert row.user_id == env.ctx.user_id
    assert row.app_id == app_id


@pytest.mark.asyncio
async def test_rating_updates_stats_after_write(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=one((5.0, 1)))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.require_installed = AsyncMock()
    svc.refresh_rating_stats = AsyncMock()

    await svc.upsert_rating(uuid4(), AppRatingCreate(score=5))

    svc.refresh_rating_stats.assert_awaited_once()


# --------------------------------------------------------------------------- #
# delete_my_rating
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_delete_missing_rating_is_404(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)

    with pytest.raises(NotFoundError, match="评分不存在"):
        await svc.delete_my_rating(uuid4())


@pytest.mark.asyncio
async def test_delete_marks_soft_deleted_and_refreshes(env) -> None:
    rating = fake_rating()
    env.db.scalar = AsyncMock(return_value=rating)
    svc = service(env)
    svc.refresh_rating_stats = AsyncMock()

    await svc.delete_my_rating(rating.app_id)

    assert rating.deleted_at is not None, "必须是软删：硬删会让均分统计与审计对不上"
    svc.refresh_rating_stats.assert_awaited_once_with(rating.app_id)


# --------------------------------------------------------------------------- #
# review：list_pending_apps
# --------------------------------------------------------------------------- #


@pytest.fixture
def review_env(monkeypatch):  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    monkeypatch.setattr(review_mod, "require_tenant_review_allowed", AsyncMock())
    monkeypatch.setattr(review_mod, "assert_tenant_can_review_app", AsyncMock())
    monkeypatch.setattr(
        review_mod,
        "approve_marketplace_app",
        AsyncMock(side_effect=lambda db, app, **kw: setattr(app, "status", MarketplaceAppStatus.PUBLISHED.value) or app),
    )
    monkeypatch.setattr(
        review_mod,
        "reject_marketplace_app",
        AsyncMock(side_effect=lambda db, app, *, note, **kw: setattr(app, "status", MarketplaceAppStatus.REJECTED.value) or app),
    )
    # 审核范围判定已统一到 review_config.is_publisher_scoped（tenant 模式未指定审核租户
    # 时也要求发布方自审），测试默认按「非发布方范围」装桩。
    monkeypatch.setattr(review_mod, "is_publisher_scoped", AsyncMock(return_value=False))
    return SimpleNamespace(db=db, ctx=make_ctx(), mod=review_mod)


def review_service(env) -> MarketplaceService:  # noqa: ANN001
    return MarketplaceService(env.db, env.ctx)


@pytest.mark.asyncio
async def test_list_pending_without_tag_filter(review_env) -> None:  # noqa: ANN001
    apps = [fake_app(status=MarketplaceAppStatus.PENDING_REVIEW.value)]
    review_env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: apps)))
    review_env.db.scalar = AsyncMock(return_value=1)
    svc = review_service(review_env)
    svc.installed_app_ids = AsyncMock(return_value=set())
    svc.apps_to_out = AsyncMock(return_value=["out"])

    page = await svc.list_pending_apps(PageParams(page=1, size=10))

    assert page.total == 1
    assert page.items == ["out"]


@pytest.mark.asyncio
async def test_list_pending_with_tag_filter(review_env, monkeypatch) -> None:  # noqa: ANN001
    """标签过滤要同时进分页查询与 count，否则总数与实际条数不一致。"""
    from miles_core import tag_bindings

    monkeypatch.setattr(tag_bindings, "entity_id_filter", lambda *a, **k: [uuid4()])
    review_env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    review_env.db.scalar = AsyncMock(return_value=0)
    svc = review_service(review_env)
    svc.installed_app_ids = AsyncMock(return_value=set())
    svc.apps_to_out = AsyncMock(return_value=[])

    await svc.list_pending_apps(PageParams(page=1, size=10), tag_ids=[uuid4()])

    count_stmt = review_env.db.scalar.await_args.args[0]
    assert "ID IN" in str(count_stmt).upper()


@pytest.mark.asyncio
async def test_list_pending_publisher_scope_filters_own_tenant(review_env, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(review_env.mod, "is_publisher_scoped", AsyncMock(return_value=True))
    review_env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    review_env.db.scalar = AsyncMock(return_value=0)
    svc = review_service(review_env)
    svc.installed_app_ids = AsyncMock(return_value=set())
    svc.apps_to_out = AsyncMock(return_value=[])

    await svc.list_pending_apps(PageParams(page=1, size=10))

    count_stmt = review_env.db.scalar.await_args.args[0]
    assert TENANT in count_stmt.compile().params.values()


# --------------------------------------------------------------------------- #
# review：approve / reject
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_approve_publishes_and_returns_out(review_env) -> None:  # noqa: ANN001
    app = fake_app(status=MarketplaceAppStatus.PENDING_REVIEW.value)
    svc = review_service(review_env)
    svc.get_app_or_raise = AsyncMock(return_value=app)
    svc.app_out_with_tags = AsyncMock(return_value="out")

    assert await svc.approve_app(app.id) == "out"
    assert app.status == MarketplaceAppStatus.PUBLISHED.value
    review_env.db.refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_approve_blocks_foreign_publisher_in_publisher_scope(review_env, monkeypatch) -> None:  # noqa: ANN001
    from miles_common.exceptions import ForbiddenError

    async def deny(db, ctx, *, publisher_tenant_id):  # noqa: ANN001, ANN202
        raise ForbiddenError("仅可审核本租户发布的应用")

    monkeypatch.setattr(review_env.mod, "assert_tenant_can_review_app", deny)
    svc = review_service(review_env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())

    with pytest.raises(ForbiddenError):
        await svc.approve_app(uuid4())


@pytest.mark.asyncio
async def test_reject_writes_note(review_env) -> None:  # noqa: ANN001
    app = fake_app(status=MarketplaceAppStatus.PENDING_REVIEW.value)
    svc = review_service(review_env)
    svc.get_app_or_raise = AsyncMock(return_value=app)
    svc.app_out_with_tags = AsyncMock(return_value="out")

    assert await svc.reject_app(app.id, note="素材不完整") == "out"
    assert app.status == MarketplaceAppStatus.REJECTED.value
    assert review_env.mod.reject_marketplace_app.await_args.kwargs["note"] == "素材不完整"


@pytest.mark.asyncio
async def test_review_requires_permission_first(review_env) -> None:  # noqa: ANN001
    """审核模式不允许时必须在加载应用之前就拒绝，避免泄露应用是否存在。"""
    from miles_common.exceptions import ForbiddenError

    calls: list[str] = []

    async def deny(db, ctx):  # noqa: ANN001, ANN202
        calls.append("guard")
        raise ForbiddenError("应用上架由平台运营审核")

    review_env.mod.require_tenant_review_allowed = deny
    review_env.mod.reject_marketplace_app = AsyncMock()
    svc = review_service(review_env)
    svc.get_app_or_raise = AsyncMock(side_effect=AssertionError("不应加载应用"))

    with pytest.raises(ForbiddenError):
        await svc.approve_app(uuid4())
    assert calls == ["guard"]
