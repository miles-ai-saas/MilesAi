"""``embedding_resolve``：KB 向量化模型的可用性解析（async / sync 双通道）。

入库（Celery，sync）与检索（API，async）必须给出**同一套**判定：任一通道漏掉
「停用/软删/未发布/无 Key」中的一项，症状都是「建 KB 成功、入库或检索时才 500」。
本文件对两条通道逐项对齐，并钉住「解析结果必须是副本」这一不变量。
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelPublishStatus, ModelVendor
from miles_portal.tenant.models.services.embedding_resolve import (
    get_default_embedding_model,
    get_default_embedding_model_sync,
    resolve_embedding_model,
    resolve_embedding_model_by_id,
    resolve_embedding_model_sync,
)

PLATFORM_KEY = "sk-platform-key-0123456789"
TENANT_KEY = "sk-tenant-key-0123456789"


def _model(**overrides: Any) -> ModelConfig:
    payload: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": None,
        "name": "bge-m3",
        "provider": ModelVendor.QWEN.value,
        "vendor": ModelVendor.QWEN.value,
        "model_name": "text-embedding-v3",
        "model_code": "text-embedding-v3",
        "model_type": ModelCapabilityType.EMBEDDING.value,
        "is_active": True,
        "publish_status": ModelPublishStatus.PUBLISHED.value,
        "extra": {"embedding_dimension": 1024},
        "api_key_encrypted": PLATFORM_KEY,
    }
    payload.update(overrides)
    return ModelConfig(**payload)


def _cred(**overrides: Any) -> Any:
    payload: dict[str, Any] = {"api_base": None, "api_key_encrypted": None, "is_active": True}
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _async_db(row: Any = None) -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute.return_value = result
    return db


def _sync_db(row: Any = None) -> MagicMock:
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute.return_value = result
    return db


# ---------------------------------------------------------------- async 通道


async def test_async_builtin_merges_byok_and_copies():
    model = _model()
    cred = _cred(api_key_encrypted=TENANT_KEY, api_base="https://proxy.example.com/v1")

    effective = await resolve_embedding_model(_async_db(cred), model, uuid4())

    assert effective is not model
    assert effective.api_key_encrypted == TENANT_KEY
    assert effective.api_base == "https://proxy.example.com/v1"
    assert model.api_key_encrypted == PLATFORM_KEY


async def test_async_builtin_without_any_key_is_rejected():
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await resolve_embedding_model(_async_db(None), _model(api_key_encrypted=None), uuid4())


async def test_async_local_model_needs_no_key():
    model = _model(api_key_encrypted=None, extra={"invoke_mode": "local"})

    effective = await resolve_embedding_model(_async_db(None), model, uuid4())

    assert effective.api_key_encrypted is None


async def test_async_inactive_model_is_rejected_before_credential_lookup():
    db = _async_db()

    with pytest.raises(BadRequestError, match="向量化模型已停用"):
        await resolve_embedding_model(db, _model(is_active=False), uuid4())

    db.execute.assert_not_awaited()


async def test_async_soft_deleted_model_is_rejected():
    with pytest.raises(BadRequestError, match="向量化模型不存在"):
        await resolve_embedding_model(_async_db(), _model(deleted_at=object()), uuid4())


async def test_async_deprecated_builtin_is_rejected():
    with pytest.raises(BadRequestError, match="未发布或已下架"):
        await resolve_embedding_model(
            _async_db(),
            _model(publish_status=ModelPublishStatus.DEPRECATED.value),
            uuid4(),
        )


async def test_async_custom_model_owned_by_tenant_is_accepted_and_copied():
    model = _model(tenant_id=uuid4(), publish_status=None)

    effective = await resolve_embedding_model(_async_db(), model, model.tenant_id)

    assert effective is not model
    assert effective.api_key_encrypted == PLATFORM_KEY


async def test_async_custom_model_of_other_tenant_is_rejected():
    with pytest.raises(BadRequestError, match="无权使用该向量化模型"):
        await resolve_embedding_model(_async_db(), _model(tenant_id=uuid4(), publish_status=None), uuid4())


async def test_async_custom_model_without_key_is_rejected():
    model = _model(tenant_id=uuid4(), publish_status=None, api_key_encrypted=None)

    with pytest.raises(BadRequestError, match="未配置 API Key"):
        await resolve_embedding_model(_async_db(), model, model.tenant_id)


async def test_async_non_embedding_model_is_rejected():
    """KB 绑定了对话模型：必须在解析期拦住，而不是把文本丢给 chat 接口。"""
    model = _model(model_type=ModelCapabilityType.LLM.value)

    with pytest.raises(BadRequestError):
        await resolve_embedding_model(_async_db(), model, uuid4())


# ---------------------------------------------------------------- sync 通道


def test_sync_matches_async_for_every_rejection():
    caller = uuid4()
    custom_owner = uuid4()
    cases = [
        (_model(is_active=False), caller, "向量化模型已停用"),
        (_model(deleted_at=object()), caller, "向量化模型不存在"),
        (_model(publish_status=ModelPublishStatus.DRAFT.value), caller, "未发布或已下架"),
        # 自定义模型：别人的租户 → 越权；自己的租户但无 Key → 缺 Key
        (_model(tenant_id=custom_owner, publish_status=None), caller, "无权使用该向量化模型"),
        (
            _model(tenant_id=custom_owner, publish_status=None, api_key_encrypted=None),
            custom_owner,
            "未配置 API Key",
        ),
        (_model(api_key_encrypted=None), caller, "未配置 API Key"),
    ]

    for model, tenant, message in cases:
        with pytest.raises(BadRequestError, match=message):
            resolve_embedding_model_sync(_sync_db(model), model.id, tenant)


def test_sync_missing_model_is_readable_400():
    with pytest.raises(BadRequestError, match="向量化模型不存在"):
        resolve_embedding_model_sync(_sync_db(None), uuid4(), uuid4())


def test_sync_builtin_merges_byok():
    model = _model()
    db = _sync_db()
    db.execute.side_effect = [
        _result_with(model),
        _result_with(_cred(api_key_encrypted=TENANT_KEY)),
    ]

    effective = resolve_embedding_model_sync(db, model.id, uuid4())

    assert effective.api_key_encrypted == TENANT_KEY
    assert model.api_key_encrypted == PLATFORM_KEY


def test_sync_custom_model_skips_credential_query():
    model = _model(tenant_id=uuid4(), publish_status=None)
    db = _sync_db(model)

    resolve_embedding_model_sync(db, model.id, model.tenant_id)

    assert db.execute.call_count == 1  # 只查模型本身


def _result_with(row: Any) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    return result


# ---------------------------------------------------------------- 按 id 解析


async def test_resolve_by_id_filters_deleted_and_delegates():
    model = _model()
    db = _async_db(model)

    effective = await resolve_embedding_model_by_id(db, model.id, uuid4())

    assert effective is not model
    assert "deleted_at IS NULL" in str(db.execute.await_args_list[0].args[0])


async def test_resolve_by_id_missing_is_readable_400():
    with pytest.raises(BadRequestError, match="向量化模型不存在"):
        await resolve_embedding_model_by_id(_async_db(None), uuid4(), uuid4())


# ---------------------------------------------------------------- 默认模型


async def test_async_default_model_missing_gives_seed_hint():
    with pytest.raises(BadRequestError, match="seed model-catalog"):
        await get_default_embedding_model(_async_db(None))


async def test_sync_default_model_missing_gives_seed_hint():
    with pytest.raises(BadRequestError, match="seed model-catalog"):
        get_default_embedding_model_sync(_sync_db(None))


async def test_async_default_model_filters_platform_active_embedding():
    model = _model()
    db = _async_db(model)

    assert await get_default_embedding_model(db) is model

    sql = str(db.execute.await_args.args[0])
    assert "deleted_at IS NULL" in sql
    assert "is_active IS true" in sql
    assert "tenant_id IS NULL" in sql
    assert "model_type = :" in sql


def test_sync_default_model_uses_same_conditions_as_async():
    """回归：两个入口曾各写一份 where —— 条件漂移会给出不同的「默认模型」。"""
    sync_db = _sync_db(_model())

    get_default_embedding_model_sync(sync_db)

    from miles_portal.tenant.models.services.embedding_resolve import _default_embedding_stmt

    assert str(sync_db.execute.call_args.args[0]) == str(_default_embedding_stmt())
