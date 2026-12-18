"""运营控制台聚合统计、分类视图、审计视图与余下仓储测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.repositories import billing as billing_repo
from miles_admin.app_ops.schemas.dashboard import AdminDashboardSummaryOut
from miles_admin.app_ops.services.dashboard import AdminDashboardService
from miles_admin.app_ops.views import audit as audit_view
from miles_admin.app_ops.views import dashboard as dashboard_view
from miles_admin.app_ops.views import marketplace_categories as mc_view
from miles_admin.app_ops.views import sys_categories as sc_view
from miles_admin.app_sys.deps import AdminContext
from miles_admin.app_sys.repositories.admin import PlatformAdminRepository
from miles_common.schema import PageResult

CTX = AdminContext(admin_id=uuid4(), username="ops1", role="ops")


# ── dashboard service ────────────────────────────────────────


@pytest.mark.asyncio
async def test_dashboard_summary_aggregates_counts():
    db = AsyncMock()
    db.scalar = AsyncMock(side_effect=[12, 7, 3, None, 5, 8, 2])

    out = await AdminDashboardService(db).get_summary()

    assert out == AdminDashboardSummaryOut(
        tenants_total=12,
        tenants_active=7,
        risk_open=3,
        bills_total=0,
        bills_issued_month=5,
        audit_today=8,
        plans_active=2,
    )


# ── dashboard view ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_dashboard_view_calls_service(monkeypatch):
    summary = SimpleNamespace(tenants_total=1)
    svc = MagicMock()
    svc.get_summary = AsyncMock(return_value=summary)
    monkeypatch.setattr(dashboard_view, "AdminDashboardService", lambda db: svc)

    resp = await dashboard_view.dashboard_summary(ctx=CTX, db=AsyncMock())

    assert resp.data is summary
    svc.get_summary.assert_awaited_once()


# ── marketplace categories view ──────────────────────────────


@pytest.fixture
def mc_env(monkeypatch):
    svc = MagicMock()
    audit = AsyncMock()
    monkeypatch.setattr(mc_view, "AdminMarketplaceCategoryService", lambda db: svc)
    monkeypatch.setattr(mc_view, "write_audit_log", audit)
    return svc, audit


@pytest.mark.asyncio
async def test_marketplace_categories_view_crud(mc_env):
    svc, audit = mc_env
    svc.list_categories = AsyncMock(return_value=["c1"])
    row = SimpleNamespace(id=uuid4(), name="工具")
    svc.create = AsyncMock(return_value=row)
    svc.update = AsyncMock(return_value=row)
    svc.delete = AsyncMock()
    db = AsyncMock()
    request = SimpleNamespace()

    listed = await mc_view.list_marketplace_categories(ctx=CTX, db=db)
    assert listed.data == ["c1"]

    created = await mc_view.create_marketplace_category(SimpleNamespace(), request, ctx=CTX, db=db)
    assert created.data is row
    assert audit.await_args.kwargs["action"] == "marketplace_category.create"
    assert audit.await_args.kwargs["resource_id"] == str(row.id)
    assert audit.await_args.kwargs["detail"] == {"name": "工具"}

    body = MagicMock()
    body.model_dump = MagicMock(return_value={"name": "新名"})
    updated = await mc_view.update_marketplace_category(row.id, body, request, ctx=CTX, db=db)
    assert updated.data is row
    assert audit.await_args.kwargs["action"] == "marketplace_category.update"
    assert audit.await_args.kwargs["detail"] == {"name": "新名"}

    deleted = await mc_view.delete_marketplace_category(row.id, request, ctx=CTX, db=db)
    assert deleted.message == "已删除"
    assert audit.await_args.kwargs["action"] == "marketplace_category.delete"
    svc.delete.assert_awaited_once_with(row.id)


# ── sys categories view ──────────────────────────────────────


@pytest.fixture
def sc_env(monkeypatch):
    svc = MagicMock()
    audit = AsyncMock()
    monkeypatch.setattr(sc_view, "AdminSysCategoryService", lambda db: svc)
    monkeypatch.setattr(sc_view, "write_audit_log", audit)
    return svc, audit


@pytest.mark.asyncio
async def test_sys_categories_view_crud(sc_env):
    svc, audit = sc_env
    svc.list_by_domain = AsyncMock(return_value=["c1"])
    row = SimpleNamespace(id=uuid4(), name="工具")
    svc.create = AsyncMock(return_value=row)
    svc.update = AsyncMock(return_value=row)
    svc.delete = AsyncMock()
    db = AsyncMock()
    request = SimpleNamespace()

    listed = await sc_view.list_sys_categories(domain="agent", ctx=CTX, db=db)
    assert listed.data == ["c1"]
    svc.list_by_domain.assert_awaited_once_with("agent")

    created = await sc_view.create_sys_category(SimpleNamespace(), domain="agent", request=request, ctx=CTX, db=db)
    assert created.data is row
    assert audit.await_args.kwargs["action"] == "category.create"
    assert audit.await_args.kwargs["detail"] == {"domain": "agent", "name": "工具"}

    body = MagicMock()
    body.model_dump = MagicMock(return_value={"sort_order": 2})
    updated = await sc_view.update_sys_category(row.id, body, request, ctx=CTX, db=db)
    assert updated.data is row
    assert audit.await_args.kwargs["action"] == "category.update"
    assert audit.await_args.kwargs["detail"] == {"sort_order": 2}

    deleted = await sc_view.delete_sys_category(row.id, request, ctx=CTX, db=db)
    assert deleted.message == "已删除"
    assert audit.await_args.kwargs["action"] == "category.delete"
    svc.delete.assert_awaited_once_with(row.id)


# ── audit view ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_views_delegate_to_service(monkeypatch):
    svc = MagicMock()
    svc.get_meta = AsyncMock(return_value={"actions": ["a"]})
    page_result = PageResult(items=["x"], total=1, page=1, size=10)
    svc.list_audit_logs = AsyncMock(return_value=page_result)
    monkeypatch.setattr(audit_view, "AdminAuditService", lambda db: svc)
    db = AsyncMock()

    meta = await audit_view.audit_meta(ctx=CTX, db=db)
    assert meta.data == {"actions": ["a"]}

    admin_id, tenant_id = uuid4(), uuid4()
    params = object()
    resp = await audit_view.audit_logs(
        admin_id=admin_id,
        action="x.create",
        tenant_id=tenant_id,
        created_from="2026-01-01",
        created_to="2026-01-31",
        params=params,
        ctx=CTX,
        db=db,
    )
    assert resp.data.items == ["x"]
    svc.list_audit_logs.assert_awaited_once_with(
        params,
        admin_id=admin_id,
        action="x.create",
        tenant_id=tenant_id,
        created_from="2026-01-01",
        created_to="2026-01-31",
    )


# ── repositories ─────────────────────────────────────────────


def _scalars_result(rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


@pytest.mark.asyncio
async def test_billing_repositories_queries():
    plan = SimpleNamespace(id=uuid4())
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_result([plan]))
    repo = billing_repo.BillingPlanRepository(db)

    got = await repo.list_ordered()
    assert got == [plan]
    stmt = str(db.execute.await_args.args[0])
    assert "ORDER BY adm_billing_plans.price_monthly" in stmt

    bill = SimpleNamespace(id=uuid4())
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: bill))
    got_bill = await billing_repo.TenantBillRepository(db).get_with_line_items(bill.id)
    assert got_bill is bill
    assert "adm_tenant_bills.id = " in str(db.execute.await_args.args[0])

    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
    assert await billing_repo.TenantBillRepository(db).get_with_line_items(uuid4()) is None

    # 构造绑定模型即可覆盖空分支
    assert billing_repo.BillLineItemRepository(db).model.__name__ == "BillLineItem"


@pytest.mark.asyncio
async def test_platform_admin_repository_get_by_username():
    admin = SimpleNamespace(id=uuid4(), username="ops1")
    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: admin))

    got = await PlatformAdminRepository(db).get_by_username("ops1")

    assert got is admin
    assert "adm_admins.username = " in str(db.execute.await_args.args[0])
