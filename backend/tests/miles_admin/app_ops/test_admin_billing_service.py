"""运营端计费服务（``AdminBillingService``）边界与覆盖测试。

加固点：
1. 套餐编码唯一约束 ``uk_adm_billing_plans_code``：创建前查重，避免 IntegrityError 500。
2. ``update_plan`` 显式 ``null`` 字段原样写入 NOT NULL 列会 500，现剔除且保留可空描述。
3. 价格/配额负数或价格超出 Numeric(12,2) 映射 400；名称/编码长度越界映射 400。
4. 账单生成账期倒置映射 400。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.schemas.billing import (
    BillingPlanCreate,
    BillingPlanUpdate,
    TenantBillStatusUpdate,
)
from miles_admin.app_ops.services.billing import AdminBillingService
from miles_admin.models import BillStatus
from miles_common.exceptions import BadRequestError, ConflictError, NotFoundError
from miles_common.schema import PageParams, PageResult


def _plan(**over):
    data = {
        "id": uuid4(),
        "code": "pro",
        "name": "专业版",
        "description": None,
        "price_monthly": Decimal("99.00"),
        "max_knowledge_bases": 10,
        "max_storage_mb": 10240,
        "max_tokens_monthly": 1_000_000,
        "max_agents": 20,
        "max_flows": 20,
        "is_active": True,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _bill(**over):
    data = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "plan_id": None,
        "period_start": date(2026, 1, 1),
        "period_end": date(2026, 1, 31),
        "amount": Decimal("99.00"),
        "status": BillStatus.ISSUED,
        "tokens_used": Decimal("123"),
        "storage_used_mb": 10,
        "created_at": datetime.now(UTC),
        "line_items": [],
    }
    data.update(over)
    return SimpleNamespace(**data)


def _line_item(**over):
    data = {
        "id": uuid4(),
        "item_type": "subscription",
        "description": "套餐 pro",
        "quantity": Decimal("1"),
        "unit_price": Decimal("99.00"),
        "amount": Decimal("99.00"),
    }
    data.update(over)
    return SimpleNamespace(**data)


def _service():
    db = AsyncMock()
    svc = AdminBillingService(db)
    svc.plans = AsyncMock()
    svc.bills = AsyncMock()
    svc.tenants = AsyncMock()
    return svc, db


# ------------------------------------------------------------------ 套餐


@pytest.mark.asyncio
async def test_list_plans_maps_rows_ordered():
    svc, _ = _service()
    svc.plans.list_ordered = AsyncMock(return_value=[_plan(code="a"), _plan(code="b")])

    out = await svc.list_plans()

    assert [p.code for p in out] == ["a", "b"]


@pytest.mark.asyncio
async def test_get_plan_delegates_and_maps():
    svc, _ = _service()
    plan = _plan()
    svc.plans.get_by_id_or_raise = AsyncMock(return_value=plan)

    out = await svc.get_plan(plan.id)

    assert out.id == plan.id and out.code == "pro"
    svc.plans.get_by_id_or_raise.assert_awaited_once_with(plan.id, label="套餐不存在")


@pytest.mark.asyncio
async def test_create_plan_normalizes_fields_and_refreshes():
    svc, db = _service()
    db.add = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    created = _plan(code="pro", name="专业版", price_monthly=Decimal("0"))
    svc.plans.create = AsyncMock(return_value=created)
    db.refresh = AsyncMock()

    out = await svc.create_plan(
        BillingPlanCreate(
            code="  pro  ",
            name="  专业版  ",
            description="d",
            price_monthly=Decimal("0"),
            max_knowledge_bases=0,
            max_storage_mb=0,
            max_tokens_monthly=0,
            max_agents=0,
            max_flows=0,
        )
    )

    assert out.code == "pro"
    kwargs = svc.plans.create.await_args.kwargs
    assert kwargs["code"] == "pro" and kwargs["name"] == "专业版"
    db.refresh.assert_awaited_once_with(created)


@pytest.mark.asyncio
async def test_create_plan_duplicate_code_conflicts_before_insert():
    svc, db = _service()
    db.scalar = AsyncMock(return_value=uuid4())
    svc.plans.create = AsyncMock()

    with pytest.raises(ConflictError, match="方案编码"):
        await svc.create_plan(BillingPlanCreate(code="pro", name="专业版"))

    svc.plans.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "name", "match"),
    [
        ("   ", "专业版", "方案编码不能为空"),
        ("x" * 65, "专业版", "方案编码不能超过"),
        ("pro", "   ", "方案名称不能为空"),
        ("pro", "x" * 129, "方案名称不能超过"),
    ],
)
async def test_create_plan_rejects_invalid_code_or_name(code, name, match):
    svc, db = _service()
    db.scalar = AsyncMock(return_value=None)
    svc.plans.create = AsyncMock()
    body = BillingPlanCreate.model_construct(
        code=code,
        name=name,
        description=None,
        price_monthly=Decimal("0"),
        max_knowledge_bases=0,
        max_storage_mb=0,
        max_tokens_monthly=0,
        max_agents=0,
        max_flows=0,
    )

    with pytest.raises(BadRequestError, match=match):
        await svc.create_plan(body)

    svc.plans.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"price_monthly": Decimal("-1")},
        {"price_monthly": Decimal("10000000000.00")},
        {"price_monthly": None},
        {"max_knowledge_bases": -1},
        {"max_storage_mb": -1},
        {"max_tokens_monthly": -1},
        {"max_agents": -1},
        {"max_flows": -1},
    ],
)
async def test_create_plan_rejects_invalid_numbers(overrides):
    svc, db = _service()
    db.scalar = AsyncMock(return_value=None)
    svc.plans.create = AsyncMock()
    base = {
        "code": "pro",
        "name": "专业版",
        "description": None,
        "price_monthly": Decimal("0"),
        "max_knowledge_bases": 0,
        "max_storage_mb": 0,
        "max_tokens_monthly": 0,
        "max_agents": 0,
        "max_flows": 0,
    }
    base.update(overrides)
    body = BillingPlanCreate.model_construct(**base)

    with pytest.raises(BadRequestError):
        await svc.create_plan(body)

    svc.plans.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_plan_strips_explicit_nulls_and_keeps_description():
    svc, _ = _service()
    plan = _plan()
    svc.plans.get_by_id_or_raise = AsyncMock(return_value=plan)
    svc.plans.update_fields = AsyncMock(return_value=plan)

    await svc.update_plan(plan.id, BillingPlanUpdate(name=" 新名 ", description=None, is_active=None))

    svc.plans.update_fields.assert_awaited_once_with(plan, {"name": "新名", "description": None})


@pytest.mark.asyncio
async def test_update_plan_validates_changed_fields():
    svc, _ = _service()
    plan = _plan()
    svc.plans.get_by_id_or_raise = AsyncMock(return_value=plan)
    svc.plans.update_fields = AsyncMock()

    with pytest.raises(BadRequestError, match="方案名称不能为空"):
        await svc.update_plan(plan.id, BillingPlanUpdate(name="  "))

    with pytest.raises(BadRequestError, match="月费价格不能为负数"):
        await svc.update_plan(plan.id, BillingPlanUpdate(price_monthly=Decimal("-0.01")))

    svc.plans.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_plan_missing_raises_not_found():
    svc, _ = _service()
    svc.plans.get_by_id_or_raise = AsyncMock(side_effect=NotFoundError("套餐不存在"))

    with pytest.raises(NotFoundError):
        await svc.update_plan(uuid4(), BillingPlanUpdate(name="x"))


# ------------------------------------------------------------------ 账单


@pytest.mark.asyncio
async def test_list_bills_with_filters_enriches_tenant_name():
    svc, _ = _service()
    bill = _bill()
    another = _bill(tenant_id=uuid4())
    svc.bills.list_page = AsyncMock(return_value=PageResult(items=[bill, another], total=2, page=1, size=10))
    svc.tenants.tenant_names_by_ids = AsyncMock(return_value={bill.tenant_id: "租户A", another.tenant_id: None})

    out = await svc.list_bills(PageParams(page=1, size=10), tenant_id=bill.tenant_id, status=BillStatus.PAID)

    filters = svc.bills.list_page.await_args.kwargs["filters"]
    assert len(filters) == 2
    assert out.total == 2
    assert out.items[0].tenant_name == "租户A" and out.items[0].tokens_used == 123
    assert out.items[1].tenant_name is None
    svc.tenants.tenant_names_by_ids.assert_awaited_once_with({bill.tenant_id, another.tenant_id})


@pytest.mark.asyncio
async def test_list_bills_without_filters():
    svc, _ = _service()
    svc.bills.list_page = AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10))
    svc.tenants.tenant_names_by_ids = AsyncMock(return_value={})

    out = await svc.list_bills(PageParams(page=1, size=10))

    assert out.items == []
    assert svc.bills.list_page.await_args.kwargs["filters"] == []


@pytest.mark.asyncio
async def test_get_bill_returns_detail_with_line_items():
    svc, _ = _service()
    bill = _bill(line_items=[_line_item()])
    svc.bills.get_with_line_items = AsyncMock(return_value=bill)
    tenant = SimpleNamespace(name="租户A")
    svc.tenants.get_by_id = AsyncMock(return_value=tenant)

    out = await svc.get_bill(bill.id)

    assert out.tenant_name == "租户A"
    assert len(out.line_items) == 1 and out.line_items[0].item_type == "subscription"


@pytest.mark.asyncio
async def test_get_bill_handles_missing_tenant():
    svc, _ = _service()
    bill = _bill(plan_id=uuid4())
    svc.bills.get_with_line_items = AsyncMock(return_value=bill)
    svc.tenants.get_by_id = AsyncMock(return_value=None)

    out = await svc.get_bill(bill.id)

    assert out.tenant_name is None and out.line_items == []


@pytest.mark.asyncio
async def test_get_bill_missing_raises_not_found():
    svc, _ = _service()
    svc.bills.get_with_line_items = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="账单不存在"):
        await svc.get_bill(uuid4())


@pytest.mark.asyncio
async def test_generate_bill_with_overages_appends_line_items():
    svc, db = _service()
    db.add = MagicMock()
    tenant_id = uuid4()
    plan_id = uuid4()
    tenant = SimpleNamespace(
        plan_id=plan_id,
        tokens_used_month=5000,
        max_tokens_monthly=1000,
        storage_used_mb=200,
        max_storage_mb=100,
    )
    svc.tenants.get_by_id_or_raise = AsyncMock(return_value=tenant)
    svc.plans.get_by_id = AsyncMock(return_value=SimpleNamespace(price_monthly=Decimal("99.00"), name="专业版"))
    created = _bill(tenant_id=tenant_id, plan_id=plan_id)
    svc.bills.create = AsyncMock(return_value=created)
    svc.get_bill = AsyncMock(return_value=SimpleNamespace(id=created.id, tenant_id=tenant_id))

    out = await svc.generate_bill(tenant_id, date(2026, 1, 1), date(2026, 1, 31))

    assert out.id == created.id
    create_kwargs = svc.bills.create.await_args.kwargs
    # base 99 + token 4000/1000*0.01=0.04 + storage 100*0.1=10
    assert create_kwargs["amount"] == Decimal("109.04")
    assert create_kwargs["status"] == BillStatus.ISSUED
    assert create_kwargs["tokens_used"] == 5000
    added = [call.args[0] for call in db.add.call_args_list]
    assert [item.item_type for item in added] == ["subscription", "token_overage", "storage_overage"]
    assert added[1].quantity == 4000
    assert added[2].quantity == 100
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_generate_bill_without_plan_or_overage_only_subscription():
    svc, db = _service()
    db.add = MagicMock()
    tenant_id = uuid4()
    tenant = SimpleNamespace(
        plan_id=None,
        tokens_used_month=0,
        max_tokens_monthly=1000,
        storage_used_mb=0,
        max_storage_mb=100,
    )
    svc.tenants.get_by_id_or_raise = AsyncMock(return_value=tenant)
    svc.plans.get_by_id = AsyncMock()
    created = _bill(tenant_id=tenant_id)
    svc.bills.create = AsyncMock(return_value=created)
    svc.get_bill = AsyncMock(return_value=SimpleNamespace(id=created.id))

    await svc.generate_bill(tenant_id, date(2026, 1, 1), date(2026, 1, 31))

    svc.plans.get_by_id.assert_not_awaited()
    create_kwargs = svc.bills.create.await_args.kwargs
    assert create_kwargs["amount"] == Decimal("0")
    added = [call.args[0] for call in db.add.call_args_list]
    assert [item.item_type for item in added] == ["subscription"]
    assert added[0].description == "套餐 默认"


@pytest.mark.asyncio
async def test_generate_bill_rejects_inverted_period():
    svc, _ = _service()
    svc.tenants.get_by_id_or_raise = AsyncMock()

    with pytest.raises(BadRequestError, match="账期结束日期不能早于开始日期"):
        await svc.generate_bill(uuid4(), date(2026, 2, 1), date(2026, 1, 1))

    svc.tenants.get_by_id_or_raise.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_bill_status_only_allows_paid_or_void():
    svc, _ = _service()
    svc.bills.get_by_id_or_raise = AsyncMock()

    with pytest.raises(BadRequestError, match="仅支持标记为 paid 或 void"):
        await svc.update_bill_status(uuid4(), TenantBillStatusUpdate(status=BillStatus.ISSUED))

    svc.bills.get_by_id_or_raise.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_bill_status_rejects_finalized_bill():
    svc, _ = _service()
    bill = _bill(status=BillStatus.PAID)
    svc.bills.get_by_id_or_raise = AsyncMock(return_value=bill)

    with pytest.raises(BadRequestError, match="当前状态不可变更"):
        await svc.update_bill_status(bill.id, TenantBillStatusUpdate(status=BillStatus.VOID))


@pytest.mark.asyncio
async def test_update_bill_status_success_flushes_and_returns_detail():
    svc, db = _service()
    bill = _bill(status=BillStatus.ISSUED)
    svc.bills.get_by_id_or_raise = AsyncMock(return_value=bill)
    svc.get_bill = AsyncMock(return_value=SimpleNamespace(status=BillStatus.VOID))

    out = await svc.update_bill_status(bill.id, TenantBillStatusUpdate(status=BillStatus.VOID))

    assert bill.status == BillStatus.VOID
    db.flush.assert_awaited_once()
    assert out.status == BillStatus.VOID
