"""分类只读服务（``categories/services/category.py``）：域解析、域校验与名称映射。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.meta.category import CategoryDomain, SysCategory
from miles_portal.tenant.categories.services.category import (
    CategoryService,
    _parse_domain,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TENANT = uuid4()


class _Ctx:
    def __init__(self):
        self.tenant_id = TENANT
        self.user_id = uuid4()
        self.is_superuser = False


def _category(**over):
    data = {
        "id": uuid4(),
        "domain": CategoryDomain.AGENT.value,
        "parent_id": None,
        "name": "通用",
        "slug": "general",
        "sort_order": 1,
        "is_system": True,
        "created_at": NOW,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _DB:
    def __init__(self, *, get_row=None, execute_rows=None):
        self.get_row = get_row
        self.execute_rows = list(execute_rows or [])
        self.execute_calls = []
        self.get_calls = []

    async def get(self, _model, _id):
        self.get_calls.append(_id)
        return self.get_row

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _Rows(self.execute_rows)


def _service(**kw):
    db = _DB(**kw)
    return CategoryService(db, _Ctx()), db  # type: ignore[arg-type]


# ---------------------------------------------------------------- _parse_domain


@pytest.mark.parametrize("raw", ["agent", "AGENT", "  Prompt "])
def test_parse_domain_normalizes(raw):
    assert _parse_domain(raw) == CategoryDomain(raw.strip().lower())


@pytest.mark.parametrize("raw", ["unknown", "", "  "])
def test_parse_domain_rejects_unknown(raw):
    with pytest.raises(BadRequestError, match="不支持的分类域"):
        _parse_domain(raw)


def test_domain_value_accepts_enum_and_str():
    svc, _db = _service()
    assert svc._domain_value(CategoryDomain.PROMPT) == "prompt"
    assert svc._domain_value("  TOOL ") == "tool"
    with pytest.raises(BadRequestError):
        svc._domain_value("bogus")


# --------------------------------------------------------------------- get_meta


@pytest.mark.asyncio
async def test_get_meta_returns_domains_without_db():
    svc, db = _service()

    out = await svc.get_meta()

    assert out.schema_version
    assert {d.value for d in out.domains} >= {"agent", "prompt", "skill", "tool"}
    assert db.execute_calls == [] and db.get_calls == []


# ---------------------------------------------------------------- _get_or_raise


@pytest.mark.asyncio
async def test_get_or_raise_returns_live_row():
    cat = _category()
    svc, _db = _service(get_row=cat)

    assert await svc._get_or_raise(cat.id) is cat


@pytest.mark.asyncio
async def test_get_or_raise_missing_or_deleted():
    svc, _db = _service(get_row=None)
    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc._get_or_raise(uuid4())

    deleted = _category()
    deleted.deleted_at = NOW
    svc2, _db2 = _service(get_row=deleted)
    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc2._get_or_raise(deleted.id)


# ---------------------------------------------------- validate_category_for_domain


@pytest.mark.asyncio
async def test_validate_category_none_skips_db():
    svc, db = _service()

    await svc.validate_category_for_domain(None, CategoryDomain.AGENT)

    assert db.get_calls == []


@pytest.mark.asyncio
async def test_validate_category_matching_domain_passes():
    cat = _category(domain=CategoryDomain.AGENT.value)
    svc, db = _service(get_row=cat)

    await svc.validate_category_for_domain(cat.id, CategoryDomain.AGENT)

    assert db.get_calls == [cat.id]


@pytest.mark.asyncio
async def test_validate_category_mismatched_domain_raises():
    cat = _category(domain=CategoryDomain.AGENT.value)
    svc, _db = _service(get_row=cat)

    with pytest.raises(BadRequestError, match="分类与资源类型不匹配"):
        await svc.validate_category_for_domain(cat.id, CategoryDomain.PROMPT)


@pytest.mark.asyncio
async def test_validate_category_missing_row_raises_not_found():
    svc, _db = _service(get_row=None)

    with pytest.raises(NotFoundError, match="分类不存在"):
        await svc.validate_category_for_domain(uuid4(), CategoryDomain.AGENT)


# ---------------------------------------------------------------- list_categories


@pytest.mark.asyncio
async def test_list_categories_maps_rows_and_filters_domain():
    rows = [_category(name="A"), _category(name="B", slug="b")]
    svc, db = _service(execute_rows=rows)

    out = await svc.list_categories("  Agent ")

    assert [c.name for c in out] == ["A", "B"]
    sql = str(db.execute_calls[0])
    assert "sys_categories.domain =" in sql
    assert "deleted_at IS NULL" in sql
    assert "ORDER BY" in sql.upper()
    assert CategoryDomain.AGENT.value in db.execute_calls[0].compile().params.values()


@pytest.mark.asyncio
async def test_list_categories_invalid_domain_rejected_before_db():
    svc, db = _service()

    with pytest.raises(BadRequestError, match="不支持的分类域"):
        await svc.list_categories("nope")

    assert db.execute_calls == []


# ----------------------------------------------------------- get_category_name_map


@pytest.mark.asyncio
async def test_get_category_name_map_empty_ids_short_circuits():
    svc, db = _service()

    assert await svc.get_category_name_map(CategoryDomain.AGENT, set()) == {}
    assert db.execute_calls == []


@pytest.mark.asyncio
async def test_get_category_name_map_builds_mapping():
    a, b, missing = uuid4(), uuid4(), uuid4()
    svc, db = _service(execute_rows=[(a, "甲"), (b, "乙")])

    out = await svc.get_category_name_map(CategoryDomain.TOOL, {a, b, missing})

    assert out == {a: "甲", b: "乙"}
    stmt = db.execute_calls[0]
    sql = str(stmt)
    assert "sys_categories.domain =" in sql
    assert "deleted_at IS NULL" in sql
    params = stmt.compile().params.values()
    flat = set()
    for value in params:
        if isinstance(value, (list, tuple, set)):
            flat.update(value)
        else:
            flat.add(value)
    assert {a, b, missing} <= flat
    assert CategoryDomain.TOOL.value in flat


def test_sys_category_column_limits_cover_service_assumptions():
    assert SysCategory.__table__.c.domain.type.length >= len(CategoryDomain.TOOL.value)
