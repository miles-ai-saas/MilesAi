"""租户模型配置服务：可见性、内置不可改、BYOK 凭证与类型相关的 extra 校验。

关键边界：
- 内置模型（tenant_id 为空）未发布时对租户不可见，也不能改/删；
- embedding 的 ``embedding_dimension`` 必须与消费方同口径（int>0），否则建 KB 才报错；
- BYOK 凭证只对内置模型开放，删除凭证不影响模型行本身。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelPublishStatus, ModelVendor
from miles_core.tenant import TenantContext
from miles_portal.tenant.models.schemas.model import (
    ModelBuiltinCredentialsIn,
    ModelConfigCreate,
    ModelConfigUpdate,
)
from miles_portal.tenant.models.services import model as mod
from miles_portal.tenant.models.services.model import ModelService

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = list(rows)

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Rows:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_model(**kw) -> ModelConfig:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "自定义模型",
        "provider": "openai",
        "model_name": "gpt-x",
        "model_code": "gpt-x",
        "vendor": ModelVendor.OPENAI.value,
        "model_type": ModelCapabilityType.LLM.value,
        "description": None,
        "context_window": None,
        "publish_status": ModelPublishStatus.PUBLISHED.value,
        "badge": None,
        "sort_order": 0,
        "api_base": None,
        "api_key_encrypted": None,
        "is_active": True,
        "extra": {},
        "created_at": NOW,
        "updated_at": NOW,
    }
    return ModelConfig(**{**defaults, **kw})


def make_builtin(**kw) -> ModelConfig:
    return make_model(tenant_id=None, name="平台模型", **kw)


@pytest.fixture
def svc(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.delete = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows([]))
    db.get = AsyncMock(return_value=None)

    async def _refresh(row, *attrs):  # noqa: ANN001, ANN202
        if getattr(row, "id", None) is None:
            row.id = uuid4()
        if row.extra is None:
            row.extra = {}
        row.created_at = row.created_at or NOW

    db.refresh = AsyncMock(side_effect=_refresh)

    service = ModelService(db, make_ctx())
    service.repo = SimpleNamespace(
        get_by_id=AsyncMock(return_value=None),
        create=AsyncMock(),
        update_fields=AsyncMock(),
    )

    async def _create(**fields):  # noqa: ANN003, ANN202
        row = ModelConfig(**fields)
        # 列默认值由 DB 填充，这里手工补齐，避免 Out 校验拿到 None
        row.id = uuid4()
        row.created_at = NOW
        row.is_active = True
        service.repo.create.return_value = row
        return row

    service.repo.create = AsyncMock(side_effect=_create)

    stubs = SimpleNamespace(
        load_cred=AsyncMock(return_value=None),
        credential_status=MagicMock(return_value="missing"),
        mark_deleted=AsyncMock(),
    )
    monkeypatch.setattr(mod, "load_tenant_credential", stubs.load_cred)
    monkeypatch.setattr(mod, "credential_status", stubs.credential_status)
    monkeypatch.setattr(mod, "mark_deleted", stubs.mark_deleted)

    return SimpleNamespace(service=service, db=db, stubs=stubs)


# ── 元信息 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_catalog_meta_lists_supported_vendors_and_types(svc) -> None:
    meta = await svc.service.catalog_meta()

    assert [v.value for v in meta.vendors] == ["deepseek", "doubao", "qwen"]
    assert all(v.label for v in meta.vendors)
    assert len(meta.model_types) == len(mod.CATALOG_MODEL_TYPES)
    svc.db.execute.assert_not_awaited()


# ── 可见性与详情 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_config_hides_unpublished_builtin(svc) -> None:
    svc.service.repo.get_by_id.return_value = make_builtin(publish_status=ModelPublishStatus.DRAFT.value)

    with pytest.raises(NotFoundError):
        await svc.service.get_config(uuid4())


@pytest.mark.asyncio
async def test_get_config_rejects_missing_deleted_and_foreign(svc) -> None:
    with pytest.raises(NotFoundError):
        await svc.service.get_config(uuid4())

    deleted = make_model()
    deleted.deleted_at = NOW
    svc.service.repo.get_by_id.return_value = deleted
    with pytest.raises(NotFoundError):
        await svc.service.get_config(deleted.id)

    svc.service.repo.get_by_id.return_value = make_model(tenant_id=uuid4())
    with pytest.raises(ForbiddenError):
        await svc.service.get_config(uuid4())


@pytest.mark.asyncio
async def test_get_config_loads_credential_only_for_builtin(svc) -> None:
    builtin = make_builtin()
    svc.service.repo.get_by_id.return_value = builtin
    await svc.service.get_config(builtin.id)
    svc.stubs.load_cred.assert_awaited_once_with(svc.db, TENANT, builtin.id)

    svc.stubs.load_cred.reset_mock()
    custom = make_model()
    svc.service.repo.get_by_id.return_value = custom
    await svc.service.get_config(custom.id)
    svc.stubs.load_cred.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_config_allows_published_builtin(svc) -> None:
    builtin = make_builtin()
    svc.service.repo.get_by_id.return_value = builtin

    out = await svc.service.get_config(builtin.id)

    assert out.source == "builtin"
    assert out.publish_status == ModelPublishStatus.PUBLISHED.value


# ── 列表 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_configs_scopes_to_tenant_and_published_builtins(svc) -> None:
    rows = [make_builtin(), make_model()]
    svc.db.execute = AsyncMock(return_value=_Rows(rows))

    out = await svc.service.list_configs()

    assert [m.source for m in out] == ["builtin", "custom"]
    sql = str(svc.db.execute.await_args.args[0])
    # 租户自定义 OR 已发布内置 —— 未发布内置不得出现在列表里
    assert "agt_model_configs.tenant_id = " in sql
    assert "agt_model_configs.publish_status = " in sql
    assert "OR" in sql


@pytest.mark.asyncio
async def test_list_configs_applies_sql_filters(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))

    await svc.service.list_configs(vendor="qwen", model_type="embedding", source="custom")

    sql = str(svc.db.execute.await_args.args[0])
    assert "agt_model_configs.vendor = " in sql
    assert "agt_model_configs.model_type = " in sql
    assert "ORDER BY agt_model_configs.sort_order ASC" in sql


@pytest.mark.asyncio
async def test_list_configs_source_builtin_vs_custom(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))

    await svc.service.list_configs(source="builtin")
    assert "agt_model_configs.tenant_id IS NULL" in str(svc.db.execute.await_args.args[0])

    await svc.service.list_configs(source="custom")
    assert "agt_model_configs.tenant_id = " in str(svc.db.execute.await_args.args[0])


@pytest.mark.asyncio
async def test_list_configs_q_matches_name_code_and_model_name(svc) -> None:
    hit_name = make_model(name="Qwen 通义千问")
    hit_code = make_model(name="x", model_code="QWEN-plus")
    hit_model_name = make_model(name="y", model_code=None, model_name="qwen-max")
    miss = make_model(name="豆包", model_code="doubao-pro", model_name="doubao")
    svc.db.execute = AsyncMock(return_value=_Rows([hit_name, hit_code, hit_model_name, miss]))

    out = await svc.service.list_configs(q="Qwen")

    assert {m.id for m in out} == {hit_name.id, hit_code.id, hit_model_name.id}


@pytest.mark.asyncio
async def test_list_configs_q_tolerates_null_fields(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([make_model(name=None, model_code=None, model_name=None)]))

    assert await svc.service.list_configs(q="x") == []


@pytest.mark.asyncio
async def test_list_configs_loads_credential_per_builtin(svc) -> None:
    builtins = [make_builtin(), make_builtin()]
    svc.db.execute = AsyncMock(return_value=_Rows(builtins))

    await svc.service.list_configs()

    assert svc.stubs.load_cred.await_count == 2


# ── 输出映射 ───────────────────────────────────────────────────


def test_to_out_hides_publish_status_for_custom(svc) -> None:
    out = mod._to_out(make_model(), None)
    assert out.publish_status is None
    assert out.source == "custom"


def test_to_out_has_api_key_flag_driven_by_credential_status(svc) -> None:
    svc.stubs.credential_status.return_value = "platform"
    assert mod._to_out(make_model(), None).has_api_key is True

    svc.stubs.credential_status.return_value = "missing"
    assert mod._to_out(make_model(), None).has_api_key is False


def test_to_out_uses_empty_dict_for_null_extra(svc) -> None:
    assert mod._to_out(make_model(extra=None), None).extra == {}


# ── 创建 ───────────────────────────────────────────────────────


def _create(**kw) -> ModelConfigCreate:
    defaults = {"name": "新模型", "model_name": "m"}
    return ModelConfigCreate(**{**defaults, **kw})


@pytest.mark.asyncio
async def test_create_defaults_vendor_provider_and_publish_status(svc) -> None:
    out = await svc.service.create_config(_create())

    fields = svc.service.repo.create.await_args.kwargs
    assert fields["vendor"] == ModelVendor.OTHER.value
    assert fields["provider"] == ModelVendor.OTHER.value
    assert fields["publish_status"] == ModelPublishStatus.PUBLISHED.value
    assert fields["tenant_id"] == TENANT
    assert out.source == "custom"


@pytest.mark.asyncio
async def test_create_keeps_explicit_provider(svc) -> None:
    await svc.service.create_config(_create(vendor="qwen", provider="dashscope"))

    fields = svc.service.repo.create.await_args.kwargs
    assert fields["vendor"] == "qwen"
    assert fields["provider"] == "dashscope"


@pytest.mark.asyncio
async def test_create_validates_api_key_before_persist(svc) -> None:
    await svc.service.create_config(_create(vendor="deepseek", api_key="  sk-abcdefgh  "))

    assert svc.service.repo.create.await_args.kwargs["api_key_encrypted"] == "sk-abcdefgh"


@pytest.mark.asyncio
async def test_create_blank_api_key_stored_as_none(svc) -> None:
    await svc.service.create_config(_create(api_key="   "))

    assert svc.service.repo.create.await_args.kwargs["api_key_encrypted"] is None


@pytest.mark.asyncio
async def test_create_rejects_invalid_api_key(svc) -> None:
    with pytest.raises(BadRequestError, match="sk-"):
        await svc.service.create_config(_create(vendor="deepseek", api_key="plain-key-123"))

    svc.service.repo.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("dim", [None, 0, -1, "1024", 1024.0, True])
async def test_create_embedding_requires_positive_int_dimension(svc, dim) -> None:
    # 消费方要求 isinstance(int) 且 >0，这里必须同口径
    with pytest.raises(BadRequestError, match="embedding_dimension"):
        await svc.service.create_config(_create(model_type=ModelCapabilityType.EMBEDDING.value, extra={"embedding_dimension": dim}))

    svc.service.repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_embedding_accepts_positive_int(svc) -> None:
    out = await svc.service.create_config(_create(model_type=ModelCapabilityType.EMBEDDING.value, extra={"embedding_dimension": 1024}))

    assert out.id is not None


@pytest.mark.asyncio
async def test_create_embedding_rejects_unknown_invoke_mode(svc) -> None:
    with pytest.raises(BadRequestError, match="invoke_mode"):
        await svc.service.create_config(
            _create(
                model_type=ModelCapabilityType.EMBEDDING.value,
                extra={"embedding_dimension": 1024, "invoke_mode": "magic"},
            )
        )


@pytest.mark.asyncio
async def test_create_embedding_accepts_known_invoke_mode_case_insensitively(svc) -> None:
    await svc.service.create_config(
        _create(
            model_type=ModelCapabilityType.EMBEDDING.value,
            extra={"embedding_dimension": 1024, "invoke_mode": "  LOCAL  "},
        )
    )

    svc.service.repo.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_embedding_ignores_blank_invoke_mode(svc) -> None:
    await svc.service.create_config(_create(model_type=ModelCapabilityType.EMBEDDING.value, extra={"embedding_dimension": 8, "invoke_mode": "  "}))

    svc.service.repo.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_rerank_validates_invoke_mode_only(svc) -> None:
    await svc.service.create_config(_create(model_type=ModelCapabilityType.RERANK.value, extra={}))

    with pytest.raises(BadRequestError, match="rerank invoke_mode"):
        await svc.service.create_config(_create(model_type=ModelCapabilityType.RERANK.value, extra={"invoke_mode": "nope"}))


@pytest.mark.asyncio
async def test_create_llm_skips_type_extra_checks(svc) -> None:
    # 非 embedding/rerank 不应因缺维度被拦
    await svc.service.create_config(_create(model_type=ModelCapabilityType.LLM.value, extra={}))

    svc.service.repo.create.assert_awaited_once()


# ── 更新 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_rejects_builtin(svc) -> None:
    svc.service.repo.get_by_id.return_value = make_builtin()

    with pytest.raises(BadRequestError, match="内置模型不可修改"):
        await svc.service.update_config(uuid4(), ModelConfigUpdate(name="x"))

    svc.service.repo.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_patches_only_given_fields(svc) -> None:
    model = make_model()
    svc.service.repo.get_by_id.return_value = model

    await svc.service.update_config(model.id, ModelConfigUpdate(name="改名"))

    assert svc.service.repo.update_fields.await_args.args[1] == {"name": "改名"}


@pytest.mark.asyncio
async def test_update_vendor_also_sets_provider(svc) -> None:
    model = make_model()
    svc.service.repo.get_by_id.return_value = model

    await svc.service.update_config(model.id, ModelConfigUpdate(vendor="qwen"))

    data = svc.service.repo.update_fields.await_args.args[1]
    assert data == {"vendor": "qwen", "provider": "qwen"}


@pytest.mark.asyncio
async def test_update_keeps_explicit_provider(svc) -> None:
    model = make_model()
    svc.service.repo.get_by_id.return_value = model

    await svc.service.update_config(model.id, ModelConfigUpdate(vendor="qwen", provider="dashscope"))

    data = svc.service.repo.update_fields.await_args.args[1]
    assert data["provider"] == "dashscope"


@pytest.mark.asyncio
async def test_update_api_key_normalizes_and_can_clear(svc) -> None:
    model = make_model(vendor="deepseek")
    svc.service.repo.get_by_id.return_value = model

    await svc.service.update_config(model.id, ModelConfigUpdate(api_key="  sk-abcdefgh  "))
    assert model.api_key_encrypted == "sk-abcdefgh"

    await svc.service.update_config(model.id, ModelConfigUpdate(api_key="   "))
    assert model.api_key_encrypted is None


@pytest.mark.asyncio
async def test_update_rejects_invalid_api_key(svc) -> None:
    model = make_model(vendor="deepseek")
    svc.service.repo.get_by_id.return_value = model

    with pytest.raises(BadRequestError):
        await svc.service.update_config(model.id, ModelConfigUpdate(api_key="12345678"))

    svc.service.repo.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_embedding_extra_requires_valid_dimension(svc) -> None:
    """create 拦得住的非法维度，update 也必须拦住 —— 否则可以 PATCH 回非法状态。"""
    model = make_model(
        model_type=ModelCapabilityType.EMBEDDING.value,
        extra={"embedding_dimension": 1024},
    )
    svc.service.repo.get_by_id.return_value = model

    with pytest.raises(BadRequestError, match="embedding_dimension"):
        await svc.service.update_config(model.id, ModelConfigUpdate(extra={"embedding_dimension": "1024"}))

    svc.service.repo.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_embedding_extra_missing_dimension_rejected(svc) -> None:
    model = make_model(
        model_type=ModelCapabilityType.EMBEDDING.value,
        extra={"embedding_dimension": 1024},
    )
    svc.service.repo.get_by_id.return_value = model

    with pytest.raises(BadRequestError, match="embedding_dimension"):
        await svc.service.update_config(model.id, ModelConfigUpdate(extra={}))


@pytest.mark.asyncio
async def test_update_switching_to_embedding_validates_existing_extra(svc) -> None:
    model = make_model(model_type=ModelCapabilityType.LLM.value, extra={})
    svc.service.repo.get_by_id.return_value = model

    with pytest.raises(BadRequestError, match="embedding_dimension"):
        await svc.service.update_config(model.id, ModelConfigUpdate(model_type=ModelCapabilityType.EMBEDDING.value))


@pytest.mark.asyncio
async def test_update_unrelated_field_skips_type_validation(svc) -> None:
    # 历史行维度存错时，改名不该被拦（留给运维按需修）
    model = make_model(model_type=ModelCapabilityType.EMBEDDING.value, extra={"embedding_dimension": "1024"})
    svc.service.repo.get_by_id.return_value = model

    await svc.service.update_config(model.id, ModelConfigUpdate(name="改名"))

    svc.service.repo.update_fields.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_rerank_invoke_mode_validated(svc) -> None:
    model = make_model(model_type=ModelCapabilityType.RERANK.value, extra={})
    svc.service.repo.get_by_id.return_value = model

    with pytest.raises(BadRequestError, match="rerank invoke_mode"):
        await svc.service.update_config(model.id, ModelConfigUpdate(extra={"invoke_mode": "x"}))


# ── 删除 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_rejects_builtin(svc) -> None:
    svc.service.repo.get_by_id.return_value = make_builtin()

    with pytest.raises(BadRequestError, match="内置模型不可删除"):
        await svc.service.delete_config(uuid4())

    svc.stubs.mark_deleted.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_soft_deletes_custom(svc) -> None:
    model = make_model()
    svc.service.repo.get_by_id.return_value = model

    await svc.service.delete_config(model.id)

    svc.stubs.mark_deleted.assert_awaited_once_with(svc.db, model)


# ── BYOK 凭证 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upsert_credentials_rejects_custom_model(svc) -> None:
    svc.service.repo.get_by_id.return_value = make_model()

    with pytest.raises(BadRequestError, match="仅内置模型"):
        await svc.service.upsert_builtin_credentials(uuid4(), ModelBuiltinCredentialsIn(api_key="sk-abcdefgh"))


@pytest.mark.asyncio
async def test_upsert_credentials_creates_row(svc) -> None:
    builtin = make_builtin(vendor="deepseek")
    svc.service.repo.get_by_id.return_value = builtin
    svc.stubs.load_cred.side_effect = [None, SimpleNamespace(api_key_encrypted="sk-abcdefgh")]

    await svc.service.upsert_builtin_credentials(builtin.id, ModelBuiltinCredentialsIn(api_key="  sk-abcdefgh  ", api_base="https://x.y"))

    cred = svc.db.add.call_args.args[0]
    assert cred.tenant_id == TENANT
    assert cred.model_config_id == builtin.id
    assert cred.api_key_encrypted == "sk-abcdefgh"
    assert cred.api_base == "https://x.y"
    assert cred.is_active is True
    svc.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_upsert_credentials_updates_existing_row(svc) -> None:
    builtin = make_builtin(vendor="deepseek")
    svc.service.repo.get_by_id.return_value = builtin
    existing = SimpleNamespace(api_key_encrypted="old", api_base="https://old", is_active=False)
    svc.stubs.load_cred.return_value = existing

    await svc.service.upsert_builtin_credentials(builtin.id, ModelBuiltinCredentialsIn(api_key="sk-abcdefgh"))

    assert existing.api_key_encrypted == "sk-abcdefgh"
    assert existing.is_active is True
    assert existing.api_base == "https://old"  # 未传则保留
    svc.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_credentials_updates_api_base_when_supplied(svc) -> None:
    builtin = make_builtin(vendor="deepseek")
    svc.service.repo.get_by_id.return_value = builtin
    existing = SimpleNamespace(api_key_encrypted="old", api_base="https://old", is_active=True)
    svc.stubs.load_cred.return_value = existing

    await svc.service.upsert_builtin_credentials(builtin.id, ModelBuiltinCredentialsIn(api_key="sk-abcdefgh", api_base="https://new"))

    assert existing.api_base == "https://new"


@pytest.mark.asyncio
async def test_upsert_credentials_validates_key_before_write(svc) -> None:
    builtin = make_builtin(vendor="qwen")
    svc.service.repo.get_by_id.return_value = builtin

    with pytest.raises(BadRequestError, match="sk-"):
        await svc.service.upsert_builtin_credentials(builtin.id, ModelBuiltinCredentialsIn(api_key="plain-1234"))

    svc.db.add.assert_not_called()
    svc.db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_credentials_rejects_custom_model(svc) -> None:
    svc.service.repo.get_by_id.return_value = make_model()

    with pytest.raises(BadRequestError, match="仅内置模型"):
        await svc.service.delete_builtin_credentials(uuid4())


@pytest.mark.asyncio
async def test_delete_credentials_removes_row(svc) -> None:
    builtin = make_builtin()
    svc.service.repo.get_by_id.return_value = builtin
    cred = SimpleNamespace(api_key_encrypted="k")
    svc.stubs.load_cred.return_value = cred

    out = await svc.service.delete_builtin_credentials(builtin.id)

    svc.db.delete.assert_awaited_once_with(cred)
    assert out.source == "builtin"


@pytest.mark.asyncio
async def test_delete_credentials_without_row_is_noop(svc) -> None:
    builtin = make_builtin()
    svc.service.repo.get_by_id.return_value = builtin
    svc.stubs.load_cred.return_value = None

    await svc.service.delete_builtin_credentials(builtin.id)

    svc.db.delete.assert_not_awaited()
    svc.db.flush.assert_not_awaited()
