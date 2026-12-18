"""运营端租户服务与仓储（``tenant.py``）边界与覆盖测试。

加固点：
1. 租户名称去空白后非空且不超过 128；创建/更新均以清洗后的名称做唯一校验。
2. ``update_tenant`` / ``update_quota`` 剔除 NOT NULL 列的显式 null（保留可空描述）；
   配额与用量字段不得为负，负值映射 400 而非落库异常。
3. 覆盖仓储 ``list_for_admin`` / ``plan_names_by_ids`` / ``tenant_names_by_ids`` /
   ``usage_counts`` 的过滤与默认值分支。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_admin.app_ops.repositories.tenant import AdminTenantRepository
from miles_admin.app_ops.schemas.tenant import (
    AdminTenantCreate,
    AdminTenantUpdate,
    TenantQuotaUpdate,
)
from miles_admin.app_ops.services.tenant import AdminTenantService
from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_core.models.platform.tenant import TenantStatus


def _tenant(**over):
    data = {
        "id": uuid4(),
        "name": "租户A",
        "description": None,
        "is_active": True,
        "status": TenantStatus.ACTIVE,
        "plan_id": None,
        "max_knowledge_bases": 10,
        "max_storage_mb": 10240,
        "max_tokens_monthly": 1_000_000,
        "max_agents": 20,
        "max_flows": 20,
        "tokens_used_month": 1234,
        "storage_used_mb": 50,
        "created_at": datetime.now(UTC),
    }
    data.update(over)
    return SimpleNamespace(**data)


def _plan(**over):
    data = {
        "id": uuid4(),
        "name": "专业版",
        "is_active": True,
        "max_knowledge_bases": 50,
        "max_storage_mb": 20480,
        "max_tokens_monthly": 5_000_000,
        "max_agents": 100,
        "max_flows": 100,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _service():
    db = AsyncMock()
    svc = AdminTenantService(db)
    svc.repo = AsyncMock()
    svc.plans = AsyncMock()
    return svc, db


def _scalars_all(rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


# ===================================================================== 服务层


@pytest.mark.asyncio
async def test_apply_plan_ignores_empty_plan_id():
    svc, _ = _service()
    tenant = _tenant()

    await svc._apply_plan(tenant, None)

    svc.plans.get_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_plan_missing_raises_not_found():
    svc, _ = _service()
    svc.plans.get_by_id = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="套餐不存在"):
        await svc._apply_plan(_tenant(), uuid4())


@pytest.mark.asyncio
async def test_apply_plan_inactive_raises_bad_request():
    svc, _ = _service()
    svc.plans.get_by_id = AsyncMock(return_value=_plan(is_active=False))

    with pytest.raises(BadRequestError, match="已停用"):
        await svc._apply_plan(_tenant(), uuid4())


@pytest.mark.asyncio
async def test_apply_plan_copies_quota_fields():
    svc, _ = _service()
    plan = _plan()
    svc.plans.get_by_id = AsyncMock(return_value=plan)
    tenant = _tenant()

    await svc._apply_plan(tenant, plan.id)

    assert tenant.plan_id == plan.id
    assert tenant.max_knowledge_bases == 50
    assert tenant.max_storage_mb == 20480
    assert tenant.max_tokens_monthly == 5_000_000
    assert tenant.max_agents == 100
    assert tenant.max_flows == 100


@pytest.mark.asyncio
async def test_plan_name_branches():
    svc, _ = _service()
    assert await svc._plan_name(None) is None

    plan_id = uuid4()
    svc.plans.get_by_id = AsyncMock(return_value=_plan(name="旗舰版"))
    assert await svc._plan_name(plan_id) == "旗舰版"

    svc.plans.get_by_id = AsyncMock(return_value=None)
    assert await svc._plan_name(plan_id) is None


@pytest.mark.asyncio
async def test_list_tenants_enriches_plan_names():
    svc, _ = _service()
    plan_id = uuid4()
    t1 = _tenant(plan_id=plan_id)
    t2 = _tenant(plan_id=None)
    svc.repo.list_for_admin = AsyncMock(return_value=PageResult(items=[t1, t2], total=2, page=1, size=10))
    svc.repo.plan_names_by_ids = AsyncMock(return_value={plan_id: "专业版"})

    out = await svc.list_tenants(PageParams(page=1, size=10), status=TenantStatus.ACTIVE, plan_id=plan_id, is_active=True)

    assert out.items[0].plan_name == "专业版"
    assert out.items[1].plan_name is None
    assert out.items[0].tokens_used_month == 1234
    svc.repo.plan_names_by_ids.assert_awaited_once_with({plan_id})


@pytest.mark.asyncio
async def test_create_tenant_normalizes_name_and_applies_plan():
    svc, db = _service()
    plan = _plan()
    tenant = _tenant(name="租户A", plan_id=plan.id)
    svc.repo.ensure_name_unique = AsyncMock()
    svc.repo.create = AsyncMock(return_value=tenant)
    svc.plans.get_by_id = AsyncMock(return_value=plan)

    out = await svc.create_tenant(AdminTenantCreate(name="  租户A  ", description="d", plan_id=plan.id))

    svc.repo.ensure_name_unique.assert_awaited_once_with("租户A")
    assert svc.repo.create.await_args.kwargs["name"] == "租户A"
    assert svc.repo.create.await_args.kwargs["is_active"] is True
    db.flush.assert_awaited_once()
    assert out.name == "租户A" and out.plan_name == "专业版"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "match"),
    [("   ", "租户名称不能为空"), ("x" * 129, "租户名称不能超过")],
)
async def test_create_tenant_rejects_invalid_name(raw, match):
    svc, _ = _service()
    svc.repo.ensure_name_unique = AsyncMock()
    body = AdminTenantCreate.model_construct(name=raw, description=None, plan_id=None, status=TenantStatus.ACTIVE)

    with pytest.raises(BadRequestError, match=match):
        await svc.create_tenant(body)

    svc.repo.ensure_name_unique.assert_not_awaited()


@pytest.mark.asyncio
async def test_usage_returns_counts_and_tokens():
    svc, _ = _service()
    counts = {
        "knowledge_bases": 1,
        "documents": 2,
        "agents": 3,
        "flows": 4,
        "users": 5,
        "storage_used_mb": 6,
    }
    svc.repo.usage_counts = AsyncMock(return_value=counts)
    svc.repo.get_by_id = AsyncMock(return_value=_tenant(tokens_used_month=999))

    out = await svc._usage(uuid4())

    assert out.knowledge_bases == 1 and out.documents == 2 and out.agents == 3
    assert out.flows == 4 and out.users == 5 and out.storage_used_mb == 6
    assert out.tokens_used_month == 999


@pytest.mark.asyncio
async def test_usage_handles_missing_tenant_as_zero_tokens():
    svc, _ = _service()
    svc.repo.usage_counts = AsyncMock(
        return_value={
            "knowledge_bases": 0,
            "documents": 0,
            "agents": 0,
            "flows": 0,
            "users": 0,
            "storage_used_mb": 0,
        }
    )
    svc.repo.get_by_id = AsyncMock(return_value=None)

    out = await svc._usage(uuid4())

    assert out.tokens_used_month == 0


@pytest.mark.asyncio
async def test_get_tenant_usage_checks_existence():
    svc, _ = _service()
    svc.repo.get_by_id_or_raise = AsyncMock(side_effect=NotFoundError("租户不存在"))

    with pytest.raises(NotFoundError, match="租户不存在"):
        await svc.get_tenant_usage(uuid4())


@pytest.mark.asyncio
async def test_get_tenant_usage_returns_usage():
    svc, _ = _service()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=_tenant())
    svc.repo.usage_counts = AsyncMock(
        return_value={
            "knowledge_bases": 1,
            "documents": 2,
            "agents": 3,
            "flows": 4,
            "users": 5,
            "storage_used_mb": 6,
        }
    )
    svc.repo.get_by_id = AsyncMock(return_value=_tenant(tokens_used_month=42))

    out = await svc.get_tenant_usage(uuid4())

    assert out.knowledge_bases == 1 and out.tokens_used_month == 42


@pytest.mark.asyncio
async def test_get_tenant_detail_writes_storage_usage_back():
    svc, db = _service()
    tenant = _tenant(storage_used_mb=0)
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=tenant)
    svc.repo.usage_counts = AsyncMock(
        return_value={
            "knowledge_bases": 1,
            "documents": 2,
            "agents": 3,
            "flows": 4,
            "users": 5,
            "storage_used_mb": 88,
        }
    )
    svc.repo.get_by_id = AsyncMock(return_value=tenant)
    svc.plans.get_by_id = AsyncMock(return_value=None)

    out = await svc.get_tenant_detail(tenant.id)

    assert tenant.storage_used_mb == 88
    assert out.storage_used_mb == 88 and out.usage.storage_used_mb == 88
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_tenant_strips_nulls_and_checks_name():
    svc, db = _service()
    tenant = _tenant()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=tenant)
    svc.repo.ensure_name_unique = AsyncMock()
    svc.repo.update_fields = AsyncMock(return_value=tenant)
    svc.plans.get_by_id = AsyncMock(return_value=None)

    body = AdminTenantUpdate.model_construct(
        _fields_set={"name", "description", "plan_id", "status", "is_active"},
        name="  新租户  ",
        description=None,
        plan_id=None,
        status=None,
        is_active=None,
        max_knowledge_bases=None,
        max_storage_mb=None,
        max_tokens_monthly=None,
        max_agents=None,
        max_flows=None,
    )

    await svc.update_tenant(tenant.id, body)

    svc.repo.ensure_name_unique.assert_awaited_once_with("新租户", exclude_id=tenant.id)
    svc.repo.update_fields.assert_awaited_once_with(tenant, {"name": "新租户", "description": None})
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_tenant_applies_plan_and_validates_quota():
    svc, db = _service()
    tenant = _tenant()
    plan = _plan()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=tenant)
    svc.repo.update_fields = AsyncMock(return_value=tenant)
    svc.plans.get_by_id = AsyncMock(return_value=plan)

    await svc.update_tenant(tenant.id, AdminTenantUpdate(plan_id=plan.id))

    assert tenant.plan_id == plan.id and tenant.max_agents == 100
    db.flush.assert_awaited()

    with pytest.raises(BadRequestError, match="不能为负数"):
        await svc.update_tenant(tenant.id, AdminTenantUpdate(max_storage_mb=-1))


@pytest.mark.asyncio
async def test_update_tenant_rejects_blank_name():
    svc, _ = _service()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=_tenant())
    svc.repo.ensure_name_unique = AsyncMock()

    with pytest.raises(BadRequestError, match="租户名称不能为空"):
        await svc.update_tenant(uuid4(), AdminTenantUpdate(name="   "))

    svc.repo.ensure_name_unique.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_quota_strips_nulls_and_rejects_negative():
    svc, db = _service()
    tenant = _tenant()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=tenant)
    svc.repo.update_fields = AsyncMock(return_value=tenant)

    body = TenantQuotaUpdate.model_construct(
        _fields_set={"max_tokens_monthly", "max_storage_mb", "max_knowledge_bases"},
        max_tokens_monthly=None,
        max_storage_mb=2048,
        max_knowledge_bases=None,
        max_agents=None,
        max_flows=None,
        tokens_used_month=None,
        storage_used_mb=None,
    )

    await svc.update_quota(tenant.id, body)

    svc.repo.update_fields.assert_awaited_once_with(tenant, {"max_storage_mb": 2048})
    db.flush.assert_awaited_once()

    with pytest.raises(BadRequestError, match="不能为负数"):
        await svc.update_quota(tenant.id, TenantQuotaUpdate(tokens_used_month=-5))


@pytest.mark.asyncio
async def test_delete_tenant_purges_data_then_deletes():
    svc, db = _service()
    tenant = _tenant()
    svc.repo.get_by_id_or_raise = AsyncMock(return_value=tenant)
    db.delete = AsyncMock()

    with patch("miles_portal.deletion.tenant.purge_tenant_data", new_callable=AsyncMock) as purge:
        await svc.delete_tenant(tenant.id)

    purge.assert_awaited_once_with(db, tenant.id)
    db.delete.assert_awaited_once_with(tenant)
    db.flush.assert_awaited_once()


# ===================================================================== 仓储层


@pytest.mark.asyncio
async def test_repo_list_for_admin_builds_filters_and_prefetches_users():
    db = AsyncMock()
    repo = AdminTenantRepository(db)
    repo.list_page = AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10))
    status = TenantStatus.SUSPENDED
    plan_id = uuid4()

    await repo.list_for_admin(PageParams(page=1, size=10), status=status, plan_id=plan_id, is_active=False)

    kwargs = repo.list_page.await_args.kwargs
    assert len(kwargs["filters"]) == 3
    assert len(kwargs["options"]) == 1


@pytest.mark.asyncio
async def test_repo_list_for_admin_without_filters():
    db = AsyncMock()
    repo = AdminTenantRepository(db)
    repo.list_page = AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10))

    await repo.list_for_admin(PageParams(page=1, size=10))

    assert repo.list_page.await_args.kwargs["filters"] == []


@pytest.mark.asyncio
async def test_repo_plan_names_by_ids_branches():
    db = AsyncMock()
    repo = AdminTenantRepository(db)
    assert await repo.plan_names_by_ids(set()) == {}
    db.execute.assert_not_awaited()

    p1 = SimpleNamespace(id=uuid4(), name="基础版")
    db.execute = AsyncMock(return_value=_scalars_all([p1]))
    assert await repo.plan_names_by_ids({p1.id}) == {p1.id: "基础版"}


@pytest.mark.asyncio
async def test_repo_tenant_names_by_ids_branches():
    db = AsyncMock()
    repo = AdminTenantRepository(db)
    assert await repo.tenant_names_by_ids(set()) == {}
    db.execute.assert_not_awaited()

    tid = uuid4()
    db.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [(tid, "租户A")]))
    assert await repo.tenant_names_by_ids({tid}) == {tid: "租户A"}


@pytest.mark.asyncio
async def test_repo_usage_counts_converts_storage_and_handles_none():
    db = AsyncMock()
    repo = AdminTenantRepository(db)
    db.scalar = AsyncMock(side_effect=[1, None, 3, 4, 5, 3 * 1024 * 1024])

    out = await repo.usage_counts(uuid4())

    assert out == {
        "knowledge_bases": 1,
        "documents": 0,
        "agents": 3,
        "flows": 4,
        "users": 5,
        "storage_used_mb": 3,
    }


@pytest.mark.asyncio
async def test_repo_usage_counts_none_storage_and_counts():
    db = AsyncMock()
    repo = AdminTenantRepository(db)
    db.scalar = AsyncMock(side_effect=[None, None, None, None, None, None])

    out = await repo.usage_counts(uuid4())

    assert out == {
        "knowledge_bases": 0,
        "documents": 0,
        "agents": 0,
        "flows": 0,
        "users": 0,
        "storage_used_mb": 0,
    }
