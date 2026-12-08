"""横切能力下沉后的公共行为（``miles_core.audit`` / ``task_record`` / ``category_dict`` / ``tag_bindings``）。

这四个模块原先都挂在某个业务域下，却服务于多个域：审计写入（auth/system/a2a）、
任务记录（generative/kb/media_assets）、分类字典（agents/prompts/skills/tools）、
标签绑定（六个资源域）。下沉的目的是消掉域间 import 边，**行为必须一分不变** ——
所以这里守的是下沉时最容易改坏的三条契约：

1. 写入型助手**不 commit**（审计与业务同事务，回滚时一起回滚）；
2. 空输入**先返回、不查库**（列表页空页不该白读一次 DB）；
3. 枚举既接受枚举也接受字符串，非法值转 ``BadRequestError`` 而非 500。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import Select

from miles_common.exceptions import BadRequestError
from miles_common.schemas.tag import TagRefOut
from miles_core.audit import write_auth_login_audit, write_tenant_audit_log
from miles_core.category_dict import get_category_name_map, validate_category_for_domain
from miles_core.jobs.task_record import create_task_record
from miles_core.models.meta.category import CategoryDomain
from miles_core.models.meta.tag import TagEntityType
from miles_core.tag_bindings import (
    clear_entity_tags,
    entity_id_filter,
    get_refs_map,
    parse_entity_type,
    replace_entity_tags,
    slugs_for_tag_ids,
)


def _ctx(tenant_id=None, user_id=None) -> SimpleNamespace:
    return SimpleNamespace(
        tenant_id=tenant_id or uuid4(),
        user_id=user_id or uuid4(),
        is_superuser=False,
        permissions=frozenset(),
    )


# ---------- audit ----------


@pytest.mark.asyncio
async def test_audit_write_does_not_commit():
    """审计与业务同事务：只 add + flush，由调用方 commit 或回滚。"""
    db = AsyncMock()
    added: list[object] = []
    db.add = added.append  # AsyncMock 的 add 是同步方法，换成快照收集
    ctx = _ctx()
    await write_tenant_audit_log(db, ctx, action="tool.create", resource_type="tool", resource_id="x")
    db.commit.assert_not_awaited()
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_login_audit_uses_explicit_tenant():
    """登录时还没有 TenantContext，租户必须由调用方显式传入。"""
    db = AsyncMock()
    added: list[object] = []
    db.add = added.append
    tenant_id = uuid4()
    await write_auth_login_audit(db, tenant_id=tenant_id, user_id=uuid4(), ip="1.2.3.4")
    row = added[0]
    assert row.tenant_id == tenant_id
    assert row.action == "auth.login"
    assert row.ip_address == "1.2.3.4"


# ---------- task record ----------


@pytest.mark.asyncio
async def test_task_record_starts_pending_and_does_not_commit():
    db = AsyncMock()
    added: list[object] = []
    db.add = added.append
    ctx = _ctx()
    record = await create_task_record(db, ctx, celery_task_id="celery-1", task_name="ingest_document")
    assert record.celery_task_id == "celery-1"
    assert record.tenant_id == ctx.tenant_id
    assert added == [record]
    db.commit.assert_not_awaited()


# ---------- category dict ----------


@pytest.mark.asyncio
async def test_category_name_map_short_circuits_on_empty_ids():
    """空 ID 集合直接返回，不查库（列表页空页）。"""
    db = AsyncMock()
    assert await get_category_name_map(db, CategoryDomain.AGENT, set()) == {}
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_category_passes_when_absent():
    """分类是可选字段，未填时不该查库。"""
    db = AsyncMock()
    await validate_category_for_domain(db, None, CategoryDomain.AGENT)
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_bad_category_domain_becomes_400():
    """外部传入的 domain 字符串非法时应当是 400 而非 500。"""
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(domain="agent", deleted_at=None))
    with pytest.raises(BadRequestError, match="不支持的分类域"):
        await validate_category_for_domain(db, uuid4(), "not-a-domain")


# ---------- tag bindings ----------


def test_parse_entity_type_normalizes_and_rejects():
    assert parse_entity_type(" AGENT ") == "agent"
    with pytest.raises(BadRequestError, match="entity_type 须为"):
        parse_entity_type("nope")


def test_entity_id_filter_returns_none_for_no_tags():
    """无标签筛选时返回 None，调用方才不会多拼一个空 IN 条件（空 IN 会查出零行）。"""
    assert entity_id_filter(_ctx(), TagEntityType.AGENT, []) is None


def test_entity_id_filter_returns_select_and_scopes_tenant():
    ctx = _ctx()
    stmt = entity_id_filter(ctx, TagEntityType.AGENT, [uuid4()])
    assert isinstance(stmt, Select)
    assert ctx.tenant_id.hex in str(stmt.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.asyncio
async def test_get_refs_map_short_circuits_on_empty_entities():
    db = AsyncMock()
    assert await get_refs_map(db, _ctx(), TagEntityType.AGENT, set()) == {}
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_entity_tags_rejects_foreign_tag_ids():
    """tag_ids 必须在当前租户内，否则 400（防越权绑定别人的标签）。"""
    db = AsyncMock()
    result = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
    db.execute = AsyncMock(return_value=result)
    with pytest.raises(BadRequestError, match="存在无效标签"):
        await replace_entity_tags(db, _ctx(), TagEntityType.AGENT, uuid4(), [uuid4()])


@pytest.mark.asyncio
async def test_clear_entity_tags_only_deletes_scoped_bindings():
    db = AsyncMock()
    ctx = _ctx()
    entity_id = uuid4()
    await clear_entity_tags(db, ctx, TagEntityType.AGENT, entity_id)
    sql = str(db.execute.call_args[0][0].compile(compile_kwargs={"literal_binds": True}))
    assert "DELETE FROM tnt_entity_tag_bindings" in sql
    assert ctx.tenant_id.hex in sql


@pytest.mark.asyncio
async def test_slugs_for_tag_ids_empty_returns_empty_without_query():
    db = AsyncMock()
    assert await slugs_for_tag_ids(db, _ctx(), []) == []
    db.execute.assert_not_awaited()


def test_tag_ref_out_is_the_neutral_dto():
    """资源响应的 tags 字段直接用中性 DTO，不必经标签域转一手。"""
    ref = TagRefOut(id=uuid4(), name="客服", slug="kefu")
    assert ref.model_dump().keys() == {"id", "name", "slug"}
