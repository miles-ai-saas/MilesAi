"""提示词模板服务（``prompts/services/prompt.py``）。

修复回归：
1. ``update_template`` 允许对 NOT NULL 列（name/content/is_active）显式传 null，
   ``setattr`` 后 flush 触发非空约束 → 500；应视为未提供。
2. ``name`` 仅 ``strip`` 不判空：纯空白名称能建出空名模板；更新接口的 schema
   没有长度约束，超 128/256 字符由 DB 报错变 500。
3. 更新 ``content`` 允许空串/纯空白，与创建口径不一致。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.meta.category import CategoryDomain
from miles_core.models.prompt.models import PromptTemplate
from miles_portal.tenant.prompts.schemas.prompt import PromptTemplateCreate, PromptTemplateUpdate
from miles_portal.tenant.prompts.services import prompt as prompt_mod
from miles_portal.tenant.prompts.services.prompt import PromptService

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TENANT = uuid4()


class _Ctx:
    def __init__(self, *, is_superuser=True, tenant_id=TENANT):
        self.tenant_id = tenant_id
        self.user_id = uuid4()
        self.is_superuser = is_superuser


def _row(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "category_id": None,
        "name": "模板",
        "description": None,
        "content": "你是助手",
        "is_active": True,
        "created_at": NOW,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _DB:
    def __init__(self, *, scalar_value=0, select_rows=None, get_row=None):
        self.scalar_value = scalar_value
        self.select_rows = list(select_rows or [])
        self.get_row = get_row
        self.added = []
        self.flushes = 0
        self.refreshes = 0
        self.execute_calls = []
        self.scalar_calls = []

    async def get(self, _model, _id):
        return self.get_row

    async def scalar(self, stmt):
        self.scalar_calls.append(stmt)
        return self.scalar_value

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _Result(self.select_rows.pop(0) if self.select_rows else [])

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushes += 1
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if getattr(row, "created_at", None) is None:
                row.created_at = NOW
            if getattr(row, "is_active", "missing") is None:
                row.is_active = True

    async def refresh(self, _row):
        self.refreshes += 1


def _service(*, ctx=None, **db_kwargs):
    db = _DB(**db_kwargs)
    svc = PromptService(db, ctx or _Ctx())  # type: ignore[arg-type]
    return svc, db


# ------------------------------------------------------------------- get_meta


@pytest.mark.asyncio
async def test_get_meta_returns_dict_without_db():
    svc, db = _service()

    out = await svc.get_meta()

    assert out.schema_version
    assert any(o.value == "active" for o in out.active_states)
    assert db.scalar_calls == [] and db.execute_calls == []


# --------------------------------------------------------------- list_templates


@pytest.mark.asyncio
async def test_list_templates_maps_rows_with_category_and_tags(monkeypatch):
    cat_id = uuid4()
    row = _row(category_id=cat_id)
    svc, db = _service(scalar_value=7, select_rows=[[row]])
    calls = {}

    async def _cat_names(_db, domain, ids):
        calls["cat"] = (domain, ids)
        return {cat_id: "分类名"}

    async def _tags(_db, ctx, entity_type, ids):
        calls["tags"] = (entity_type, ids)
        return {row.id: [{"id": uuid4(), "name": "标签", "slug": "tag"}]}

    monkeypatch.setattr(prompt_mod, "get_category_name_map", _cat_names)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    out = await svc.list_templates(PageParams(page=2, size=5))

    assert out.total == 7 and out.page == 2 and out.size == 5
    assert out.items[0].category_name == "分类名"
    assert [t.name for t in out.items[0].tags] == ["标签"]
    assert calls["cat"] == (CategoryDomain.PROMPT, {cat_id})
    assert calls["tags"][1] == {row.id}
    sql = str(db.scalar_calls[0])
    assert "deleted_at IS NULL" in sql
    stmt_sql = str(db.execute_calls[0])
    assert "OFFSET" in stmt_sql.upper() and "LIMIT" in stmt_sql.upper()


@pytest.mark.asyncio
async def test_list_templates_handles_total_none_and_no_category(monkeypatch):
    row = _row(category_id=None)
    svc, _db = _service(scalar_value=None, select_rows=[[row]])

    async def _cat_names(_db, domain, ids):
        assert ids == set()
        return {}

    async def _tags(_db, ctx, entity_type, ids):
        return {}

    monkeypatch.setattr(prompt_mod, "get_category_name_map", _cat_names)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    out = await svc.list_templates(PageParams())

    assert out.total == 0
    assert out.items[0].category_name is None
    assert out.items[0].tags == []


@pytest.mark.asyncio
async def test_list_templates_applies_category_and_tag_filters(monkeypatch):
    cat_id = uuid4()
    tag_id = uuid4()
    svc, db = _service(select_rows=[[]])
    captured = {}

    def _filter(ctx, entity_type, tag_ids):
        captured["tag_args"] = (ctx, entity_type, tag_ids)
        from sqlalchemy import select

        return select(PromptTemplate.id).where(PromptTemplate.id.isnot(None))

    async def _cat_names(*_a, **_kw):
        return {}

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "entity_id_filter", _filter)
    monkeypatch.setattr(prompt_mod, "get_category_name_map", _cat_names)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    await svc.list_templates(PageParams(), category_id=cat_id, tag_ids=[tag_id])

    assert captured["tag_args"][2] == [tag_id]
    assert cat_id in db.scalar_calls[0].compile().params.values()
    sql = str(db.scalar_calls[0])
    assert "IN (SELECT" in sql.upper()


# --------------------------------------------------------------- create_template


@pytest.mark.asyncio
async def test_create_template_strips_name_and_binds_tags(monkeypatch):
    svc, db = _service()
    validated = {}
    replaced = {}
    tag = {"id": uuid4(), "name": "标签", "slug": "tag"}

    async def _validate(_db, category_id, domain):
        validated["args"] = (category_id, domain)

    async def _replace(_db, _ctx, entity_type, entity_id, tag_ids):
        replaced["args"] = (entity_type, entity_id, tag_ids)

    async def _tags(_db, ctx, entity_type, ids):
        return {next(iter(ids)): [tag]}

    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _validate)
    monkeypatch.setattr(prompt_mod, "replace_entity_tags", _replace)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    cat_id = uuid4()
    tag_id = uuid4()
    body = PromptTemplateCreate(
        name="  新模板  ",
        description="说明",
        content="正文",
        category_id=cat_id,
        tag_ids=[tag_id],
    )

    out = await svc.create_template(body)

    assert validated["args"] == (cat_id, CategoryDomain.PROMPT)
    row = db.added[0]
    assert row.name == "新模板" and row.tenant_id == TENANT and row.is_active is True
    assert replaced["args"][2] == [tag_id]
    assert out.name == "新模板" and [t.name for t in out.tags] == ["标签"]
    assert db.flushes == 1 and db.refreshes == 1


@pytest.mark.asyncio
async def test_create_template_without_tags_skips_binding(monkeypatch):
    svc, db = _service()
    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _noop_validate)

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    out = await svc.create_template(PromptTemplateCreate(name="无标签", content="x", tag_ids=[]))

    assert out.tags == []
    assert db.flushes == 1


async def _noop_validate(*_a, **_kw):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("   ", "正文", "不能为空"),
        ("名" * 129, "正文", "128"),
        ("正常", "   ", "内容不能为空"),
        ("正常", "正文", "256"),
    ],
)
async def test_create_template_rejects_invalid_input(monkeypatch, name, content, message):
    svc, db = _service()
    body = PromptTemplateCreate.model_construct(
        name=name,
        content=content,
        description="d" * 257 if message == "256" else None,
        category_id=None,
        tag_ids=[],
    )

    with pytest.raises(BadRequestError, match=message):
        await svc.create_template(body)

    assert db.added == [] and db.flushes == 0


@pytest.mark.asyncio
async def test_create_template_propagates_category_validation(monkeypatch):
    svc, db = _service()

    async def _validate(*_a, **_kw):
        raise BadRequestError("分类与资源类型不匹配")

    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _validate)

    with pytest.raises(BadRequestError, match="分类与资源类型不匹配"):
        await svc.create_template(PromptTemplateCreate(name="n", content="c", category_id=uuid4()))

    assert db.added == []


# --------------------------------------------------------------- update_template


@pytest.mark.asyncio
async def test_update_template_applies_fields_and_tags(monkeypatch):
    row = _row()
    svc, db = _service(get_row=row)
    calls = {}

    async def _validate(_db, category_id, domain):
        calls["validate"] = category_id

    async def _replace(_db, _ctx, entity_type, entity_id, tag_ids):
        calls["tags"] = tag_ids

    async def _cat_names(_db, domain, ids):
        return {row.category_id: "分类"} if row.category_id else {}

    async def _tags(_db, ctx, entity_type, ids):
        return {row.id: [{"id": uuid4(), "name": "t", "slug": "t"}]}

    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _validate)
    monkeypatch.setattr(prompt_mod, "replace_entity_tags", _replace)
    monkeypatch.setattr(prompt_mod, "get_category_name_map", _cat_names)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    tag_id = uuid4()
    body = PromptTemplateUpdate(
        name="  改名  ",
        description="新描述",
        content="新正文",
        is_active=False,
        tag_ids=[tag_id],
    )

    out = await svc.update_template(row.id, body)

    assert row.name == "改名" and row.description == "新描述" and row.content == "新正文"
    assert row.is_active is False
    assert calls["tags"] == [tag_id]
    assert out.name == "改名" and out.is_active is False
    assert [t.name for t in out.tags] == ["t"]
    assert db.flushes == 1 and db.refreshes == 1


@pytest.mark.asyncio
async def test_update_template_validates_category_and_resolves_names(monkeypatch):
    cat_id = uuid4()
    row = _row()
    svc, _db = _service(get_row=row)
    validated = {}

    async def _validate(_db, category_id, domain):
        validated["cat"] = category_id

    async def _cat_names(_db, domain, ids):
        return {cat_id: "提示词分类"}

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _validate)
    monkeypatch.setattr(prompt_mod, "get_category_name_map", _cat_names)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    out = await svc.update_template(row.id, PromptTemplateUpdate(category_id=cat_id))

    assert validated["cat"] == cat_id
    assert row.category_id == cat_id
    assert out.category_name == "提示词分类"


@pytest.mark.asyncio
async def test_update_template_drops_explicit_null_for_not_null_columns(monkeypatch):
    """显式 null 曾把 NOT NULL 列写空 → 500；应视为未提供。"""
    row = _row()
    svc, db = _service(get_row=row)

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    body = PromptTemplateUpdate.model_validate({"name": None, "content": None, "is_active": None, "description": None})
    out = await svc.update_template(row.id, body)

    assert row.name == "模板" and row.content == "你是助手" and row.is_active is True
    assert row.description is None
    assert out.name == "模板"
    assert db.flushes == 1


@pytest.mark.asyncio
async def test_update_template_can_clear_nullable_fields(monkeypatch):
    cat_id = uuid4()
    row = _row(category_id=cat_id, description="旧")
    svc, _db = _service(get_row=row)
    validated = []

    async def _validate(_db, category_id, domain):
        validated.append(category_id)

    async def _cat_names(_db, domain, ids):
        return {}

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _validate)
    monkeypatch.setattr(prompt_mod, "get_category_name_map", _cat_names)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    out = await svc.update_template(row.id, PromptTemplateUpdate(category_id=None, description=None))

    assert validated == [None], "清空分类仍会走校验（None 放行）"
    assert row.category_id is None and row.description is None
    assert out.category_name is None


@pytest.mark.asyncio
async def test_update_template_empty_payload_is_noop(monkeypatch):
    row = _row()
    svc, db = _service(get_row=row)

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    out = await svc.update_template(row.id, PromptTemplateUpdate())

    assert out.name == row.name and db.flushes == 1


@pytest.mark.asyncio
async def test_update_template_rejects_invalid_fields_before_mutation(monkeypatch):
    row = _row()
    svc, db = _service(get_row=row)

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)
    monkeypatch.setattr(prompt_mod, "get_category_name_map", _noop_cat_names)

    bad_payloads = [
        ({"name": "   "}, "不能为空"),
        ({"name": "x" * 129}, "128"),
        ({"content": "   "}, "内容不能为空"),
        ({"description": "d" * 257}, "256"),
    ]
    for payload, message in bad_payloads:
        with pytest.raises(BadRequestError, match=message):
            await svc.update_template(row.id, PromptTemplateUpdate.model_validate(payload))
    assert row.name == "模板" and row.content == "你是助手"
    assert db.flushes == 0


async def _noop_cat_names(*_a, **_kw):
    return {}


@pytest.mark.asyncio
async def test_update_template_does_not_call_category_validation_when_absent(monkeypatch):
    row = _row()
    svc, _db = _service(get_row=row)
    called = []

    async def _validate(*_a, **_kw):
        called.append(1)

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "validate_category_for_domain", _validate)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    await svc.update_template(row.id, PromptTemplateUpdate(name="仅改名"))

    assert called == []


@pytest.mark.asyncio
async def test_update_template_leaves_tags_when_tag_ids_not_provided(monkeypatch):
    row = _row()
    svc, _db = _service(get_row=row)
    replaced = []

    async def _replace(*args, **_kw):
        replaced.append(args)
        return None

    async def _tags(*_a, **_kw):
        return {}

    monkeypatch.setattr(prompt_mod, "replace_entity_tags", _replace)
    monkeypatch.setattr(prompt_mod, "get_refs_map", _tags)

    await svc.update_template(row.id, PromptTemplateUpdate(name="x"))

    assert replaced == []


# --------------------------------------------------------------- delete_template


@pytest.mark.asyncio
async def test_delete_template_clears_tags_and_soft_deletes(monkeypatch):
    row = _row()
    svc, db = _service(get_row=row)
    cleared = {}

    async def _clear(_db, _ctx, entity_type, entity_id):
        cleared["args"] = (entity_type, entity_id)

    monkeypatch.setattr(prompt_mod, "clear_entity_tags", _clear)

    await svc.delete_template(row.id)

    assert cleared["args"][1] == row.id
    assert row.deleted_at is not None
    assert db.flushes == 1


@pytest.mark.asyncio
async def test_get_or_raise_missing_and_deleted():
    svc, _db = _service(get_row=None)
    with pytest.raises(NotFoundError, match="提示词模版不存在"):
        await svc.update_template(uuid4(), PromptTemplateUpdate(name="x"))

    deleted = _row()
    deleted.deleted_at = NOW
    svc2, _db2 = _service(get_row=deleted)
    with pytest.raises(NotFoundError, match="提示词模版不存在"):
        await svc2.delete_template(deleted.id)


@pytest.mark.asyncio
async def test_get_or_raise_blocks_cross_tenant_for_non_superuser():
    other = _row(tenant_id=uuid4())
    svc, _db = _service(ctx=_Ctx(is_superuser=False, tenant_id=TENANT), get_row=other)

    with pytest.raises(ForbiddenError, match="无权访问"):
        await svc.delete_template(other.id)


@pytest.mark.asyncio
async def test_superuser_can_access_any_tenant_row(monkeypatch):
    other = _row(tenant_id=uuid4())
    svc, _db = _service(ctx=_Ctx(is_superuser=True), get_row=other)

    async def _clear(*_a, **_kw):
        return None

    monkeypatch.setattr(prompt_mod, "clear_entity_tags", _clear)

    await svc.delete_template(other.id)
    assert other.deleted_at is not None


def test_prompt_model_matches_service_column_limits():
    """服务层长度常量与 ORM 列宽保持一致。"""
    assert prompt_mod._MAX_NAME_LEN == PromptTemplate.__table__.c.name.type.length
    assert prompt_mod._MAX_DESCRIPTION_LEN == PromptTemplate.__table__.c.description.type.length
