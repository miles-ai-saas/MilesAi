"""生成类模型（image_gen / video_gen / tts）解析入口（L1）。

对话/工具/画布链路解析可用生成模型的唯一 L1 归口：显式 ``model_config_id``
（未指定时回落 ``agent_config`` 中 ``generative_*_model_id``，二者同分支）
> agent 绑定模型（若类型匹配）> 租户/平台默认
（``pick_default_generative_model``，vendor 优先），最后经
``resolve_model_for_invoke`` 合并 BYOK 凭证。

调用方：
- ``tenant.tools.handlers.generative``（工具 handler）
- ``tenant.generative.services.job_execution``（worker 编排，image/video）
- 画布生图/生视频节点：经 ``RunContext.resolve_generative_image/video`` 注入本模块函数引用
（见 ``flow_runtime/nodes/image_generate.py`` / ``video_generate.py``）。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError
from miles_common.values import as_config
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelPublishStatus, ModelVendor
from miles_core.soft_delete import not_deleted
from miles_core.tenant import TenantContext
from miles_portal.tenant.models.services.model_resolve import resolve_model_for_invoke

# 未显式指定 model_config_id 时的厂商优先顺序：万相(qwen) → 豆包 → 其它
_VENDOR_PRIORITY = case(
    (ModelConfig.vendor == ModelVendor.QWEN.value, 0),
    (ModelConfig.vendor == ModelVendor.DOUBAO.value, 1),
    else_=2,
)


def _config_model_id(cfg: dict, key: str) -> UUID | None:
    """读 ``agent_config[key]`` 并解析为 UUID；写坏时给可读 400。

    ``agent.config`` 是用户/模型写进 JSONB 的自由结构，``generative_image_model_id``
    可能是 ``"qwen-image"``、数组或对象。此前直接 ``UUID(str(...))``：前者
    ``ValueError``、后者 ``AttributeError``，一路冒成 HTTP 500。
    """
    raw = cfg.get(key)
    if not raw:
        return None
    try:
        return UUID(str(raw))
    except (ValueError, TypeError, AttributeError) as exc:
        raise BadRequestError(f"智能体配置 {key} 格式无效，请在模型设置中重新选择模型") from exc


async def pick_default_generative_model(
    db: AsyncSession,
    *,
    model_type: str,
    tenant_id: UUID,
) -> ModelConfig | None:
    """
    在租户级、平台级各取一条启用的生成模型，按 vendor 优先级返回首个命中。

    ``image_gen`` / ``video_gen`` 均优先 ``vendor=qwen``（通义万相）。
    """
    for tid in (tenant_id, None):
        stmt = (
            select(ModelConfig)
            .where(
                ModelConfig.is_active.is_(True),
                ModelConfig.model_type == model_type,
                not_deleted(ModelConfig),
            )
            .order_by(_VENDOR_PRIORITY, ModelConfig.created_at.desc())
            .limit(1)
        )
        if tid is not None:
            stmt = stmt.where(ModelConfig.tenant_id == tid)
        else:
            # 平台默认必须已发布：下架的模型不能再被自动选中（否则整条链路报
            # 「内置模型未发布」，而本可回落到下一家厂商）。
            stmt = stmt.where(
                ModelConfig.tenant_id.is_(None),
                ModelConfig.publish_status == ModelPublishStatus.PUBLISHED.value,
            )
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row:
            return row
    return None


async def _resolve_generative_model(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    model_config_id: UUID | None,
    agent_model: ModelConfig | None,
    agent_config: dict | None,
    model_type: str,
    config_key: str,
    label: str,
    missing_message: str,
) -> ModelConfig:
    """显式 id（含 agent 配置回落）> agent 绑定模型 > 租户/平台默认。

    image_gen / video_gen / tts 三条链路除``model_type``与文案外完全一致；
    三份复制粘贴曾各自演化（软删过滤只在其中一处出现），故收敛到本函数。
    """
    cfg = as_config(agent_config)
    raw_id = model_config_id or _config_model_id(cfg, config_key)

    if raw_id:
        row = (
            await db.execute(
                select(ModelConfig).where(
                    ModelConfig.id == raw_id,
                    ModelConfig.is_active.is_(True),
                    not_deleted(ModelConfig),
                )
            )
        ).scalar_one_or_none()
        if not row:
            raise BadRequestError(f"{label}模型配置不存在或已禁用")
        if row.model_type != model_type:
            raise BadRequestError(f"模型「{row.name}」不是 {model_type} 类型")
        return await resolve_model_for_invoke(db, row, ctx.tenant_id)

    if agent_model and agent_model.model_type == model_type:
        return await resolve_model_for_invoke(db, agent_model, ctx.tenant_id)

    row = await pick_default_generative_model(db=db, model_type=model_type, tenant_id=ctx.tenant_id)
    if not row:
        raise BadRequestError(missing_message)
    return await resolve_model_for_invoke(db, row, ctx.tenant_id)


async def resolve_image_gen_model(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    model_config_id: UUID | None,
    agent_model: ModelConfig | None = None,
    agent_config: dict | None = None,
) -> ModelConfig:
    """解析生图用 ModelConfig（显式 id > agent 配置 > 智能体绑定模型若为 image_gen）。"""
    return await _resolve_generative_model(
        db,
        ctx,
        model_config_id=model_config_id,
        agent_model=agent_model,
        agent_config=agent_config,
        model_type=ModelCapabilityType.IMAGE_GEN.value,
        config_key="generative_image_model_id",
        label="生图",
        missing_message="未找到可用的 image_gen 模型，请配置通义万相或其它 image_gen 模型",
    )


async def resolve_video_gen_model(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    model_config_id: UUID | None,
    agent_model: ModelConfig | None = None,
    agent_config: dict | None = None,
) -> ModelConfig:
    """解析生视频模型：显式 id > ``generative_video_model_id`` > 租户/平台默认 video_gen。"""
    return await _resolve_generative_model(
        db,
        ctx,
        model_config_id=model_config_id,
        agent_model=agent_model,
        agent_config=agent_config,
        model_type=ModelCapabilityType.VIDEO_GEN.value,
        config_key="generative_video_model_id",
        label="生视频",
        missing_message="未找到可用的 video_gen 模型，请配置通义万相生视频模型",
    )


async def resolve_tts_model(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    model_config_id: UUID | None,
    agent_model: ModelConfig | None = None,
    agent_config: dict | None = None,
) -> ModelConfig:
    """解析 TTS 模型：显式 id > agent_model > 租户/平台默认 tts。"""
    return await _resolve_generative_model(
        db,
        ctx,
        model_config_id=model_config_id,
        agent_model=agent_model,
        agent_config=agent_config,
        model_type=ModelCapabilityType.TTS.value,
        config_key="generative_tts_model_id",
        label="TTS ",
        missing_message="未找到可用的 tts 模型，请配置语音合成模型（如 DashScope CosyVoice）",
    )
