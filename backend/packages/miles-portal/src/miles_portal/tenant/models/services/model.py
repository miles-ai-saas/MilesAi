"""租户模型配置：选用平台内置模型、自定义模型与 BYOK 凭证绑定。"""

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.api_key import normalize_api_key, validate_api_key
from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import (
    CATALOG_MODEL_TYPES,
    MODEL_TYPE_LABELS,
    VENDOR_LABELS,
    ModelCapabilityType,
    ModelPublishStatus,
    ModelVendor,
)
from miles_core.models.model.tenant_credential import ModelTenantCredential
from miles_core.service import BaseService
from miles_core.soft_delete import is_marked_deleted, mark_deleted, not_deleted
from miles_core.tenant import TenantContext, assert_tenant_access
from miles_portal.tenant.models.repositories.model import ModelConfigRepository
from miles_portal.tenant.models.schemas.model import (
    ModelBuiltinCredentialsIn,
    ModelCatalogMetaOut,
    ModelConfigCreate,
    ModelConfigOut,
    ModelConfigUpdate,
    ModelTypeOption,
    ModelVendorOption,
)
from miles_portal.tenant.models.services.model_resolve import (
    credential_status,
    load_tenant_credential,
)

SUPPORTED_VENDORS = (
    ModelVendor.DEEPSEEK,
    ModelVendor.DOUBAO,
    ModelVendor.QWEN,
)


def _validate_embedding_extra(extra: dict) -> None:
    """校验 embedding 的 ``embedding_dimension`` 与 ``invoke_mode``。

    维度必须与消费方 ``embedding_dimension_from_model`` 同口径（``int`` 且 ``> 0``）：
    调用方要求 ``int``，仅判真值会把 ``"1024"``（前端输入框直传）、``1024.0``、
    ``-1`` 一并通过，建 KB 时才报「未配置 extra.embedding_dimension」，把配置期
    的可读报错推迟成了运行期。
    """
    from miles_common.constants.model_extra import EXTRA_INVOKE_MODE
    from miles_integrations.embeddings import known_invoke_modes
    from miles_integrations.embeddings.constants import EXTRA_EMBEDDING_DIMENSION

    dim = extra.get(EXTRA_EMBEDDING_DIMENSION)
    if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
        raise BadRequestError("向量化模型须在 extra 中配置 embedding_dimension（正整数）")
    mode = extra.get(EXTRA_INVOKE_MODE)
    if isinstance(mode, str) and mode.strip():
        if mode.strip().lower() not in known_invoke_modes():
            raise BadRequestError(f"不支持的 invoke_mode: {mode}，可选: {', '.join(sorted(known_invoke_modes()))}")


def _validate_rerank_extra(extra: dict) -> None:
    """校验 rerank 模型的 ``invoke_mode``。"""
    from miles_common.constants.model_extra import EXTRA_INVOKE_MODE
    from miles_integrations.rerank import known_invoke_modes as rerank_invoke_modes

    mode = extra.get(EXTRA_INVOKE_MODE)
    if isinstance(mode, str) and mode.strip():
        if mode.strip().lower() not in rerank_invoke_modes():
            raise BadRequestError(f"不支持的 rerank invoke_mode: {mode}，可选: {', '.join(sorted(rerank_invoke_modes()))}")


def _validate_type_extra(model_type: str, extra: dict) -> None:
    """按能力类型校验 ``extra``；非 embedding/rerank 直接放行。"""
    if model_type == ModelCapabilityType.EMBEDDING.value:
        _validate_embedding_extra(extra)
    elif model_type == ModelCapabilityType.RERANK.value:
        _validate_rerank_extra(extra)


def _to_out(model: ModelConfig, cred: ModelTenantCredential | None) -> ModelConfigOut:
    cs = credential_status(model, cred)
    return ModelConfigOut(
        id=model.id,
        source=model.source,
        name=model.name,
        vendor=model.vendor,
        provider=model.provider,
        model_name=model.model_name,
        model_code=model.model_code,
        model_type=model.model_type,
        description=model.description,
        context_window=model.context_window,
        badge=model.badge,
        api_base=model.api_base,
        is_active=model.is_active,
        publish_status=model.publish_status if model.is_builtin else None,
        credential_status=cs,
        has_api_key=cs in ("platform", "tenant"),
        extra=model.extra or {},
        created_at=model.created_at,
    )


class ModelService(BaseService):
    """租户模型配置：选用内置模型、自定义模型 CRUD 与 BYOK 凭证绑定。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        super().__init__(db, ctx)
        self.repo = ModelConfigRepository(db)

    async def catalog_meta(self) -> ModelCatalogMetaOut:
        """返回支持的厂商与能力类型选项（无 DB 查询）。"""
        return ModelCatalogMetaOut(
            vendors=[ModelVendorOption(value=v.value, label=VENDOR_LABELS[v.value]) for v in SUPPORTED_VENDORS],
            model_types=[ModelTypeOption(value=t.value, label=MODEL_TYPE_LABELS[t.value]) for t in CATALOG_MODEL_TYPES],
        )

    async def _get_or_raise(self, config_id: UUID) -> ModelConfig:
        model = await self.repo.get_by_id(config_id)
        if not model or is_marked_deleted(model):
            raise NotFoundError("模型配置不存在")
        if model.tenant_id is not None:
            assert_tenant_access(self.ctx, model.tenant_id)
        return model

    def _tenant_visible_stmt(self):
        return select(ModelConfig).where(
            or_(
                ModelConfig.tenant_id == self.ctx.tenant_id,
                (ModelConfig.tenant_id.is_(None) & (ModelConfig.publish_status == ModelPublishStatus.PUBLISHED.value)),
            ),
            not_deleted(ModelConfig),
        )

    async def list_configs(
        self,
        *,
        vendor: str | None = None,
        model_type: str | None = None,
        source: str | None = None,
        q: str | None = None,
    ) -> list[ModelConfigOut]:
        """列出对租户可见的内置（已发布）与自定义模型；``q`` 为内存模糊匹配。"""
        stmt = self._tenant_visible_stmt().order_by(
            ModelConfig.sort_order.asc(),
            ModelConfig.created_at.desc(),
        )
        if vendor:
            stmt = stmt.where(ModelConfig.vendor == vendor)
        if model_type:
            stmt = stmt.where(ModelConfig.model_type == model_type)
        if source == "builtin":
            stmt = stmt.where(ModelConfig.tenant_id.is_(None))
        elif source == "custom":
            stmt = stmt.where(ModelConfig.tenant_id == self.ctx.tenant_id)
        rows = (await self.db.execute(stmt)).scalars().all()
        if q:
            q_lower = q.lower()
            rows = [m for m in rows if q_lower in (m.name or "").lower() or q_lower in (m.model_code or "").lower() or q_lower in (m.model_name or "").lower()]
        out: list[ModelConfigOut] = []
        for m in rows:
            cred = None
            if m.is_builtin:
                cred = await load_tenant_credential(self.db, self.ctx.tenant_id, m.id)
            out.append(_to_out(m, cred))
        return out

    async def get_config(self, config_id: UUID) -> ModelConfigOut:
        """返回单个模型配置详情；内置模型未发布视为不存在。"""
        model = await self._get_or_raise(config_id)
        if model.tenant_id is None and model.publish_status != ModelPublishStatus.PUBLISHED.value:
            raise NotFoundError("模型配置不存在")
        cred = None
        if model.is_builtin:
            cred = await load_tenant_credential(self.db, self.ctx.tenant_id, model.id)
        return _to_out(model, cred)

    async def create_config(self, body: ModelConfigCreate) -> ModelConfigOut:
        """创建自定义模型配置；embedding/rerank 类型额外校验维度与 invoke_mode。"""
        vendor = body.vendor or ModelVendor.OTHER.value
        provider = body.provider or vendor
        _validate_type_extra(body.model_type, body.extra or {})
        # 与 update_config 同口径：先归一化，纯空白视为未填写而非非法密钥。
        api_key = normalize_api_key(body.api_key)
        model = await self.repo.create(
            tenant_id=self.ctx.tenant_id,
            name=body.name,
            provider=provider,
            model_name=body.model_name,
            model_code=body.model_code,
            vendor=vendor,
            model_type=body.model_type,
            description=body.description,
            api_base=body.api_base,
            api_key_encrypted=validate_api_key(api_key, vendor=vendor) if api_key else None,
            publish_status=ModelPublishStatus.PUBLISHED.value,
            extra=body.extra,
        )
        await self.db.refresh(model)
        return _to_out(model, None)

    async def update_config(self, config_id: UUID, body: ModelConfigUpdate) -> ModelConfigOut:
        """更新自定义模型配置；API Key 经校验后加密落库。"""
        model = await self._get_or_raise(config_id)
        if model.tenant_id is None:
            raise BadRequestError("系统内置模型不可修改")
        data = body.model_dump(exclude_unset=True)
        api_key = data.pop("api_key", None)
        if api_key is not None:
            normalized = normalize_api_key(api_key)
            model.api_key_encrypted = validate_api_key(normalized, vendor=model.vendor) if normalized else None
        if "vendor" in data and data.get("provider") is None:
            data["provider"] = data["vendor"]
        # 只在类型/extra 真的被改时校验：否则历史里维度存成字符串的行会因改名被拦，
        # 而它们本来就跑不起来，应留给运维按需修（与 create 同口径）。
        if "model_type" in data or "extra" in data:
            effective_type = data.get("model_type") or model.model_type
            effective_extra = data["extra"] if data.get("extra") is not None else (model.extra or {})
            _validate_type_extra(effective_type, effective_extra)
        await self.repo.update_fields(model, data)
        await self.db.refresh(model)
        return _to_out(model, None)

    async def delete_config(self, config_id: UUID) -> None:
        """软删除自定义模型配置；内置模型不可删除。"""
        model = await self._get_or_raise(config_id)
        if model.tenant_id is None:
            raise BadRequestError("系统内置模型不可删除")
        await mark_deleted(self.db, model)

    async def upsert_builtin_credentials(self, config_id: UUID, body: ModelBuiltinCredentialsIn) -> ModelConfigOut:
        """写入/更新内置模型的租户 BYOK 凭证并启用。"""
        model = await self._get_or_raise(config_id)
        if not model.is_builtin:
            raise BadRequestError("仅内置模型可配置租户密钥")
        cred = await load_tenant_credential(self.db, self.ctx.tenant_id, model.id)
        validated_key = validate_api_key(body.api_key, vendor=model.vendor)
        if cred:
            cred.api_key_encrypted = validated_key
            if body.api_base is not None:
                cred.api_base = body.api_base
            cred.is_active = True
        else:
            self.db.add(
                ModelTenantCredential(
                    tenant_id=self.ctx.tenant_id,
                    model_config_id=model.id,
                    api_key_encrypted=validated_key,
                    api_base=body.api_base,
                    is_active=True,
                )
            )
        await self.db.flush()
        cred = await load_tenant_credential(self.db, self.ctx.tenant_id, model.id)
        return _to_out(model, cred)

    async def delete_builtin_credentials(self, config_id: UUID) -> ModelConfigOut:
        """删除内置模型的租户 BYOK 凭证。"""
        model = await self._get_or_raise(config_id)
        if not model.is_builtin:
            raise BadRequestError("仅内置模型可删除租户密钥")
        cred = await load_tenant_credential(self.db, self.ctx.tenant_id, model.id)
        if cred:
            await self.db.delete(cred)
            await self.db.flush()
        return _to_out(model, None)
