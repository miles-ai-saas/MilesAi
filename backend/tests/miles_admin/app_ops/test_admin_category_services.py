"""运营端分类服务（应用市场分类 / sys_categories）边界与覆盖测试。

加固点：
1. 唯一索引钉死 slug（含软删行）：创建/改 slug 查重不能过滤 ``not_deleted``，
   否则同 slug 重建会在 INSERT 撞唯一约束变 500。
2. 名称/标识去空白后非空且不超过 64 字符；更新时显式 null 视为未修改。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.schemas.marketplace_category import (
    MarketplaceCategoryCreate,
    MarketplaceCategoryUpdate,
)
from miles_admin.app_ops.schemas.sys_category import (
    SysCategoryAdminCreate,
    SysCategoryAdminUpdate,
)
from miles_admin.app_ops.services.marketplace_category import AdminMarketplaceCategoryService
from miles_admin.app_ops.services.sys_category import AdminSysCategoryService
from miles_common.exceptions import BadRequestError, ConflictError, NotFoundError


def _scalars_all(rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


# =====================================================================
# 应用市场分类
# =====================================================================


def _mkt_row(**over):
    data = {
        "id": uuid4(),
        "name": "客服",
        "slug": "kefu",
        "sort_order": 0,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _mkt_service(db=None):
    db = db or AsyncMock()
    return AdminMarketplaceCategoryService(db), db


@pytest.mark.asyncio
async def test_mkt_list_categories_maps_counts_and_handles_none_count():
    db = AsyncMock()
    row_a = _mkt_row(slug="a")
    row_b = _mkt_row(slug="b")
    db.execute = AsyncMock(return_value=_scalars_all([row_a, row_b]))
    db.scalar = AsyncMock(side_effect=[3, None])
    svc, _ = _mkt_service(db)

    out = await svc.list_categories()

    assert [(c.slug, c.app_count) for c in out] == [("a", 3), ("b", 0)]
    sql = str(db.execute.await_args.args[0])
    assert "mkt_categories.deleted_at IS NULL" in sql


@pytest.mark.asyncio
async def test_mkt_create_uses_generated_slug_and_normalizes_name():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.flush = AsyncMock()
    db.add = MagicMock()

    async def _refresh(row):
        row.id = uuid4()

    db.refresh = AsyncMock(side_effect=_refresh)
    svc, _ = _mkt_service(db)

    out = await svc.create(MarketplaceCategoryCreate(name="  Customer Service  ", slug="  ", sort_order=2))

    assert out.name == "Customer Service"
    assert out.slug == "customer-service"
    assert out.app_count == 0
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_mkt_create_explicit_slug_stripped():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.flush = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock(side_effect=lambda row: setattr(row, "id", uuid4()))
    svc, _ = _mkt_service(db)

    out = await svc.create(MarketplaceCategoryCreate(name="客服", slug="  kefu  "))

    assert out.slug == "kefu"


@pytest.mark.asyncio
async def test_mkt_create_slug_uniqueness_query_includes_soft_deleted_rows():
    """查重 SQL 不得带 deleted_at 过滤（唯一索引覆盖软删行）。"""
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=uuid4())
    svc, _ = _mkt_service(db)

    with pytest.raises(ConflictError, match="分类标识"):
        await svc.create(MarketplaceCategoryCreate(name="客服", slug="kefu"))

    sql = str(db.scalar.await_args.args[0])
    assert "deleted_at" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "slug", "match"),
    [
        ("   ", None, "分类名称不能为空"),
        ("x" * 65, None, "分类名称不能超过"),
        ("客服", "s" * 65, "分类标识不能超过"),
    ],
)
async def test_mkt_create_rejects_invalid_fields(name, slug, match):
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    svc, _ = _mkt_service(db)
    body = MarketplaceCategoryCreate.model_construct(name=name, slug=slug, sort_order=0)

    with pytest.raises(BadRequestError, match=match):
        await svc.create(body)

    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_mkt_update_all_fields_and_counts_apps():
    db = AsyncMock()
    row = _mkt_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(side_effect=[None, 5])  # 首查 slug 唯一，再查应用数
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    svc, _ = _mkt_service(db)

    out = await svc.update(row.id, MarketplaceCategoryUpdate(name=" 新名 ", slug=" new-slug ", sort_order=9))

    assert row.name == "新名" and row.slug == "new-slug" and row.sort_order == 9
    assert out.app_count == 5
    sql = str(db.scalar.await_args_list[0].args[0])
    assert "deleted_at" not in sql
    assert "!=" in sql  # 排除自身


@pytest.mark.asyncio
async def test_mkt_update_ignores_explicit_nulls():
    db = AsyncMock()
    row = _mkt_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(return_value=0)
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    svc, _ = _mkt_service(db)

    await svc.update(row.id, MarketplaceCategoryUpdate(name=None, slug=None, sort_order=None))

    assert row.name == "客服" and row.slug == "kefu" and row.sort_order == 0
    assert db.scalar.await_count == 1  # 仅统计应用数，不做 slug 查重


@pytest.mark.asyncio
async def test_mkt_update_rejects_blank_or_long_fields():
    db = AsyncMock()
    row = _mkt_row()
    db.get = AsyncMock(return_value=row)
    svc, _ = _mkt_service(db)

    with pytest.raises(BadRequestError, match="分类名称不能为空"):
        await svc.update(row.id, MarketplaceCategoryUpdate(name="   "))
    with pytest.raises(BadRequestError, match="分类标识不能为空"):
        await svc.update(row.id, MarketplaceCategoryUpdate(slug="   "))
    with pytest.raises(BadRequestError, match="分类名称不能超过"):
        await svc.update(row.id, MarketplaceCategoryUpdate.model_construct(name="x" * 65, slug=None, sort_order=None))


@pytest.mark.asyncio
async def test_mkt_update_slug_conflict():
    db = AsyncMock()
    row = _mkt_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(return_value=uuid4())
    svc, _ = _mkt_service(db)

    with pytest.raises(ConflictError):
        await svc.update(row.id, MarketplaceCategoryUpdate(slug="dup"))


@pytest.mark.asyncio
async def test_mkt_get_or_raise_rejects_missing_or_deleted():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    svc, _ = _mkt_service(db)
    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc._get_or_raise(uuid4())

    db.get = AsyncMock(return_value=_mkt_row(deleted_at=datetime.now(UTC)))
    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc._get_or_raise(uuid4())


@pytest.mark.asyncio
async def test_mkt_delete_blocks_when_apps_referenced():
    db = AsyncMock()
    row = _mkt_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(return_value=2)
    db.flush = AsyncMock()
    svc, _ = _mkt_service(db)

    with pytest.raises(BadRequestError, match="仍有 2 个应用引用此分类"):
        await svc.delete(row.id)

    assert row.deleted_at is None
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_mkt_delete_soft_deletes_when_unused():
    db = AsyncMock()
    row = _mkt_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(return_value=0)
    db.flush = AsyncMock()
    svc, _ = _mkt_service(db)

    await svc.delete(row.id)

    assert row.deleted_at is not None
    db.flush.assert_awaited_once()


# =====================================================================
# sys_categories
# =====================================================================


def _sys_row(**over):
    data = {
        "id": uuid4(),
        "domain": "skill",
        "name": "客服",
        "slug": "kefu",
        "sort_order": 0,
        "is_system": True,
        "created_at": datetime.now(UTC),
        "updated_at": None,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _sys_service(db=None):
    db = db or AsyncMock()
    return AdminSysCategoryService(db), db


@pytest.mark.asyncio
async def test_sys_list_by_domain_normalizes_domain_and_filters_deleted():
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_all([_sys_row()]))
    svc, _ = _sys_service(db)

    out = await svc.list_by_domain("  SKILL ")

    assert [r.slug for r in out] == ["kefu"]
    sql = str(db.execute.await_args.args[0])
    assert "sys_categories.domain = :domain_1" in sql
    assert "sys_categories.deleted_at IS NULL" in sql
    assert "SELECT sys_categories.id," in sql or "domain" in sql


@pytest.mark.asyncio
async def test_sys_list_rejects_unknown_domain():
    svc, db = _sys_service()

    with pytest.raises(BadRequestError, match="不支持的 domain"):
        await svc.list_by_domain("unknown")

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_sys_create_generates_slug_and_normalizes():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.flush = AsyncMock()
    db.add = MagicMock()

    async def _refresh(row):
        row.id = uuid4()
        row.created_at = datetime.now(UTC)

    db.refresh = AsyncMock(side_effect=_refresh)
    svc, _ = _sys_service(db)

    out = await svc.create("skill", SysCategoryAdminCreate(name="  Customer Service  ", slug=None, sort_order=1))

    assert out.domain == "skill" and out.name == "Customer Service"
    assert out.slug == "customer-service" and out.is_system is True
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_sys_create_slug_uniqueness_query_includes_soft_deleted_rows():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=uuid4())
    svc, _ = _sys_service(db)

    with pytest.raises(ConflictError, match="分类标识"):
        await svc.create("skill", SysCategoryAdminCreate(name="客服", slug="kefu"))

    sql = str(db.scalar.await_args.args[0])
    assert "deleted_at" not in sql
    assert "sys_categories.domain = :domain_1" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "slug", "match"),
    [
        ("   ", None, "分类名称不能为空"),
        ("x" * 65, None, "分类名称不能超过"),
        ("客服", "s" * 65, "分类标识不能超过"),
    ],
)
async def test_sys_create_rejects_invalid_fields(name, slug, match):
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    svc, _ = _sys_service(db)
    body = SysCategoryAdminCreate.model_construct(name=name, slug=slug, sort_order=0)

    with pytest.raises(BadRequestError, match=match):
        await svc.create("skill", body)

    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_sys_update_updates_fields_and_checks_slug_in_same_domain():
    db = AsyncMock()
    row = _sys_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(return_value=None)
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    svc, _ = _sys_service(db)

    out = await svc.update(row.id, SysCategoryAdminUpdate(name=" 新名 ", slug=" new-slug ", sort_order=7))

    assert row.name == "新名" and row.slug == "new-slug" and row.sort_order == 7
    assert out.slug == "new-slug"
    sql = " ".join(str(arg) for arg in (db.scalar.await_args.args[0],))
    assert "deleted_at" not in sql
    assert "sys_categories.domain = :domain_1" in sql
    assert "!=" in sql


@pytest.mark.asyncio
async def test_sys_update_ignores_explicit_nulls():
    db = AsyncMock()
    row = _sys_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    svc, _ = _sys_service(db)

    await svc.update(row.id, SysCategoryAdminUpdate(name=None, slug=None, sort_order=None))

    assert row.name == "客服" and row.slug == "kefu" and row.sort_order == 0
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_sys_update_validates_and_conflicts():
    db = AsyncMock()
    row = _sys_row()
    db.get = AsyncMock(return_value=row)
    db.scalar = AsyncMock(return_value=uuid4())
    svc, _ = _sys_service(db)

    with pytest.raises(BadRequestError, match="分类名称不能为空"):
        await svc.update(row.id, SysCategoryAdminUpdate(name="   "))
    with pytest.raises(BadRequestError, match="分类标识不能为空"):
        await svc.update(row.id, SysCategoryAdminUpdate(slug="   "))
    with pytest.raises(ConflictError):
        await svc.update(row.id, SysCategoryAdminUpdate(slug="dup"))


@pytest.mark.asyncio
async def test_sys_get_or_raise_rejects_missing_or_deleted():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    svc, _ = _sys_service(db)
    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc._get_or_raise(uuid4())

    db.get = AsyncMock(return_value=_sys_row(deleted_at=datetime.now(UTC)))
    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc._get_or_raise(uuid4())


@pytest.mark.asyncio
async def test_sys_delete_soft_deletes():
    db = AsyncMock()
    row = _sys_row()
    db.get = AsyncMock(return_value=row)
    db.flush = AsyncMock()
    svc, _ = _sys_service(db)

    await svc.delete(row.id)

    assert row.deleted_at is not None
    db.flush.assert_awaited_once()
