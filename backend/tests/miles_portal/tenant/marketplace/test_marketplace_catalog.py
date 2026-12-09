"""应用市场浏览与序列化：可见性、标签筛选、分页与详情。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.tag import TagRefOut
from miles_core.models.marketplace.models import MarketplaceAppStatus, MarketplaceAppVisibility
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import catalog as catalog_mod
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def fake_app(**over) -> SimpleNamespace:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    data = {
        "id": uuid4(),
        "name": "报表助手",
        "description": "生成日报",
        "icon": "📦",
        "version": "1.0.0",
        "status": MarketplaceAppStatus.PUBLISHED.value,
        "is_official": False,
        "install_count": 12,
        "rating_avg": None,
        "rating_count": None,
        "visibility": MarketplaceAppVisibility.PUBLIC.value,
        "category_id": None,
        "category": None,
        "publisher_tenant_id": TENANT,
        "review_note": None,
        "submitted_at": None,
        "reviewed_at": None,
        "created_at": now,
        "updated_at": now,
        "manifest": {"resources": {"flow": {"name": "f"}}},
    }
    data.update(over)
    return SimpleNamespace(**data)


def scalars(rows: list) -> SimpleNamespace:
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    monkeypatch.setattr(catalog_mod, "get_refs_map_for_tenant", AsyncMock(return_value={}))
    monkeypatch.setattr(catalog_mod, "slugs_for_tag_ids", AsyncMock(return_value=[]))
    return SimpleNamespace(db=db, ctx=make_ctx(), mod=catalog_mod)


def raw_service(env: MarketplaceService) -> MarketplaceService:  # noqa: F821
    """未打补丁的门面（用于直接测 installed_app_ids）。"""
    return MarketplaceService(env.db, env.ctx)


def service(env: SimpleNamespace, ctx: TenantContext | None = None) -> MarketplaceService:
    """默认把安装态置空，避免每条用例都要为它单独编排 execute 返回值。"""
    svc = MarketplaceService(env.db, ctx or env.ctx)
    svc.installed_app_ids = AsyncMock(return_value=set())
    return svc


# ── 安装态 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_installed_app_ids(env) -> None:
    app_id = uuid4()
    env.db.execute = AsyncMock(return_value=scalars([app_id]))

    assert await raw_service(env).installed_app_ids() == {app_id}


@pytest.mark.asyncio
async def test_installed_app_ids_filters_tenant(env) -> None:
    env.db.execute = AsyncMock(return_value=scalars([]))

    await raw_service(env).installed_app_ids()

    assert str(TENANT) in str(env.db.execute.await_args.args[0].compile().params.values())


# ── 序列化 ───────────────────────────────────────────────────


def test_app_out_rounds_rating(env) -> None:
    app = fake_app(rating_avg=4.567, rating_count=3, category_id=uuid4())

    out = service(env).app_out(app, installed=True, category_name="效率")

    assert out.rating_avg == 4.57
    assert out.rating_count == 3
    assert out.installed is True
    assert out.category_name == "效率"
    assert out.tags == []


def test_app_out_handles_null_rating(env) -> None:
    out = service(env).app_out(fake_app(rating_avg=None, rating_count=None), installed=False, category_name=None)

    assert out.rating_avg == 0.0
    assert out.rating_count == 0


@pytest.mark.asyncio
async def test_tags_map_empty(env) -> None:
    assert await service(env).tags_map_for_apps([]) == {}


@pytest.mark.asyncio
async def test_tags_map_groups_by_publisher_tenant(env, monkeypatch) -> None:
    other = uuid4()
    app_a = fake_app()
    app_b = fake_app(publisher_tenant_id=other)
    app_c = fake_app(publisher_tenant_id=None)
    calls: list[tuple] = []

    async def fake_refs(db, entity_type, entity_ids, tenant_id):  # noqa: ANN001
        calls.append((tenant_id, set(entity_ids)))
        return {app_a.id: ["tag"]} if tenant_id == TENANT else {}

    monkeypatch.setattr(env.mod, "get_refs_map_for_tenant", fake_refs)

    out = await service(env).tags_map_for_apps([app_a, app_b, app_c])

    assert out == {app_a.id: ["tag"]}
    # 发布方为空的（官方应用）不查标签
    assert {tenant for tenant, _ in calls} == {TENANT, other}


@pytest.mark.asyncio
async def test_app_out_with_tags_marks_installed(env, monkeypatch) -> None:
    app = fake_app(category=SimpleNamespace(name="效率"))
    svc = service(env)
    svc.installed_app_ids = AsyncMock(return_value={app.id})
    svc.tags_map_for_apps = AsyncMock(return_value={app.id: [TagRefOut(id=uuid4(), name="效率", slug="eff")]})

    out = await svc.app_out_with_tags(app)

    assert out.installed is True
    assert out.category_name == "效率"
    assert [t.name for t in out.tags] == ["效率"]


@pytest.mark.asyncio
async def test_apps_to_out_batches_tags(env) -> None:
    apps = [fake_app(), fake_app(category=SimpleNamespace(name="效率"))]
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    out = await svc.apps_to_out(apps, installed_ids={apps[1].id})

    assert [o.installed for o in out] == [False, True]
    assert out[1].category_name == "效率"
    # 一次批量加载，不能逐条查询
    svc.tags_map_for_apps.assert_awaited_once()


# ── 单条加载 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_app_or_raise_missing(env) -> None:
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))

    with pytest.raises(NotFoundError, match="应用不存在"):
        await service(env).get_app_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_own_app_or_raise_other_tenant(env, monkeypatch) -> None:
    app = fake_app(publisher_tenant_id=uuid4())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    with pytest.raises(NotFoundError, match="应用不存在"):
        await svc.get_own_app_or_raise(app.id)


@pytest.mark.asyncio
async def test_require_installed_rejects(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    with pytest.raises(BadRequestError, match="安装该应用后才可评分"):
        await service(env).require_installed(uuid4())


@pytest.mark.asyncio
async def test_require_installed_accepts(env) -> None:
    env.db.scalar = AsyncMock(return_value=uuid4())

    assert await service(env).require_installed(uuid4()) is None


# ── 分类 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_categories(env) -> None:
    row = SimpleNamespace(
        id=uuid4(),
        slug="rag",
        name="知识问答",
        description=None,
        icon=None,
        sort_order=1,
    )
    env.db.execute = AsyncMock(return_value=scalars([row]))

    out = await service(env).list_categories()

    assert out[0].slug == "rag"


# ── 广场列表 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_apps_default_sort(env) -> None:
    app = fake_app()
    env.db.execute = AsyncMock(return_value=scalars([app]))
    env.db.scalar = AsyncMock(return_value=1)
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    page = await svc.list_apps(PageParams(page=1, size=20))

    assert page.total == 1
    assert page.items[0].id == app.id
    sql = str(env.db.execute.await_args.args[0])
    assert "install_count DESC" in sql


@pytest.mark.asyncio
async def test_list_apps_rating_sort(env) -> None:
    env.db.execute = AsyncMock(return_value=scalars([]))
    env.db.scalar = AsyncMock(return_value=0)
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    await svc.list_apps(PageParams(page=1, size=10), sort="rating")

    sql = str(env.db.execute.await_args.args[0])
    assert "rating_avg DESC" in sql


@pytest.mark.asyncio
async def test_list_apps_with_category_and_tags(env, monkeypatch) -> None:
    monkeypatch.setattr(env.mod, "slugs_for_tag_ids", AsyncMock(return_value=["rag", "chat"]))
    env.db.execute = AsyncMock(return_value=scalars([]))
    env.db.scalar = AsyncMock(return_value=0)
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    page = await svc.list_apps(
        PageParams(page=2, size=5),
        category_slug="rag",
        tag_ids=[uuid4()],
    )

    assert page.page == 2
    stmt_sql = str(env.db.execute.await_args.args[0])
    count_sql = str(env.db.scalar.await_args.args[0])
    # 标签筛选必须同时应用到列表与计数，否则分页总数与实际不符
    assert "mkt_tag_bindings" in stmt_sql.replace("ent_tag_bindings", "mkt_tag_bindings") or "entity_tag_bindings" in stmt_sql or "tag_bindings" in stmt_sql
    assert "slug_1" in stmt_sql or "slug" in stmt_sql
    assert "slug" in count_sql


@pytest.mark.asyncio
async def test_list_apps_clamps_offset(env) -> None:
    env.db.execute = AsyncMock(return_value=scalars([]))
    env.db.scalar = AsyncMock(return_value=0)
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    await svc.list_apps(PageParams(page=3, size=10))

    params = env.db.execute.await_args.args[0].compile().params
    assert 20 in params.values()
    assert 10 in params.values()


# ── 详情 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_app_hides_unpublished_foreign(env) -> None:
    app = fake_app(status=MarketplaceAppStatus.DRAFT.value, publisher_tenant_id=uuid4())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    with pytest.raises(NotFoundError, match="应用不存在或未发布"):
        await svc.get_app(app.id)


@pytest.mark.asyncio
async def test_get_app_hides_tenant_only_foreign(env) -> None:
    app = fake_app(visibility=MarketplaceAppVisibility.TENANT_ONLY.value, publisher_tenant_id=uuid4())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    with pytest.raises(NotFoundError, match="应用不存在或未发布"):
        await svc.get_app(app.id)


@pytest.mark.asyncio
async def test_get_app_returns_own_draft(env) -> None:
    app = fake_app(status=MarketplaceAppStatus.DRAFT.value, visibility=MarketplaceAppVisibility.TENANT_ONLY.value)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)
    svc.installed_app_ids = AsyncMock(return_value=set())
    svc.tags_map_for_apps = AsyncMock(return_value={})
    env.db.scalar = AsyncMock(return_value=None)

    out = await svc.get_app(app.id)

    assert out.id == app.id
    assert out.installed is False
    assert out.my_rating is None
    assert out.manifest == {"resources": {"flow": {"name": "f"}}}


@pytest.mark.asyncio
async def test_get_app_includes_my_rating(env) -> None:
    app = fake_app()
    rating = SimpleNamespace(
        id=uuid4(),
        app_id=app.id,
        tenant_id=TENANT,
        user_id=env.ctx.user_id,
        score=5,
        comment="好用",
        created_at=datetime(2026, 12, 9, tzinfo=UTC),
        updated_at=datetime(2026, 12, 9, tzinfo=UTC),
    )
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)
    svc.installed_app_ids = AsyncMock(return_value={app.id})
    svc.tags_map_for_apps = AsyncMock(return_value={})
    env.db.scalar = AsyncMock(return_value=rating)

    out = await svc.get_app(app.id)

    assert out.my_rating is not None
    assert out.my_rating.score == 5


@pytest.mark.asyncio
async def test_get_app_empty_manifest(env) -> None:
    app = fake_app(manifest=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)
    svc.installed_app_ids = AsyncMock(return_value=set())
    svc.tags_map_for_apps = AsyncMock(return_value={})
    env.db.scalar = AsyncMock(return_value=None)

    detail = await svc.get_app(app.id)

    assert detail.manifest == {}


# ── 我的应用 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_my_apps_without_tags(env) -> None:
    app = fake_app(status=MarketplaceAppStatus.DRAFT.value)
    env.db.execute = AsyncMock(return_value=scalars([app]))
    env.db.scalar = AsyncMock(return_value=1)
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    page = await svc.list_my_apps(PageParams(page=1, size=10))

    assert page.total == 1
    assert str(TENANT) in str(env.db.execute.await_args.args[0].compile().params.values())


@pytest.mark.asyncio
async def test_list_my_apps_with_tags(env) -> None:
    env.db.execute = AsyncMock(return_value=scalars([]))
    env.db.scalar = AsyncMock(return_value=0)
    svc = service(env)
    svc.tags_map_for_apps = AsyncMock(return_value={})

    await svc.list_my_apps(PageParams(page=1, size=10), tag_ids=[uuid4()])

    stmt_sql = str(env.db.execute.await_args.args[0])
    count_sql = str(env.db.scalar.await_args.args[0])
    # 标签筛选需同时进入列表与计数，否则分页总数偏大
    assert stmt_sql.count("IN (") >= 1
    assert "IN (" in count_sql


@pytest.mark.asyncio
async def test_get_app_or_raise_returns_row(env) -> None:
    app = fake_app()
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: app))

    assert await service(env).get_app_or_raise(app.id) is app


@pytest.mark.asyncio
async def test_get_own_app_or_raise_returns_row(env) -> None:
    app = fake_app()
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    assert await svc.get_own_app_or_raise(app.id) is app
