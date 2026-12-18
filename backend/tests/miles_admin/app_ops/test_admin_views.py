"""运营端视图层（``app_ops/views/*``）路由分发与覆盖测试。

覆盖 6 个视图模块：admins / billing / tenants / risk / marketplace_review / model_catalog。
均为薄壳：校验参数透传、响应包装与审计写入（动作名/资源/详情），不重复服务层断言。
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.schemas.admin import (
    AdminResetPasswordRequest,
    PlatformAdminCreate,
    PlatformAdminUpdate,
)
from miles_admin.app_ops.schemas.enums import BillStatus
from miles_admin.app_ops.schemas.model_catalog import (
    ModelCatalogCreate,
    ModelCatalogImportBody,
    ModelCatalogImportItem,
    ModelCatalogUpdate,
)
from miles_admin.app_ops.schemas.risk import IpBlacklistCreate, RateLimitRuleCreate, RateLimitRuleUpdate
from miles_admin.app_ops.schemas.tenant import AdminTenantCreate, AdminTenantUpdate, TenantQuotaUpdate
from miles_admin.app_ops.views import admins as admins_view
from miles_admin.app_ops.views import billing as billing_view
from miles_admin.app_ops.views import marketplace_review as review_view
from miles_admin.app_ops.views import model_catalog as catalog_view
from miles_admin.app_ops.views import risk as risk_view
from miles_admin.app_ops.views import tenants as tenants_view
from miles_admin.app_sys.deps import AdminContext
from miles_common.schema import PageParams, PageResult

ADMIN_ID = uuid4()
CTX = AdminContext(admin_id=ADMIN_ID, username="ops1", role="super_admin")
PAGE = PageParams(page=1, size=10)
REQUEST = SimpleNamespace()


def _page_result(items=None):
    rows = items if items is not None else []
    return PageResult(items=rows, total=len(rows), page=1, size=10)


@pytest.fixture
def audit(monkeypatch):
    """统一打桩各视图模块里的 ``write_audit_log``。"""
    mocks = {}

    def _patch(module):
        mock = AsyncMock()
        monkeypatch.setattr(module, "write_audit_log", mock)
        mocks[module.__name__] = mock
        return mock

    return _patch


def _stub_service(monkeypatch, module, name, **methods):
    svc = SimpleNamespace(**methods)
    monkeypatch.setattr(module, name, lambda db: svc)
    return svc


# ============================================================ admins views


@pytest.mark.asyncio
async def test_list_admins(monkeypatch):
    _stub_service(monkeypatch, admins_view, "AdminManagementService", list_admins=AsyncMock(return_value=_page_result(["a"])))

    resp = await admins_view.list_admins(params=PAGE, ctx=CTX, db=AsyncMock())

    assert resp.data.items == ["a"] and resp.data.total == 1


@pytest.mark.asyncio
async def test_create_admin_audits(monkeypatch, audit):
    admin = SimpleNamespace(id=uuid4(), username="new", role="ops")
    svc = _stub_service(monkeypatch, admins_view, "AdminManagementService", create_admin=AsyncMock(return_value=admin))
    audit_mock = audit(admins_view)

    resp = await admins_view.create_admin(PlatformAdminCreate(username="new", password="secret123"), REQUEST, ctx=CTX, db=AsyncMock())

    assert resp.data is admin
    svc.create_admin.assert_awaited_once()
    assert audit_mock.await_args.kwargs["action"] == "admin.create"
    assert audit_mock.await_args.kwargs["resource_id"] == str(admin.id)


@pytest.mark.asyncio
async def test_update_admin_audits_exclude_unset(monkeypatch, audit):
    admin_id = uuid4()
    admin = SimpleNamespace(id=admin_id)
    _stub_service(monkeypatch, admins_view, "AdminManagementService", update_admin=AsyncMock(return_value=admin))
    audit_mock = audit(admins_view)

    await admins_view.update_admin(
        admin_id,
        PlatformAdminUpdate(email="a@b.c"),
        REQUEST,
        ctx=CTX,
        db=AsyncMock(),
    )

    assert audit_mock.await_args.kwargs["action"] == "admin.update"
    assert audit_mock.await_args.kwargs["detail"] == {"email": "a@b.c"}


@pytest.mark.asyncio
async def test_disable_admin_returns_none(monkeypatch, audit):
    admin_id = uuid4()
    _stub_service(monkeypatch, admins_view, "AdminManagementService", disable_admin=AsyncMock())
    audit_mock = audit(admins_view)

    resp = await admins_view.disable_admin(admin_id, REQUEST, ctx=CTX, db=AsyncMock())

    assert resp.data is None
    assert audit_mock.await_args.kwargs["action"] == "admin.disable"


@pytest.mark.asyncio
async def test_reset_admin_password(monkeypatch, audit):
    admin_id = uuid4()
    _stub_service(monkeypatch, admins_view, "AdminManagementService", reset_password=AsyncMock())
    audit_mock = audit(admins_view)

    resp = await admins_view.reset_admin_password(
        admin_id,
        AdminResetPasswordRequest(new_password="secret123"),
        REQUEST,
        ctx=CTX,
        db=AsyncMock(),
    )

    assert "已重置" in resp.message
    assert audit_mock.await_args.kwargs["action"] == "admin.reset_password"


# ============================================================ billing views


@pytest.mark.asyncio
async def test_list_and_get_plans(monkeypatch):
    plan = SimpleNamespace(id=uuid4())
    svc = _stub_service(
        monkeypatch,
        billing_view,
        "AdminBillingService",
        list_plans=AsyncMock(return_value=[plan]),
        get_plan=AsyncMock(return_value=plan),
    )

    assert (await billing_view.list_plans(ctx=CTX, db=AsyncMock())).data == [plan]
    assert (await billing_view.get_plan(plan.id, ctx=CTX, db=AsyncMock())).data is plan
    svc.get_plan.assert_awaited_once_with(plan.id)


@pytest.mark.asyncio
async def test_create_and_update_plan_audit(monkeypatch, audit):
    plan = SimpleNamespace(id=uuid4())
    _stub_service(
        monkeypatch,
        billing_view,
        "AdminBillingService",
        create_plan=AsyncMock(return_value=plan),
        update_plan=AsyncMock(return_value=plan),
    )
    audit_mock = audit(billing_view)
    from miles_admin.app_ops.schemas.billing import BillingPlanCreate, BillingPlanUpdate

    await billing_view.create_plan(BillingPlanCreate(code="pro", name="专业版"), REQUEST, ctx=CTX, db=AsyncMock())
    await billing_view.update_plan(plan.id, BillingPlanUpdate(name="新版"), REQUEST, ctx=CTX, db=AsyncMock())

    actions = [c.kwargs["action"] for c in audit_mock.await_args_list]
    assert actions == ["plan.create", "plan.update"]


@pytest.mark.asyncio
async def test_list_and_get_bill(monkeypatch):
    bill_id = uuid4()
    bill = SimpleNamespace(id=bill_id, tenant_id=uuid4())
    svc = _stub_service(
        monkeypatch,
        billing_view,
        "AdminBillingService",
        list_bills=AsyncMock(return_value=_page_result([bill])),
        get_bill=AsyncMock(return_value=bill),
    )

    resp = await billing_view.list_bills(tenant_id=bill.tenant_id, status=BillStatus.ISSUED, params=PAGE, ctx=CTX, db=AsyncMock())
    assert resp.data.items == [bill]
    assert svc.list_bills.await_args.kwargs["tenant_id"] == bill.tenant_id
    assert svc.list_bills.await_args.kwargs["status"] == BillStatus.ISSUED

    assert (await billing_view.get_bill(bill_id, ctx=CTX, db=AsyncMock())).data is bill


@pytest.mark.asyncio
async def test_generate_bill_audits_with_tenant(monkeypatch, audit):
    tenant_id = uuid4()
    bill = SimpleNamespace(id=uuid4(), tenant_id=tenant_id)
    svc = _stub_service(monkeypatch, billing_view, "AdminBillingService", generate_bill=AsyncMock(return_value=bill))
    audit_mock = audit(billing_view)

    await billing_view.generate_bill(
        tenant_id=tenant_id,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        request=REQUEST,
        ctx=CTX,
        db=AsyncMock(),
    )

    svc.generate_bill.assert_awaited_once_with(tenant_id, date(2026, 1, 1), date(2026, 1, 31))
    assert audit_mock.await_args.kwargs["action"] == "bill.generate"
    assert audit_mock.await_args.kwargs["tenant_id"] == tenant_id


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "action"), [(BillStatus.PAID, "bill.paid"), (BillStatus.VOID, "bill.void")])
async def test_update_bill_status_audit_action(monkeypatch, audit, status, action):
    from miles_admin.app_ops.schemas.billing import TenantBillStatusUpdate

    bill = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), status=status)
    _stub_service(monkeypatch, billing_view, "AdminBillingService", update_bill_status=AsyncMock(return_value=bill))
    audit_mock = audit(billing_view)

    await billing_view.update_bill_status(bill.id, TenantBillStatusUpdate(status=status), REQUEST, ctx=CTX, db=AsyncMock())

    assert audit_mock.await_args.kwargs["action"] == action
    assert audit_mock.await_args.kwargs["tenant_id"] == bill.tenant_id


# ============================================================ tenants views


@pytest.mark.asyncio
async def test_list_tenants_passes_filters(monkeypatch):
    from miles_common.schemas.api_enums import TenantStatus

    svc = _stub_service(monkeypatch, tenants_view, "AdminTenantService", list_tenants=AsyncMock(return_value=_page_result(["t"])))

    resp = await tenants_view.list_tenants(
        status=TenantStatus.ACTIVE,
        plan_id=uuid4(),
        is_active=True,
        params=PAGE,
        ctx=CTX,
        db=AsyncMock(),
    )

    assert resp.data.items == ["t"]
    assert svc.list_tenants.await_args.kwargs["status"] == TenantStatus.ACTIVE


@pytest.mark.asyncio
async def test_create_tenant_audits_full_body(monkeypatch, audit):
    tenant = SimpleNamespace(id=uuid4())
    _stub_service(monkeypatch, tenants_view, "AdminTenantService", create_tenant=AsyncMock(return_value=tenant))
    audit_mock = audit(tenants_view)

    await tenants_view.create_tenant(AdminTenantCreate(name="租户A"), REQUEST, ctx=CTX, db=AsyncMock())

    kwargs = audit_mock.await_args.kwargs
    assert kwargs["action"] == "tenant.create"
    assert kwargs["tenant_id"] == tenant.id
    assert kwargs["detail"]["name"] == "租户A"


@pytest.mark.asyncio
async def test_get_tenant_usage_and_detail(monkeypatch):
    tid = uuid4()
    svc = _stub_service(
        monkeypatch,
        tenants_view,
        "AdminTenantService",
        get_tenant_usage=AsyncMock(return_value={"kb": 1}),
        get_tenant_detail=AsyncMock(return_value={"id": str(tid)}),
    )

    assert (await tenants_view.get_tenant_usage(tid, ctx=CTX, db=AsyncMock())).data == {"kb": 1}
    assert (await tenants_view.get_tenant(tid, ctx=CTX, db=AsyncMock())).data == {"id": str(tid)}
    svc.get_tenant_detail.assert_awaited_once_with(tid)


@pytest.mark.asyncio
async def test_update_tenant_and_quota_audit(monkeypatch, audit):
    tid = uuid4()
    tenant = SimpleNamespace(id=tid)
    _stub_service(
        monkeypatch,
        tenants_view,
        "AdminTenantService",
        update_tenant=AsyncMock(return_value=tenant),
        update_quota=AsyncMock(return_value=tenant),
    )
    audit_mock = audit(tenants_view)

    await tenants_view.update_tenant(tid, AdminTenantUpdate(name="新名"), REQUEST, ctx=CTX, db=AsyncMock())
    await tenants_view.update_quota(tid, TenantQuotaUpdate(max_agents=5), REQUEST, ctx=CTX, db=AsyncMock())

    actions = [c.kwargs["action"] for c in audit_mock.await_args_list]
    assert actions == ["tenant.update", "tenant.quota"]
    assert audit_mock.await_args_list[0].kwargs["detail"] == {"name": "新名"}
    assert audit_mock.await_args_list[1].kwargs["detail"] == {"max_agents": 5}


@pytest.mark.asyncio
async def test_delete_tenant_audits(monkeypatch, audit):
    tid = uuid4()
    _stub_service(monkeypatch, tenants_view, "AdminTenantService", delete_tenant=AsyncMock())
    audit_mock = audit(tenants_view)

    resp = await tenants_view.delete_tenant(tid, REQUEST, ctx=CTX, db=AsyncMock())

    assert resp.data is None
    assert audit_mock.await_args.kwargs["action"] == "tenant.delete"


# ============================================================ risk views


@pytest.mark.asyncio
async def test_list_risk_events_passes_filters(monkeypatch):
    from miles_admin.app_ops.schemas.enums import RiskSeverity

    svc = _stub_service(monkeypatch, risk_view, "AdminRiskService", list_risk_events=AsyncMock(return_value=_page_result(["e"])))

    resp = await risk_view.list_risk(severity=RiskSeverity.HIGH, resolved=True, params=PAGE, ctx=CTX, db=AsyncMock())

    assert resp.data.items == ["e"]
    assert svc.list_risk_events.await_args.kwargs["severity"] == RiskSeverity.HIGH
    assert svc.list_risk_events.await_args.kwargs["resolved"] is True


@pytest.mark.asyncio
async def test_resolve_risk_audits(monkeypatch, audit):
    event_id = uuid4()
    _stub_service(monkeypatch, risk_view, "AdminRiskService", resolve_risk=AsyncMock(return_value={"id": str(event_id)}))
    audit_mock = audit(risk_view)

    await risk_view.resolve_risk(event_id, REQUEST, ctx=CTX, db=AsyncMock())

    assert audit_mock.await_args.kwargs["detail"] == {"event_id": str(event_id)}


@pytest.mark.asyncio
async def test_list_ips_and_add_ip(monkeypatch, audit):
    row = SimpleNamespace(id=uuid4())
    svc = _stub_service(
        monkeypatch,
        risk_view,
        "AdminRiskService",
        list_ip_blacklist=AsyncMock(return_value=_page_result([row])),
        add_ip_blacklist=AsyncMock(return_value=row),
    )
    audit_mock = audit(risk_view)

    assert (await risk_view.list_ips(params=PAGE, ctx=CTX, db=AsyncMock())).data.items == [row]
    await risk_view.add_ip(IpBlacklistCreate(ip_address="1.1.1.1"), REQUEST, ctx=CTX, db=AsyncMock())

    svc.add_ip_blacklist.assert_awaited_once()
    assert audit_mock.await_args.kwargs["detail"] == {"ip_address": "1.1.1.1", "reason": None}


@pytest.mark.asyncio
async def test_toggle_ip_audits(monkeypatch, audit):
    ip_id = uuid4()
    _stub_service(monkeypatch, risk_view, "AdminRiskService", toggle_ip=AsyncMock(return_value={"is_active": False}))
    audit_mock = audit(risk_view)

    await risk_view.toggle_ip(ip_id, False, REQUEST, ctx=CTX, db=AsyncMock())

    assert audit_mock.await_args.kwargs["detail"] == {"ip_id": str(ip_id), "is_active": False}


@pytest.mark.asyncio
async def test_rate_limit_views(monkeypatch, audit):
    rule = SimpleNamespace(id=uuid4())
    svc = _stub_service(
        monkeypatch,
        risk_view,
        "AdminRiskService",
        list_rate_limits=AsyncMock(return_value=_page_result([rule])),
        create_rate_limit=AsyncMock(return_value=rule),
        update_rate_limit=AsyncMock(return_value=rule),
    )
    audit_mock = audit(risk_view)

    assert (await risk_view.list_rate_limits(params=PAGE, ctx=CTX, db=AsyncMock())).data.items == [rule]
    await risk_view.create_rate_limit(RateLimitRuleCreate(name="r", path_pattern="/api/**"), REQUEST, ctx=CTX, db=AsyncMock())
    await risk_view.patch_rate_limit(rule.id, RateLimitRuleUpdate(limit_per_minute=5), REQUEST, ctx=CTX, db=AsyncMock())

    svc.update_rate_limit.assert_awaited_once()
    actions = [c.kwargs["action"] for c in audit_mock.await_args_list]
    assert actions == ["risk.rule.create", "risk.rule.update"]
    assert audit_mock.await_args_list[1].kwargs["detail"] == {"rule_id": str(rule.id), "limit_per_minute": 5}


# ============================================================ marketplace_review views


@pytest.mark.asyncio
async def test_marketplace_review_views(monkeypatch, audit):
    app_id = uuid4()
    app = SimpleNamespace(id=app_id)
    svc = SimpleNamespace(
        list_pending=AsyncMock(return_value=_page_result([app])),
        get_app_detail=AsyncMock(return_value={"id": str(app_id)}),
        approve=AsyncMock(return_value=app),
        reject=AsyncMock(return_value=app),
    )
    monkeypatch.setattr(review_view, "AdminMarketplaceReviewService", lambda db: svc)
    audit_mock = audit(review_view)

    assert (await review_view.list_pending_marketplace_apps(params=PAGE, ctx=CTX, db=AsyncMock())).data.items == [app]
    assert (await review_view.get_marketplace_app_for_review(app_id, ctx=CTX, db=AsyncMock())).data == {"id": str(app_id)}

    from miles_common.schemas.marketplace import AppReviewBody

    await review_view.approve_marketplace_app(app_id, REQUEST, ctx=CTX, db=AsyncMock())
    await review_view.reject_marketplace_app(app_id, AppReviewBody(note="资料不全"), REQUEST, ctx=CTX, db=AsyncMock())

    svc.approve.assert_awaited_once_with(app_id, admin_id=ADMIN_ID)
    svc.reject.assert_awaited_once_with(app_id, admin_id=ADMIN_ID, note="资料不全")
    actions = [c.kwargs["action"] for c in audit_mock.await_args_list]
    assert actions == ["marketplace.approve", "marketplace.reject"]
    assert audit_mock.await_args_list[1].kwargs["detail"] == {"note": "资料不全"}


@pytest.mark.asyncio
async def test_marketplace_review_mode_view(monkeypatch):
    from miles_portal.marketplace import review_config

    monkeypatch.setattr(review_config, "get_marketplace_review_mode", AsyncMock(return_value="platform"))

    resp = await review_view.marketplace_review_mode(ctx=CTX, db=AsyncMock())

    assert resp.data == {"review_mode": "platform"}


# ============================================================ model_catalog views


def _catalog_stub(monkeypatch):
    model = SimpleNamespace(id=uuid4(), model_code="deepseek-chat", name="DeepSeek")
    import_result = SimpleNamespace(created=1, updated=2, skipped=0, errors=[])
    return _stub_service(
        monkeypatch,
        catalog_view,
        "AdminModelCatalogService",
        list_catalog=AsyncMock(return_value=_page_result([model])),
        create=AsyncMock(return_value=model),
        import_catalog=AsyncMock(return_value=import_result),
        get=AsyncMock(return_value=model),
        reference_counts=AsyncMock(return_value={"total": 0}),
        update=AsyncMock(return_value=model),
        publish=AsyncMock(return_value=model),
        deprecate=AsyncMock(return_value=model),
        delete=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_model_catalog_list_and_get(monkeypatch):
    svc = _catalog_stub(monkeypatch)
    model_id = uuid4()

    resp = await catalog_view.list_model_catalog(vendor="deepseek", publish_status="published", params=PAGE, ctx=CTX, db=AsyncMock())
    assert len(resp.data.items) == 1
    assert svc.list_catalog.await_args.kwargs == {"vendor": "deepseek", "publish_status": "published"}

    await catalog_view.get_model_catalog(model_id, ctx=CTX, db=AsyncMock())
    svc.get.assert_awaited_once_with(model_id)
    assert (await catalog_view.model_catalog_references(model_id, ctx=CTX, db=AsyncMock())).data == {"total": 0}


@pytest.mark.asyncio
async def test_model_catalog_create_and_import_audit(monkeypatch, audit):
    _catalog_stub(monkeypatch)
    audit_mock = audit(catalog_view)

    await catalog_view.create_model_catalog(
        ModelCatalogCreate(name="DeepSeek", model_name="deepseek-chat", model_code="deepseek-chat"),
        REQUEST,
        ctx=CTX,
        db=AsyncMock(),
    )
    body = ModelCatalogImportBody(items=[ModelCatalogImportItem(name="m", model_name="m", model_code="m")])
    await catalog_view.import_model_catalog(body, REQUEST, ctx=CTX, db=AsyncMock())

    assert audit_mock.await_args_list[0].kwargs["action"] == "model.create"
    assert audit_mock.await_args_list[1].kwargs["detail"] == {"created": 1, "updated": 2, "skipped": 0, "error_count": 0}


@pytest.mark.asyncio
async def test_model_catalog_update_publish_deprecate_delete(monkeypatch, audit):
    svc = _catalog_stub(monkeypatch)
    audit_mock = audit(catalog_view)
    model_id = uuid4()

    await catalog_view.update_model_catalog(model_id, ModelCatalogUpdate(name="新名"), REQUEST, ctx=CTX, db=AsyncMock())
    await catalog_view.publish_model_catalog(model_id, REQUEST, ctx=CTX, db=AsyncMock())
    await catalog_view.deprecate_model_catalog(model_id, request=REQUEST, force=True, ctx=CTX, db=AsyncMock())
    resp = await catalog_view.delete_model_catalog(model_id, REQUEST, ctx=CTX, db=AsyncMock())

    svc.deprecate.assert_awaited_once_with(model_id, force=True)
    svc.delete.assert_awaited_once_with(model_id)
    assert resp.message == "已删除"
    actions = [c.kwargs["action"] for c in audit_mock.await_args_list]
    assert actions == ["model.update", "model.publish", "model.deprecate", "model.delete"]
    assert audit_mock.await_args_list[0].kwargs["detail"] == {"name": "新名"}
    assert audit_mock.await_args_list[2].kwargs["detail"] == {"force": True}
