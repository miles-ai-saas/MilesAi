"""租户标签库服务（``tags/services/tag.py``）。

修复回归：
1. 唯一索引 ``uk_tnt_tags_tenant_slug``（tenant_id, slug）覆盖软删行，但判重查询带了
   ``not_deleted``：删除标签后重建同名会通过检查、撞唯一索引变 500。
2. ``name`` 仅 ``strip`` 不判空：纯空白名称能建出空名标签（slug 还会撞 ``c-`` 摘要）。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from miles_core.models.meta.tag import TenantTag
from miles_portal.tenant.tags.schemas.tag import TenantTagCreate
from miles_portal.tenant.tags.services.tag import TagService

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TENANT = uuid4()


class _Ctx:
    def __init__(self, *, is_superuser=False, tenant_id=TENANT):
        self.tenant_id = tenant_id
        self.user_id = uuid4()
        self.is_superuser = is_superuser


class _Rows:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _DB:
    def __init__(self, *, get_row=None, scalar_value=None, execute_rows=None):
        self.get_row = get_row
        self.scalar_value = scalar_value
        self.execute_rows = list(execute_rows or [])
        self.scalar_calls = []
        self.execute_calls = []
        self.added = []
        self.flushes = 0
        self.refreshes = 0

    async def get(self, _model, _id):
        return self.get_row

    async def scalar(self, stmt):
        self.scalar_calls.append(stmt)
        return self.scalar_value

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _Rows(self.execute_rows)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushes += 1
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if getattr(row, "created_at", None) is None:
                row.created_at = NOW

    async def refresh(self, _row):
        self.refreshes += 1


def _tag(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "标签",
        "slug": "tag",
        "created_at": NOW,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _service(*, ctx=None, **db_kwargs):
    db = _DB(**db_kwargs)
    return TagService(db, ctx or _Ctx()), db  # type: ignore[arg-type]


# -------------------------------------------------------------------- get_meta


@pytest.mark.asyncio
async def test_get_meta_without_db():
    svc, db = _service()

    out = await svc.get_meta()

    assert out.schema_version
    assert db.scalar_calls == [] and db.execute_calls == []


# -------------------------------------------------------------------- list_tags


@pytest.mark.asyncio
async def test_list_tags_filters_tenant_and_deleted():
    rows = [_tag(name="A"), _tag(name="B", slug="b")]
    svc, db = _service(execute_rows=rows)

    out = await svc.list_tags()

    assert [t.name for t in out] == ["A", "B"]
    sql = str(db.execute_calls[0])
    assert "tnt_tags.tenant_id =" in sql
    assert "deleted_at IS NULL" in sql
    assert "ORDER BY" in sql.upper()
    assert TENANT in db.execute_calls[0].compile().params.values()


@pytest.mark.asyncio
async def test_list_tags_preserves_soft_deleted_filter_for_tenant():
    """非超管租户范围由 tenant_filters 注入，不应出现全表扫描。"""
    svc, db = _service(ctx=_Ctx(is_superuser=False))

    await svc.list_tags()

    assert "tnt_tags.tenant_id =" in str(db.execute_calls[0])


# ------------------------------------------------------------------ create_tag


@pytest.mark.asyncio
async def test_create_tag_strips_name_and_generates_slug():
    svc, db = _service(scalar_value=None)

    out = await svc.create_tag(TenantTagCreate(name="  产品设计  "))

    row = db.added[0]
    assert row.name == "产品设计" and row.slug == "c-" + row.slug.split("c-")[1]
    assert row.tenant_id == TENANT
    assert out.name == "产品设计" and out.tenant_id == TENANT
    assert db.flushes == 1 and db.refreshes == 1


@pytest.mark.asyncio
async def test_create_tag_ascii_slug():
    svc, db = _service(scalar_value=None)

    out = await svc.create_tag(TenantTagCreate(name="  My Tag! "))

    assert out.slug == "my-tag"
    assert db.added[0].slug == "my-tag"


@pytest.mark.asyncio
async def test_create_tag_duplicate_check_includes_soft_deleted_rows():
    """唯一索引覆盖软删行：判重 SQL 不能带 ``deleted_at IS NULL``。"""
    existing = uuid4()
    svc, db = _service(scalar_value=existing)

    with pytest.raises(ConflictError, match="已存在"):
        await svc.create_tag(TenantTagCreate(name="重复"))

    sql = str(db.scalar_calls[0])
    assert "tnt_tags.slug =" in sql and "tnt_tags.tenant_id =" in sql
    assert "deleted_at" not in sql, "必须连同软删行判重，否则撞唯一索引变 500"
    assert db.added == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_name", ["   ", "\t\n"])
async def test_create_tag_rejects_blank_name_before_db(bad_name):
    svc, db = _service()

    with pytest.raises(BadRequestError, match="不能为空"):
        await svc.create_tag(TenantTagCreate(name=bad_name))

    assert db.scalar_calls == [] and db.added == []


@pytest.mark.asyncio
async def test_create_tag_rejects_empty_name_from_direct_model():
    svc, db = _service()
    body = TenantTagCreate.model_construct(name="")

    with pytest.raises(BadRequestError, match="不能为空"):
        await svc.create_tag(body)

    assert db.scalar_calls == [] and db.added == []


@pytest.mark.asyncio
async def test_create_tag_service_guard_rejects_oversized_name():
    svc, db = _service()
    body = TenantTagCreate.model_construct(name="标" * 65)

    with pytest.raises(BadRequestError, match="64"):
        await svc.create_tag(body)

    assert db.scalar_calls == [] and db.added == []


@pytest.mark.asyncio
async def test_create_tag_accepts_max_length_name_and_caps_slug():
    svc, _db = _service(scalar_value=None)
    name = "a" * 64

    out = await svc.create_tag(TenantTagCreate(name=name))

    assert out.name == name and len(out.slug) <= 64


# ------------------------------------------------------------------ delete_tag


@pytest.mark.asyncio
async def test_delete_tag_removes_bindings_then_soft_deletes():
    row = _tag()
    svc, db = _service(get_row=row)

    await svc.delete_tag(row.id)

    assert len(db.execute_calls) == 1
    sql = str(db.execute_calls[0])
    assert sql.startswith("DELETE FROM tnt_entity_tag_bindings")
    params = db.execute_calls[0].compile().params.values()
    assert TENANT in params and row.id in params
    assert row.deleted_at is not None
    assert db.flushes == 1


@pytest.mark.asyncio
async def test_delete_tag_missing_or_already_deleted_raises():
    svc, _db = _service(get_row=None)
    with pytest.raises(NotFoundError, match="标签不存在"):
        await svc.delete_tag(uuid4())

    deleted = _tag(deleted_at=NOW)
    svc2, _db2 = _service(get_row=deleted)
    with pytest.raises(NotFoundError, match="标签不存在"):
        await svc2.delete_tag(deleted.id)


@pytest.mark.asyncio
async def test_delete_tag_blocks_cross_tenant_for_non_superuser():
    other = _tag(tenant_id=uuid4())
    svc, db = _service(ctx=_Ctx(is_superuser=False), get_row=other)

    with pytest.raises(ForbiddenError, match="无权访问"):
        await svc.delete_tag(other.id)

    assert db.execute_calls == [] and other.deleted_at is None


@pytest.mark.asyncio
async def test_superuser_can_delete_other_tenant_tag():
    other = _tag(tenant_id=uuid4())
    svc, _db = _service(ctx=_Ctx(is_superuser=True), get_row=other)

    await svc.delete_tag(other.id)

    assert other.deleted_at is not None


def test_tenant_tag_column_limits_match_service_assumptions():
    assert TenantTag.__table__.c.name.type.length == 64
    assert TenantTag.__table__.c.slug.type.length == 64
