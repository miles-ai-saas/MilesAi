"""``model_resolve``：对话/多模态 ModelConfig 的有效性解析。

这是所有 LLM 调用的最后一道闸门：放行一个不该用的模型，等于用别人的 Key、
调用已下架的模型，或把已删除的配置继续跑下去。本文件按
「停用 → 软删 → 内置发布态 → 租户归属 → BYOK 合并 → Key 校验」逐项钉住。
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelPublishStatus, ModelVendor
from miles_portal.tenant.models.services.model_resolve import (
    credential_status,
    load_tenant_credential,
    resolve_model_by_id,
    resolve_model_for_invoke,
)

PLATFORM_KEY = "sk-platform-key-0123456789"
TENANT_KEY = "sk-tenant-key-0123456789"


def _model(**overrides: Any) -> ModelConfig:
    payload: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": None,
        "name": "gpt-mini",
        "provider": ModelVendor.OPENAI.value,
        "vendor": ModelVendor.OPENAI.value,
        "model_name": "gpt-4o-mini",
        "model_code": "gpt-4o-mini",
        "model_type": ModelCapabilityType.LLM.value,
        "is_active": True,
        "publish_status": ModelPublishStatus.PUBLISHED.value,
        "extra": {},
        "api_key_encrypted": PLATFORM_KEY,
    }
    payload.update(overrides)
    return ModelConfig(**payload)


def _cred(**overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "api_base": None,
        "api_key_encrypted": None,
        "is_active": True,
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _db(row: Any = None) -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute.return_value = result
    return db


# ---------------------------------------------------------------- 拒绝路径


async def test_inactive_model_is_rejected_before_any_query():
    db = _db()

    with pytest.raises(BadRequestError, match="模型已停用"):
        await resolve_model_for_invoke(db, _model(is_active=False), uuid4())

    db.execute.assert_not_awaited()


async def test_soft_deleted_model_is_rejected():
    """回归：软删只写 ``deleted_at``，``is_active`` 仍为 True。

    ``agent.model_config`` 这类关系对象不经过 ``resolve_model_by_id`` 的过滤，
    漏判会让已删除的模型继续被调用。
    """
    db = _db()

    with pytest.raises(BadRequestError, match="模型配置不存在"):
        await resolve_model_for_invoke(db, _model(deleted_at=object()), uuid4())


async def test_unpublished_builtin_is_rejected():
    db = _db()

    with pytest.raises(BadRequestError, match="未发布或已下架"):
        await resolve_model_for_invoke(
            db,
            _model(publish_status=ModelPublishStatus.DRAFT.value),
            uuid4(),
        )


async def test_other_tenants_custom_model_is_rejected():
    db = _db()
    model = _model(tenant_id=uuid4(), publish_status=None)

    with pytest.raises(BadRequestError, match="无权使用该模型配置"):
        await resolve_model_for_invoke(db, model, uuid4())


async def test_custom_model_without_key_is_rejected():
    model = _model(tenant_id=uuid4(), publish_status=None, api_key_encrypted=None)

    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await resolve_model_for_invoke(_db(), model, model.tenant_id)


async def test_builtin_without_platform_or_tenant_key_is_rejected():
    model = _model(api_key_encrypted=None)

    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await resolve_model_for_invoke(_db(row=None), model, uuid4())


async def test_dirty_api_key_is_turned_into_actionable_message():
    """库里存了 ``Error: 401`` 这类脏 key：调用前就要给出可操作的配置提示。"""
    model = _model(api_key_encrypted="Error: invalid api key")

    with pytest.raises(BadRequestError, match="API Key 无效") as exc:
        await resolve_model_for_invoke(_db(), model, uuid4())

    assert "模型供应商" in exc.value.message


# ---------------------------------------------------------------- BYOK 合并


async def test_builtin_merges_tenant_byok_without_mutating_the_row():
    model = _model()
    cred = _cred(api_key_encrypted=TENANT_KEY, api_base="https://proxy.example.com/v1")
    db = _db(row=cred)

    effective = await resolve_model_for_invoke(db, model, uuid4())

    assert effective is not model  # 返回副本
    assert effective.api_key_encrypted == TENANT_KEY
    assert effective.api_base == "https://proxy.example.com/v1"
    assert model.api_key_encrypted == PLATFORM_KEY  # 原行未被改写
    assert model.api_base is None


async def test_byok_with_only_key_keeps_platform_api_base():
    model = _model(api_base="https://api.openai.com/v1")

    effective = await resolve_model_for_invoke(_db(row=_cred(api_key_encrypted=TENANT_KEY)), model, uuid4())

    assert effective.api_key_encrypted == TENANT_KEY
    assert effective.api_base == "https://api.openai.com/v1"


async def test_byok_with_empty_fields_falls_back_to_platform():
    model = _model()

    effective = await resolve_model_for_invoke(_db(row=_cred(api_key_encrypted="", api_base="")), model, uuid4())

    assert effective.api_key_encrypted == PLATFORM_KEY


async def test_custom_model_does_not_look_up_credentials():
    model = _model(tenant_id=uuid4(), publish_status=None, api_key_encrypted=TENANT_KEY)
    db = _db()

    effective = await resolve_model_for_invoke(db, model, model.tenant_id)

    db.execute.assert_not_awaited()  # 自定义模型没有 BYOK 概念
    assert effective.api_key_encrypted == TENANT_KEY


# ---------------------------------------------------------------- credential 查询


async def test_load_tenant_credential_filters_tenant_model_and_active():
    db = _db(row=_cred())
    tenant_id, model_id = uuid4(), uuid4()

    assert await load_tenant_credential(db, tenant_id, model_id) is not None

    sql = str(db.execute.await_args.args[0])
    # 凭证以 is_active 表达失效（删除是硬删，不走 deleted_at）
    assert "is_active IS true" in sql
    assert "tenant_id = :" in sql
    assert "model_config_id = :" in sql


# ---------------------------------------------------------------- 按 id 解析


async def test_resolve_by_id_missing_model_is_readable_400():
    with pytest.raises(BadRequestError, match="模型配置不存在"):
        await resolve_model_by_id(_db(row=None), uuid4(), uuid4())


async def test_resolve_by_id_filters_deleted_then_delegates():
    model = _model()
    db = _db(row=model)
    tenant_id = uuid4()

    effective = await resolve_model_by_id(db, model.id, tenant_id)

    assert effective is not model
    sql = str(db.execute.await_args_list[0].args[0])
    assert "deleted_at IS NULL" in sql


# ---------------------------------------------------------------- UI 状态


@pytest.mark.parametrize(
    ("model", "cred", "expected"),
    [
        # 租户自定义：有 key → tenant，无 key → missing
        (_model(tenant_id=uuid4(), publish_status=None, api_key_encrypted=TENANT_KEY), None, "tenant"),
        (_model(tenant_id=uuid4(), publish_status=None, api_key_encrypted=None), None, "missing"),
        # 内置：平台 key → platform，仅租户 key → tenant，都没有 → missing
        (_model(), None, "platform"),
        (_model(api_key_encrypted=None), _cred(api_key_encrypted=TENANT_KEY), "tenant"),
        (_model(api_key_encrypted=None), _cred(api_key_encrypted=None), "missing"),
        (_model(api_key_encrypted=None), None, "missing"),
    ],
)
def test_credential_status(model: ModelConfig, cred: Any, expected: str):
    assert credential_status(model, cred) == expected


def test_local_embedding_model_reports_platform_without_key():
    """本地 BGE 不需要 Key：UI 不能显示成「缺失」。"""
    model = _model(
        model_type=ModelCapabilityType.EMBEDDING.value,
        extra={"invoke_mode": "local"},
        api_key_encrypted=None,
    )

    assert credential_status(model, None) == "platform"
