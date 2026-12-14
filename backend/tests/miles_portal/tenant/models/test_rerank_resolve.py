"""重排模型解析：内置 BYOK 合并与租户自定义校验。

回归背景：

- 「停用 / 未发布 / 未配 Key」的判断顺序与文案必须稳定 —— 否则同一个模型在不同
  入口报不同错误，排查成本极高；
- ``_apply_builtin_credential`` 必须返回**副本**：直接改 ORM 行会把租户的 BYOK
  写回平台模型缓存，污染同进程其它租户的请求。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.model.catalog import ModelPublishStatus
from miles_portal.tenant.models.services import rerank_resolve as mod
from miles_portal.tenant.models.services.rerank_resolve import (
    _apply_builtin_credential,
    _ensure_tenant_custom,
    resolve_rerank_model,
    resolve_rerank_model_by_id,
)

TENANT = uuid4()
MODEL_ID = uuid4()


def make_model(**over):
    data = {
        "id": MODEL_ID,
        "tenant_id": None,
        "name": "bge-reranker",
        "is_builtin": True,
        "is_active": True,
        "publish_status": ModelPublishStatus.PUBLISHED.value,
        "api_base": "https://platform.example.com",
        "api_key_encrypted": None,
        "vendor": "openai",
    }
    data.update(over)
    return SimpleNamespace(**data)


def make_cred(**over):
    data = {
        "api_base": "https://tenant.example.com",
        "api_key_encrypted": "enc-tenant-key",
    }
    data.update(over)
    return SimpleNamespace(**data)


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _FakeAsyncDB:
    def __init__(self, model):
        self._model = model

    async def execute(self, _stmt):
        return _FakeResult(self._model)


# ── 前置校验 ─────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _stub_type_check():
    """``ensure_rerank_model_type`` 走 integrations 注册表，此处用桩隔离。"""
    with patch.object(mod, "ensure_rerank_model_type") as m:
        yield m


@pytest.mark.asyncio
async def test_async_rejects_inactive_model(_stub_type_check):
    with pytest.raises(BadRequestError, match="已停用"):
        await resolve_rerank_model(_FakeAsyncDB(None), make_model(is_active=False), TENANT)
    _stub_type_check.assert_called_once()


@pytest.mark.asyncio
async def test_async_rejects_unpublished_builtin():
    with pytest.raises(BadRequestError, match="未发布或已下架"):
        await resolve_rerank_model(_FakeAsyncDB(None), make_model(publish_status="draft"), TENANT)


@pytest.mark.asyncio
async def test_builtin_without_any_key_reports_actionable_message():
    with pytest.raises(BadRequestError, match="未配置 API Key，请在模型供应商页配置密钥"):
        await resolve_rerank_model(_FakeAsyncDB(None), make_model(), TENANT)


@pytest.mark.asyncio
async def test_builtin_uses_platform_key_when_no_tenant_credential():
    model = make_model(api_key_encrypted="enc-platform")
    with patch.object(mod, "load_tenant_credential", return_value=None):
        out = await resolve_rerank_model(_FakeAsyncDB(None), model, TENANT)
    assert out.api_key_encrypted == "enc-platform"
    assert out is not model


@pytest.mark.asyncio
async def test_builtin_merges_tenant_byok():
    model = make_model(api_key_encrypted="enc-platform")
    with patch.object(mod, "load_tenant_credential", return_value=make_cred()):
        out = await resolve_rerank_model(_FakeAsyncDB(None), model, TENANT)
    assert out.api_key_encrypted == "enc-tenant-key"
    assert out.api_base == "https://tenant.example.com"
    # 原模型不得被改写：否则同一进程内其它租户会串用这份 Key
    assert model.api_key_encrypted == "enc-platform"
    assert model.api_base == "https://platform.example.com"


@pytest.mark.asyncio
async def test_builtin_keeps_platform_base_when_cred_has_empty_base():
    model = make_model(api_key_encrypted="enc-platform")
    with patch.object(mod, "load_tenant_credential", return_value=make_cred(api_base=None)):
        out = await resolve_rerank_model(_FakeAsyncDB(None), model, TENANT)
    assert out.api_base == "https://platform.example.com"
    assert out.api_key_encrypted == "enc-tenant-key"


# ── 租户自定义 ───────────────────────────────────────────────


def test_tenant_custom_rejects_foreign_model():
    with pytest.raises(BadRequestError, match="无权使用该重排模型"):
        _ensure_tenant_custom(make_model(is_builtin=False, tenant_id=uuid4(), api_key_encrypted="k"), TENANT)


def test_tenant_custom_requires_key():
    model = make_model(is_builtin=False, tenant_id=TENANT, api_key_encrypted=None)
    with pytest.raises(BadRequestError, match="未配置 API Key"):
        _ensure_tenant_custom(model, TENANT)


def test_tenant_custom_returns_same_row():
    model = make_model(is_builtin=False, tenant_id=TENANT, api_key_encrypted="enc")
    assert _ensure_tenant_custom(model, TENANT) is model


def test_apply_builtin_credential_returns_copy():
    model = make_model(api_key_encrypted="enc-a")
    effective = _apply_builtin_credential(model, None)
    assert effective is not model
    assert effective.api_key_encrypted == "enc-a"


# ── by_id 解析 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_by_id_rejects_missing_row():
    with pytest.raises(BadRequestError, match="重排模型不存在"):
        await resolve_rerank_model_by_id(_FakeAsyncDB(None), MODEL_ID, TENANT)


@pytest.mark.asyncio
async def test_resolve_by_id_applies_validation():
    model = make_model(is_active=False)
    with pytest.raises(BadRequestError, match="已停用"):
        await resolve_rerank_model_by_id(_FakeAsyncDB(model), MODEL_ID, TENANT)


# ── by_id 成功路径 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_by_id_returns_effective_model():
    model = make_model(api_key_encrypted="enc-platform")
    with patch.object(mod, "load_tenant_credential", return_value=make_cred()):
        out = await resolve_rerank_model_by_id(_FakeAsyncDB(model), MODEL_ID, TENANT)
    assert out.api_key_encrypted == "enc-tenant-key"


@pytest.mark.asyncio
async def test_async_tenant_custom_returns_row():
    model = make_model(is_builtin=False, tenant_id=TENANT, api_key_encrypted="enc")
    assert await resolve_rerank_model(_FakeAsyncDB(None), model, TENANT) is model
