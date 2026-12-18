"""``AdminModelCatalogService`` 全分支测试（含 update 空值/编码唯一加固）。"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.schemas.model_catalog import (
    ModelCatalogCreate,
    ModelCatalogImportBody,
    ModelCatalogImportItem,
    ModelCatalogUpdate,
)
from miles_admin.app_ops.services import model_catalog as mod
from miles_admin.app_ops.services.model_catalog import (
    AdminModelCatalogService,
    _admin_out,
    _icon_from_extra,
    _set_icon_extra,
)
from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelPublishStatus


def _model(**over) -> ModelConfig:
    defaults = dict(
        id=uuid4(),
        tenant_id=None,
        name="Demo",
        vendor="deepseek",
        provider="deepseek",
        model_name="deepseek-chat",
        model_code="deepseek-chat",
        model_type="llm",
        description=None,
        context_window=None,
        badge=None,
        sort_order=0,
        is_featured=False,
        publish_status=ModelPublishStatus.DRAFT.value,
        is_active=True,
        api_base=None,
        api_key_encrypted=None,
        extra={},
        created_at=datetime.now(UTC),
    )
    defaults.update(over)
    return ModelConfig(**defaults)


def _result(*, one=None, scalars=None):
    return MagicMock(
        scalar_one_or_none=MagicMock(return_value=one),
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=list(scalars or [])))),
    )


def _db():
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    return db


# ── extras helpers ───────────────────────────────────────────


def test_icon_helpers_variants():
    assert _icon_from_extra(None) is None
    assert _icon_from_extra({}) is None
    assert _icon_from_extra({"icon": "  "}) is None
    assert _icon_from_extra({"icon": " qwen "}) == "qwen"

    assert _set_icon_extra({}, None) == {}
    assert _set_icon_extra({"a": 1}, "  ") == {"a": 1}
    assert _set_icon_extra({"icon": "old", "a": 1}, "") == {"a": 1}
    assert _set_icon_extra({"a": 1}, " new ") == {"a": 1, "icon": "new"}


def test_admin_out_handles_non_dict_extra_and_api_key_flag():
    m = _model(extra="not-a-dict", api_key_encrypted="enc")

    out = _admin_out(m)

    assert out.icon is None
    assert out.has_api_key is True


# ── get / list / reference_counts ────────────────────────────


@pytest.mark.asyncio
async def test_get_raises_not_found_when_missing():
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=None))

    with pytest.raises(NotFoundError, match="内置模型不存在"):
        await AdminModelCatalogService(db).get(uuid4())


@pytest.mark.asyncio
async def test_get_returns_out():
    m = _model(extra={"icon": "ic"})
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=m))

    out = await AdminModelCatalogService(db).get(m.id)

    assert out.id == m.id
    assert out.icon == "ic"
    assert out.has_api_key is False


@pytest.mark.asyncio
async def test_list_catalog_with_and_without_filters():
    m1, m2 = _model(name="A"), _model(name="B")
    db = _db()
    db.scalar = AsyncMock(return_value=2)
    db.execute = AsyncMock(return_value=_result(scalars=[m1, m2]))
    svc = AdminModelCatalogService(db)

    page = await svc.list_catalog(PageParams(page=2, size=5), vendor="deepseek", publish_status="draft")

    assert page.total == 2
    assert [i.name for i in page.items] == ["A", "B"]
    assert page.page == 2
    stmt = str(db.execute.await_args.args[0])
    assert "vendor" in stmt and "publish_status" in stmt

    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=_result(scalars=[m1]))
    page2 = await svc.list_catalog(PageParams(page=1, size=10))
    assert page2.total == 0
    stmt2 = str(db.execute.await_args.args[0])
    assert "vendor =" not in stmt2


@pytest.mark.asyncio
async def test_reference_counts_sums_agents_and_kbs():
    m = _model()
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=m))
    db.scalar = AsyncMock(side_effect=[3, None])
    svc = AdminModelCatalogService(db)

    refs = await svc.reference_counts(m.id)

    assert refs.agents == 3
    assert refs.knowledge_bases == 0
    assert refs.total == 3


@pytest.mark.asyncio
async def test_reference_counts_missing_model():
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=None))

    with pytest.raises(NotFoundError):
        await AdminModelCatalogService(db).reference_counts(uuid4())


# ── create ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_rejects_duplicate_model_code():
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=_model()))

    body = ModelCatalogCreate(name="X", model_name="m", model_code="dup")
    with pytest.raises(BadRequestError, match="model_code 已存在"):
        await AdminModelCatalogService(db).create(body)
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_success_with_api_key_and_default_provider(monkeypatch):
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=None))
    captured: dict = {}

    def fake_add(obj):
        captured["obj"] = obj
        obj.id = uuid4()
        obj.created_at = datetime.now(UTC)

    db.add = MagicMock(side_effect=fake_add)
    monkeypatch.setattr(mod, "validate_api_key", lambda key, vendor: f"enc:{vendor}:{key}")

    body = ModelCatalogCreate(
        name="X",
        vendor="qwen",
        model_name="qwen-plus",
        model_code="qwen-plus",
        api_key="sk-test",
        icon=" qwen ",
    )
    out = await AdminModelCatalogService(db).create(body)

    m = captured["obj"]
    assert m.provider == "qwen"
    assert m.api_key_encrypted == "enc:qwen:sk-test"
    assert m.publish_status == ModelPublishStatus.DRAFT.value
    assert m.extra == {"icon": "qwen"}
    assert out.model_code == "qwen-plus"
    assert out.has_api_key is True
    db.flush.assert_awaited_once()
    db.refresh.assert_awaited_once()


# ── update ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_ignores_nulls_and_syncs_provider_on_vendor():
    m = _model(vendor="deepseek", provider="deepseek", extra={"keep": 1})
    db = _db()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)

    body = ModelCatalogUpdate(
        name=None,
        vendor="qwen",
        provider=None,
        model_name=None,
        sort_order=None,
        is_featured=None,
        is_active=None,
        description="new desc",
    )
    out = await svc.update(m.id, body)

    assert m.name == "Demo"
    assert m.model_name == "deepseek-chat"
    assert m.vendor == "qwen"
    assert m.provider == "qwen"
    assert m.sort_order == 0
    assert m.description == "new desc"
    assert m.extra == {"keep": 1}
    assert out.vendor == "qwen"


@pytest.mark.asyncio
async def test_update_rejects_duplicate_model_code():
    m = _model(model_code="old")
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=_model(model_code="taken")))
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)

    with pytest.raises(BadRequestError, match="model_code 已存在"):
        await svc.update(m.id, ModelCatalogUpdate(model_code="taken"))
    assert m.model_code == "old"


@pytest.mark.asyncio
async def test_update_same_model_code_skips_dup_check():
    m = _model(model_code="same")
    db = _db()
    db.execute = AsyncMock()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)

    await svc.update(m.id, ModelCatalogUpdate(model_code="same"))

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_clear_key_takes_priority_over_new_key(monkeypatch):
    m = _model(vendor="deepseek", api_key_encrypted="old-enc")
    db = _db()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)
    monkeypatch.setattr(mod, "validate_api_key", lambda key, vendor: f"enc:{key}")

    await svc.update(m.id, ModelCatalogUpdate(clear_api_key=True, api_key="new-key"))

    assert m.api_key_encrypted is None


@pytest.mark.asyncio
async def test_update_sets_api_key_and_icon_variants(monkeypatch):
    m = _model(vendor="deepseek", extra={"icon": "old"})
    db = _db()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)
    monkeypatch.setattr(mod, "validate_api_key", lambda key, vendor: f"enc:{vendor}:{key}")

    await svc.update(m.id, ModelCatalogUpdate(api_key="sk-new", icon=" fresh "))
    assert m.api_key_encrypted == "enc:deepseek:sk-new"
    assert m.extra == {"icon": "fresh"}

    await svc.update(m.id, ModelCatalogUpdate(icon=None))
    assert m.extra == {}

    # 未显式传 icon 时不清除已有 icon
    m2 = _model(extra={"icon": "keep"})
    svc._get_builtin = AsyncMock(return_value=m2)
    await svc.update(m2.id, ModelCatalogUpdate(name="Renamed"))
    assert m2.extra == {"icon": "keep"}
    assert m2.name == "Renamed"


# ── publish / deprecate / delete ─────────────────────────────


@pytest.mark.asyncio
async def test_publish_sets_status():
    m = _model(publish_status=ModelPublishStatus.DRAFT.value)
    db = _db()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)

    out = await svc.publish(m.id)

    assert m.publish_status == ModelPublishStatus.PUBLISHED.value
    assert out.publish_status == ModelPublishStatus.PUBLISHED.value
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_deprecate_without_refs_does_not_need_force():
    m = _model(publish_status=ModelPublishStatus.PUBLISHED.value)
    db = _db()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=m)
    db.scalar = AsyncMock(side_effect=[0, 0])

    out = await svc.deprecate(m.id)

    assert out.publish_status == ModelPublishStatus.DEPRECATED.value
    assert m.is_active is False


@pytest.mark.asyncio
async def test_delete_rejects_published_and_soft_deletes_draft():
    published = _model(publish_status=ModelPublishStatus.PUBLISHED.value)
    db = _db()
    svc = AdminModelCatalogService(db)
    svc._get_builtin = AsyncMock(return_value=published)

    with pytest.raises(BadRequestError, match="请先下架再删除"):
        await svc.delete(published.id)

    draft = _model(publish_status=ModelPublishStatus.DRAFT.value)
    svc._get_builtin = AsyncMock(return_value=draft)
    await svc.delete(draft.id)
    assert draft.deleted_at is not None
    db.flush.assert_awaited()


# ── import_catalog ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_import_catalog_handles_errors_skip_and_upsert_with_icon():
    db = _db()
    existing = _model(model_code="exists", extra={"icon": "old", "keep": 1}, name="Old")
    results = [
        _result(one=None),  # new item
        _result(one=_model(model_code="no-upsert")),  # exists & upsert=False
        _result(one=existing),  # exists & upsert=True
    ]
    db.execute = AsyncMock(side_effect=results)
    added: list[ModelConfig] = []
    db.add = MagicMock(side_effect=added.append)
    svc = AdminModelCatalogService(db)

    body = ModelCatalogImportBody(
        items=[
            ModelCatalogImportItem(name="  ", vendor="qwen", model_name="m", model_code="  "),
            ModelCatalogImportItem(name="Bad", model_name="m", model_code="bad-status", publish_status="weird"),
            ModelCatalogImportItem(
                name="New",
                vendor="qwen",
                model_name=" qwen-plus ",
                model_code=" qwen-plus ",
                icon=" qwen ",
                publish_status="DEPRECATED",
            ),
            ModelCatalogImportItem(name="NoUpsert", model_name="m", model_code="no-upsert"),
            ModelCatalogImportItem(
                name="Updated",
                vendor="qwen",
                model_name="updated-model",
                model_code="exists",
                icon=" new-icon ",
                publish_status="published",
            ),
        ],
        upsert=False,
    )
    # 第三条与第五条需要 upsert：分两次调用更清晰
    result = await svc.import_catalog(
        ModelCatalogImportBody(
            items=body.items[:3],
            upsert=True,
        )
    )
    assert result.created == 1
    assert result.skipped == 2
    assert result.errors == ["缺少 model_code", "bad-status: publish_status 非法"]
    created = added[0]
    assert created.model_code == "qwen-plus"
    assert created.model_name == "qwen-plus"
    assert created.provider == "qwen"
    assert created.publish_status == ModelPublishStatus.DEPRECATED.value
    assert created.is_active is False
    assert created.extra == {"icon": "qwen"}

    # upsert=False：已存在则跳过
    db.execute = AsyncMock(return_value=_result(one=_model(model_code="exists")))
    skipped = await svc.import_catalog(
        ModelCatalogImportBody(
            items=[ModelCatalogImportItem(name="X", model_name="m", model_code="exists")],
            upsert=False,
        )
    )
    assert skipped.skipped == 1
    assert skipped.errors == ["exists: 已存在且未开启 upsert"]

    # upsert=True：更新元数据并覆盖 icon
    db.execute = AsyncMock(return_value=_result(one=existing))
    updated = await svc.import_catalog(
        ModelCatalogImportBody(
            items=[
                ModelCatalogImportItem(
                    name=" Updated ",
                    vendor="qwen",
                    model_name=" updated-model ",
                    model_code="exists",
                    icon=" new-icon ",
                    publish_status="published",
                )
            ],
            upsert=True,
        )
    )
    assert updated.updated == 1
    assert existing.name == "Updated"
    assert existing.provider == "qwen"
    assert existing.extra == {"icon": "new-icon", "keep": 1}
    assert existing.publish_status == ModelPublishStatus.PUBLISHED.value
    assert existing.is_active is True


@pytest.mark.asyncio
async def test_import_catalog_upsert_without_icon_keeps_extra():
    existing = _model(model_code="exists", extra="not-a-dict")
    db = _db()
    db.execute = AsyncMock(return_value=_result(one=existing))

    await AdminModelCatalogService(db).import_catalog(
        ModelCatalogImportBody(
            items=[ModelCatalogImportItem(name="X", model_name="m", model_code="exists")],
            upsert=True,
        )
    )

    assert existing.extra == "not-a-dict"
