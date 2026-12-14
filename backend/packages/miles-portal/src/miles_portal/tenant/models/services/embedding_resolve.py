"""
解析知识库绑定的向量化 ModelConfig（含 BYOK 与权限）。

职责
----
- 内置模型：合并 ``ModelTenantCredential``；``invoke_mode=local`` 不要求 API Key
- 租户自定义：校验 ``tenant_id`` 归属与 Key
- ``get_default_embedding_model*``：创建 KB 未指定 embedding 时的内置 BGE

链路
----
L1 kb 域 ``tenant.kb.services.embeddings.embed_*``
→ ``resolve_embedding_model_*`` → ``build_embeddings`` → ``registry`` Provider
"""

from __future__ import annotations

from copy import copy
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from miles_common.exceptions import BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import (
    BUILTIN_EMBEDDING_DEFAULT_CODE,
    ModelCapabilityType,
    ModelPublishStatus,
)
from miles_core.models.model.tenant_credential import ModelTenantCredential
from miles_core.soft_delete import is_marked_deleted, not_deleted
from miles_integrations.embeddings.constants import INVOKE_MODE_LOCAL
from miles_integrations.embeddings.model_meta import (
    ensure_embedding_model_type,
    invoke_mode_from_model,
)
from miles_portal.tenant.models.services.model_resolve import load_tenant_credential


def _load_tenant_credential_sync(db: Session, tenant_id: UUID, model_config_id: UUID) -> ModelTenantCredential | None:
    return db.execute(
        select(ModelTenantCredential).where(
            ModelTenantCredential.tenant_id == tenant_id,
            ModelTenantCredential.model_config_id == model_config_id,
            ModelTenantCredential.is_active.is_(True),
        )
    ).scalar_one_or_none()


def _apply_builtin_credential(model: ModelConfig, cred: ModelTenantCredential | None) -> ModelConfig:
    """内置模型：合并租户 BYOK；local 模式不要求 api_key。"""
    effective = copy(model)
    if cred:
        if cred.api_base:
            effective.api_base = cred.api_base
        if cred.api_key_encrypted:
            effective.api_key_encrypted = cred.api_key_encrypted
    if invoke_mode_from_model(effective) == INVOKE_MODE_LOCAL:
        return effective
    if not effective.api_key_encrypted:
        raise BadRequestError(f"向量化模型「{model.name}」未配置 API Key，请在模型供应商页配置密钥")
    return effective


def _ensure_tenant_custom(model: ModelConfig, tenant_id: UUID) -> ModelConfig:
    if model.tenant_id != tenant_id:
        raise BadRequestError("无权使用该向量化模型")
    if invoke_mode_from_model(model) != INVOKE_MODE_LOCAL and not model.api_key_encrypted:
        raise BadRequestError(f"向量化模型「{model.name}」未配置 API Key")
    # 与内置分支一致返回副本：解析结果若就是会话里的 ORM 行，下游任何字段赋值
    # 都会在 flush 时落库（例如误改 api_key / tenant_id），而解析函数本应只读。
    return copy(model)


def _ensure_usable(model: ModelConfig) -> None:
    """两种会话（sync/async）共用的前置校验，顺序对外可观测（类型 → 停用 → 发布）。"""
    ensure_embedding_model_type(model)
    if is_marked_deleted(model):
        raise BadRequestError("向量化模型不存在")
    if not model.is_active:
        raise BadRequestError("向量化模型已停用")


def _finish_resolve(
    model: ModelConfig,
    tenant_id: UUID,
    cred: ModelTenantCredential | None,
) -> ModelConfig:
    """内置模型校验发布态并合并 BYOK；自定义模型校验归属与 Key。"""
    if model.is_builtin:
        if model.publish_status != ModelPublishStatus.PUBLISHED.value:
            raise BadRequestError("内置向量化模型未发布或已下架")
        return _apply_builtin_credential(model, cred)
    return _ensure_tenant_custom(model, tenant_id)


_DEFAULT_EMBEDDING_MISSING = "未找到默认向量化内置模型，请执行: `milesai seed model-catalog`"


def _default_embedding_stmt():
    """内置默认 embedding 的查询条件（async / sync 两个入口共用，避免条件漂移）。"""
    return select(ModelConfig).where(
        ModelConfig.tenant_id.is_(None),
        ModelConfig.model_code == BUILTIN_EMBEDDING_DEFAULT_CODE,
        ModelConfig.model_type == ModelCapabilityType.EMBEDDING.value,
        ModelConfig.is_active.is_(True),
        not_deleted(ModelConfig),
    )


async def get_default_embedding_model(db: AsyncSession) -> ModelConfig:
    """创建 KB 未指定 embedding 时使用的内置默认模型。"""
    model = (await db.execute(_default_embedding_stmt())).scalar_one_or_none()
    if not model:
        raise BadRequestError(_DEFAULT_EMBEDDING_MISSING)
    return model


def get_default_embedding_model_sync(db: Session) -> ModelConfig:
    """同步版默认 embedding 模型（Worker/脚本）。"""
    model = db.execute(_default_embedding_stmt()).scalar_one_or_none()
    if not model:
        raise BadRequestError(_DEFAULT_EMBEDDING_MISSING)
    return model


async def resolve_embedding_model(
    db: AsyncSession,
    model: ModelConfig,
    tenant_id: UUID,
) -> ModelConfig:
    """入库/检索前解析「有效」ModelConfig（含密钥与租户权限）。"""
    _ensure_usable(model)
    cred = await load_tenant_credential(db, tenant_id, model.id) if model.is_builtin else None
    return _finish_resolve(model, tenant_id, cred)


async def resolve_embedding_model_by_id(db: AsyncSession, model_id: UUID, tenant_id: UUID) -> ModelConfig:
    """按 ID 加载并解析有效 embedding 配置（API 检索/向量化）。"""
    model = (await db.execute(select(ModelConfig).where(ModelConfig.id == model_id, not_deleted(ModelConfig)))).scalar_one_or_none()
    if not model:
        raise BadRequestError("向量化模型不存在")
    return await resolve_embedding_model(db, model, tenant_id)


def resolve_embedding_model_sync(db: Session, model_id: UUID, tenant_id: UUID) -> ModelConfig:
    """按 ID 同步解析 embedding 配置（Celery ingest）。"""
    model = db.execute(select(ModelConfig).where(ModelConfig.id == model_id, not_deleted(ModelConfig))).scalar_one_or_none()
    if not model:
        raise BadRequestError("向量化模型不存在")
    _ensure_usable(model)
    cred = _load_tenant_credential_sync(db, tenant_id, model.id) if model.is_builtin else None
    return _finish_resolve(model, tenant_id, cred)
