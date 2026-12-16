"""租户主数据服务（``system/services/tenant.py``）：名称规整、配额边界与显式 null。

三类真实缺陷的回归：
1. ``TenantUpdate.name`` / ``is_active`` 等 NOT NULL 字段显式传 ``null`` 时，
   ``model_dump(exclude_unset=True)`` 会保留 ``None`` 并 ``setattr`` 到实体，flush 触发
   NOT NULL 约束 → 500。除 ``description`` 外应视为「未提供」。
2. 名称未去空白、无长度校验：``"   "`` 能建出空名租户；>128 字等 DB 报错变 500。
3. 配额可写负数，会让后续配额判定恒不通过且无 400 提示。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.api_enums import TenantStatus
from miles_portal.tenant.system.schemas.tenant import TenantCreate, TenantUpdate
from miles_portal.tenant.system.services.tenant import TenantService, _normalize_name, _validate_quotas

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _tenant(**over):
    data = {
        "id": uuid4(),
        "name": "租户A",
        "description": None,
        "is_active": True,
        "max_knowledge_bases": 10,
        "max_storage_mb": 10240,
        "plan_id": None,
        "status": TenantStatus.ACTIVE,
        "max_tokens_monthly": 1_000_000,
        "max_agents": 20,
        "max_flows": 20,
        "tokens_used_month": 0,
        "storage_used_mb": 0,
        "created_at": NOW,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _Repo:
    def __init__(self, tenant=None):
        self.tenant = tenant
        self.unique_calls = []
        self.created = []
        self.updated = []
        self.list_page_result = None
        self.duplicate = False

    async def list_page(self, **kwargs):
        self.list_kwargs = kwargs
        return SimpleNamespace(items=[self.tenant], total=1, page=1, size=20)

    async def ensure_name_unique(self, name, *, exclude_id=None):
        self.unique_calls.append((name, exclude_id))
        if self.duplicate:
            raise BadRequestError("租户名称已存在")

    async def create(self, **fields):
        self.created.append(fields)
        self.tenant = _tenant(**{k: v for k, v in fields.items() if k != "id"})
        return self.tenant

    async def get_by_id_or_raise(self, tenant_id, *, label=None):
        if self.tenant is None:
            raise NotFoundError(label or "资源不存在")
        return self.tenant

    async def update_fields(self, tenant, data):
        self.updated.append(dict(data))
        for k, v in data.items():
            setattr(tenant, k, v)
        return tenant


class _DB:
    def __init__(self):
        self.refreshes = 0

    async def refresh(self, _row):
        self.refreshes += 1


class _Ctx:
    def __init__(self, *, is_superuser=True):
        self.tenant_id = uuid4()
        self.user_id = uuid4()
        self.is_superuser = is_superuser


def _service(*, is_superuser=True, tenant=None):
    db = _DB()
    svc = TenantService(db, _Ctx(is_superuser=is_superuser))  # type: ignore[arg-type]
    svc.repo = _Repo(tenant)  # type: ignore[assignment]
    return svc


# ------------------------------------------------------------- helpers / schemas


def test_normalize_name_strips_and_validates():
    assert _normalize_name("  租户A  ") == "租户A"
    assert _normalize_name("a" * 128) == "a" * 128
    with pytest.raises(BadRequestError, match="不能为空"):
        _normalize_name("   ")
    with pytest.raises(BadRequestError, match="128"):
        _normalize_name("a" * 129)


def test_validate_quotas_rejects_negative():
    _validate_quotas({"max_knowledge_bases": 0, "max_agents": 5})
    with pytest.raises(BadRequestError, match="负数"):
        _validate_quotas({"max_knowledge_bases": -1})
    with pytest.raises(BadRequestError, match="负数"):
        _validate_quotas({"max_tokens_monthly": -10})


# ------------------------------------------------------------------- list / get


@pytest.mark.asyncio
async def test_list_tenants_paginates_and_maps_out():
    svc = _service(tenant=_tenant(name="A"))

    out = await svc.list_tenants(PageParams(page=1, size=20))

    assert out.total == 1 and out.items[0].name == "A"
    assert svc.repo.list_kwargs["page"] == 1 and svc.repo.list_kwargs["size"] == 20
    order_by = svc.repo.list_kwargs["order_by"]
    assert "created_at" in str(order_by) and "DESC" in str(order_by).upper()


@pytest.mark.asyncio
async def test_get_tenant_returns_out():
    t = _tenant(name="详情")
    svc = _service(tenant=t)

    out = await svc.get_tenant(t.id)

    assert out.id == t.id and out.name == "详情"


@pytest.mark.asyncio
async def test_get_tenant_missing_raises_not_found():
    svc = _service(tenant=None)

    with pytest.raises(NotFoundError, match="租户不存在"):
        await svc.get_tenant(uuid4())


# ------------------------------------------------------------------ create_tenant


@pytest.mark.asyncio
async def test_create_tenant_strips_name_and_persists():
    svc = _service()

    out = await svc.create_tenant(TenantCreate(name="  新租户  ", description="d"))

    assert svc.repo.unique_calls == [("新租户", None)]
    assert svc.repo.created[0]["name"] == "新租户"
    assert svc.repo.created[0]["description"] == "d"
    assert out.name == "新租户"
    assert svc.db.refreshes == 1


@pytest.mark.asyncio
async def test_create_tenant_rejects_blank_name_before_db():
    svc = _service()

    with pytest.raises(BadRequestError, match="不能为空"):
        await svc.create_tenant(TenantCreate(name="   "))

    assert svc.repo.unique_calls == [], "非法名称不应触达数据库"
    assert svc.repo.created == []


def test_tenant_create_schema_caps_name_length():
    """schema 已挡 129 字；service 层再兜一层（直接构造的 body 也安全）。"""
    with pytest.raises(ValidationError):
        TenantCreate(name="x" * 129)


@pytest.mark.asyncio
async def test_create_tenant_service_guard_rejects_oversized_name():
    svc = _service()
    body = TenantCreate.model_construct(name="x" * 129)

    with pytest.raises(BadRequestError, match="128"):
        await svc.create_tenant(body)

    assert svc.repo.unique_calls == []


@pytest.mark.asyncio
async def test_create_tenant_rejects_negative_quota():
    svc = _service()

    with pytest.raises(BadRequestError, match="负数"):
        await svc.create_tenant(TenantCreate(name="正常", max_storage_mb=-5))

    assert svc.repo.unique_calls == []


@pytest.mark.asyncio
async def test_create_tenant_propagates_duplicate_name():
    svc = _service()
    svc.repo.duplicate = True

    with pytest.raises(BadRequestError, match="已存在"):
        await svc.create_tenant(TenantCreate(name="重复"))

    assert svc.repo.created == []


# ------------------------------------------------------------------ update_tenant


@pytest.mark.asyncio
async def test_update_superuser_applies_quotas_and_checks_uniqueness():
    t = _tenant()
    svc = _service(is_superuser=True, tenant=t)

    out = await svc.update_tenant(t.id, TenantUpdate(name="  改名  ", max_knowledge_bases=5))

    assert svc.repo.unique_calls == [("改名", t.id)]
    assert svc.repo.updated == [{"name": "改名", "max_knowledge_bases": 5}]
    assert out.name == "改名" and out.max_knowledge_bases == 5


@pytest.mark.asyncio
async def test_update_non_superuser_quota_fields_are_dropped():
    t = _tenant()
    svc = _service(is_superuser=False, tenant=t)

    await svc.update_tenant(t.id, TenantUpdate(max_knowledge_bases=0, max_storage_mb=0, description="改"))

    assert svc.repo.updated == [{"description": "改"}]
    assert t.max_knowledge_bases == 10, "配额未被非超管改动"


@pytest.mark.asyncio
async def test_update_drops_explicit_nulls_for_not_null_columns():
    """显式 null 曾把 NOT NULL 列写成 NULL → 500；应视为未提供。"""
    t = _tenant()
    svc = _service(tenant=t)
    body = TenantUpdate.model_validate({"name": None, "is_active": None, "max_storage_mb": None, "description": None})

    await svc.update_tenant(t.id, body)

    assert svc.repo.updated == [{"description": None}], "description 可空，其余 null 被剔除"


@pytest.mark.asyncio
async def test_update_can_clear_description():
    t = _tenant(description="旧")
    svc = _service(tenant=t)

    out = await svc.update_tenant(t.id, TenantUpdate(description=None))

    assert svc.repo.updated == [{"description": None}]
    assert out.description is None


@pytest.mark.asyncio
async def test_update_empty_payload_is_noop():
    t = _tenant()
    svc = _service(tenant=t)

    out = await svc.update_tenant(t.id, TenantUpdate())

    assert svc.repo.updated == [{}]
    assert out.id == t.id


@pytest.mark.asyncio
async def test_update_rejects_blank_or_long_name():
    t = _tenant()
    svc = _service(tenant=t)

    with pytest.raises(BadRequestError, match="不能为空"):
        await svc.update_tenant(t.id, TenantUpdate(name="   "))
    with pytest.raises(BadRequestError, match="128"):
        await svc.update_tenant(t.id, TenantUpdate(name="x" * 129))
    assert svc.repo.updated == [] and svc.repo.unique_calls == []


@pytest.mark.asyncio
async def test_update_rejects_negative_quota():
    t = _tenant()
    svc = _service(tenant=t)

    with pytest.raises(BadRequestError, match="负数"):
        await svc.update_tenant(t.id, TenantUpdate(max_storage_mb=-1))
    assert svc.repo.updated == []


@pytest.mark.asyncio
async def test_update_missing_tenant_raises_not_found():
    svc = _service(tenant=None)

    with pytest.raises(NotFoundError, match="租户不存在"):
        await svc.update_tenant(uuid4(), TenantUpdate(description="x"))


@pytest.mark.asyncio
async def test_update_name_conflict_propagates():
    t = _tenant()
    svc = _service(tenant=t)
    svc.repo.duplicate = True

    with pytest.raises(BadRequestError, match="已存在"):
        await svc.update_tenant(t.id, TenantUpdate(name="撞名"))
    assert svc.repo.updated == []


@pytest.mark.asyncio
async def test_update_inactive_flag_persists():
    t = _tenant()
    svc = _service(tenant=t)

    out = await svc.update_tenant(t.id, TenantUpdate(is_active=False))

    assert svc.repo.updated == [{"is_active": False}]
    assert out.is_active is False
