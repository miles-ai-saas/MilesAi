"""重排模型解析：内置 BYOK 合并、租户自定义校验与同步/异步一致性。

回归背景：

- 同步路径（脚本/Worker）与异步路径（检索接口）曾各自复制一份校验逻辑，
  两边的「停用 / 未发布 / 未配 Key」判断顺序与文案必须完全一致 —— 否则同一个模型
  在接口里报 400、在脚本里静默跑失败，排查成本极高；
- ``_apply_builtin_credential`` 必须返回**副本**：直接改 ORM 行会把租户的 BYOK
  写回平台模型缓存，污染同进程其它租户的请求。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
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
    resolve_rerank_model_sync,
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


class _FakeSyncDB:
    def __init__(self, model):
        self._model = model

    def execute(self, _stmt):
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


# ── 同步路径与异步路径一致 ───────────────────────────────────


def _sync_case(model, cred=None):
    with (
        patch.object(mod, "_load_tenant_credential_sync", MagicMock(return_value=cred)),
    ):
        return resolve_rerank_model_sync(_FakeSyncDB(model), MODEL_ID, TENANT)


@pytest.mark.parametrize(
    ("model", "message"),
    [
        (make_model(is_active=False), "已停用"),
        (make_model(publish_status="draft"), "未发布或已下架"),
        (make_model(is_builtin=False, tenant_id=uuid4(), api_key_encrypted="k"), "无权使用该重排模型"),
        (make_model(is_builtin=False, tenant_id=TENANT, api_key_encrypted=None), "未配置 API Key"),
    ],
)
def test_sync_and_async_report_same_errors(model, message, _stub_type_check):
    with pytest.raises(BadRequestError, match=message):
        _sync_case(model)


def test_sync_rejects_missing_row():
    with pytest.raises(BadRequestError, match="重排模型不存在"):
        resolve_rerank_model_sync(_FakeSyncDB(None), MODEL_ID, TENANT)


def test_sync_applies_same_byok_merge():
    model = make_model(api_key_encrypted="enc-platform")
    out = _sync_case(model, make_cred())
    assert out.api_key_encrypted == "enc-tenant-key"
    assert out.api_base == "https://tenant.example.com"


def test_sync_tenant_custom_returns_row():
    model = make_model(is_builtin=False, tenant_id=TENANT, api_key_encrypted="enc")
    assert _sync_case(model) is model


# ── 同步凭证加载 ─────────────────────────────────────────────


def test_sync_credential_loader_uses_active_flag():
    from miles_portal.tenant.models.services.rerank_resolve import _load_tenant_credential_sync

    captured: list = []

    class _DB:
        def execute(self, stmt):
            captured.append(str(stmt))
            return _FakeResult("row")

    assert _load_tenant_credential_sync(_DB(), TENANT, MODEL_ID) == "row"
    # 只用 is_active 的凭证：软失效（is_active=False）的 Key 不能被检索精排复用
    assert "is_active IS true" in captured[0]
    assert "model_config_id = :model_config_id_1" in captured[0]
    assert "tenant_id = :tenant_id_1" in captured[0]


# ── by_id 成功路径 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_by_id_returns_effective_model():
    model = make_model(api_key_encrypted="enc-platform")
    with patch.object(mod, "load_tenant_credential", return_value=make_cred()):
        out = await resolve_rerank_model_by_id(_FakeAsyncDB(model), MODEL_ID, TENANT)
    assert out.api_key_encrypted == "enc-tenant-key"


def test_sync_by_id_returns_effective_model():
    model = make_model(api_key_encrypted="enc-platform")
    out = _sync_case(model, make_cred())
    assert out.api_base == "https://tenant.example.com"


@pytest.mark.asyncio
async def test_async_tenant_custom_returns_row():
    model = make_model(is_builtin=False, tenant_id=TENANT, api_key_encrypted="enc")
    assert await resolve_rerank_model(_FakeAsyncDB(None), model, TENANT) is model
