"""租户级数据清空（运营停用/删租户时调用）。

注意：此处为物理硬删除，用于租户彻底清库；日常 API 删除走软删除（deleted_at）。

对象存储客户端为同步实现，故删除经 ``asyncio.to_thread`` 离线，避免阻塞事件循环
（见 ``tests/test_no_blocking_calls_in_async.py``）。
"""

import asyncio
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.infra.storage.resolve import resolve_object_storage_async
from miles_core.logging import get_logger
from miles_core.models.a2a.models import A2aPeer, A2aPeerBinding, AgentA2aPeerRef
from miles_core.models.agent import Agent
from miles_core.models.agent.api_key import AgentApiKey
from miles_core.models.agent.chat_call import AgentChatCall
from miles_core.models.agent.chat_session import AgentChatMessage, AgentChatSession
from miles_core.models.agent.schedule import AgentSchedule
from miles_core.models.agent.schedule_run import AgentScheduleRun
from miles_core.models.agent.user_memory import AgentUserMemory
from miles_core.models.audit_log.models import TenantAuditLog
from miles_core.models.compliance.models import (
    ComplianceLibraryBinding,
    InterceptLog,
    LibraryWordBinding,
    SensitiveWordEntry,
    WordLibrary,
)
from miles_core.models.eval import EvalCase, EvalDataset, EvalRun, EvalRunItem
from miles_core.models.flow import Flow
from miles_core.models.hook.models import HookBinding, HookDefinition, HookExecutionLog
from miles_core.models.kb import Document, KbSearchLog, KnowledgeBase
from miles_core.models.marketplace import AppInstall, AppInstallSnapshot, AppRating
from miles_core.models.mcp.models import McpRunnerSession, McpService
from miles_core.models.media import Attachment, MediaAsset
from miles_core.models.meta.tag import EntityTagBinding, TenantTag
from miles_core.models.model import ModelConfig
from miles_core.models.model.generative_job import GenerativeJob
from miles_core.models.model.tenant_credential import ModelTenantCredential
from miles_core.models.model.usage_log import ModelUsageLog
from miles_core.models.platform.role import Role, role_permissions, user_roles
from miles_core.models.platform.user import User
from miles_core.models.prompt.models import PromptTemplate
from miles_core.models.skill.models import SkillPackage
from miles_core.models.storage.tenant_object_storage import TenantObjectStorageConfig
from miles_core.models.task.task_record import CeleryTaskRecord
from miles_core.models.tool.models import Tool, ToolInvocationLog
from miles_portal.deletion.cascade import (
    before_delete_agent,
    before_delete_flow,
    before_delete_kb,
)
from miles_portal.deletion.document import clear_document_derived_data_async
from miles_portal.tenant.skills.storage import remove_tenant_skills

logger = get_logger(__name__)


def _object_refs(*groups: Sequence[tuple[str, str]]) -> set[tuple[str, str]]:
    """从 ``(bucket, key)`` 行里收集待删对象，跳过落盘前占位的 ``pending`` 与空 key。"""
    return {(bucket, key) for group in groups for bucket, key in group if key and key != "pending"}


async def _delete_objects_best_effort(storage: Any, refs: set[tuple[str, str]]) -> None:
    """批量删 OSS 对象；单个失败只记日志，不中断清库。

    对象存储是**旁路**：库里的行才是事实来源。此前任何一个 ``delete_object`` 抛错
    （租户 BYOK 凭证被吊销、bucket 已下线、网络抖动）都会让整个 purge 回滚——
    租户从此**永远删不掉**，每次重试都死在同一批对象上。反过来，漏删的 blob 只是
    不可达的垃圾，可后续按前缀清理。故此处按 best-effort 处理并留下可 grep 的日志。
    """
    for object_bucket, object_key in sorted(refs):
        try:
            await asyncio.to_thread(storage.storage.delete_object, object_key, object_bucket)
        except Exception:
            logger.warning(
                "purge 删除对象失败，可能残留 OSS blob: bucket=%s key=%s",
                object_bucket,
                object_key,
                exc_info=True,
            )


async def purge_tenant_data(db: AsyncSession, tenant_id: UUID) -> None:
    """硬删租户下 KB/文档/OSS、Agent、Flow 及全部带 ``tenant_id`` 的附属表。

    顺序：文档衍生数据 → before_delete_kb → Agent/Flow 级联 → 其余租户表。
    运营 AdminTenantService 停用/删租户前调用；日常 API 用软删除。

    **库内没有外键约束**（见本包 docstring），删 Agent 不会级联带走会话、附件、
    密钥等子表 —— 所有 ``tenant_id`` 表必须在此显式清理。新增租户级模型而漏加时，
    ``tests/miles_portal/deletion/test_tenant_purge_coverage.py`` 会直接失败。
    """
    kb_ids = list((await db.execute(select(KnowledgeBase.id).where(KnowledgeBase.tenant_id == tenant_id))).scalars().all())
    storage = await resolve_object_storage_async(tenant_id, db)
    for kb_id in kb_ids:
        doc_rows = (await db.execute(select(Document.id, Document.object_key, Document.object_bucket).where(Document.kb_id == kb_id))).all()
        for doc_id, object_key, object_bucket in doc_rows:
            await clear_document_derived_data_async(db, doc_id)
            if object_key and object_key != "pending":
                await _delete_objects_best_effort(storage, {(object_bucket, object_key)})
            doc = await db.get(Document, doc_id)
            if doc:
                await db.delete(doc)
        await before_delete_kb(db, kb_id)
        kb = await db.get(KnowledgeBase, kb_id)
        if kb:
            await db.delete(kb)

    agent_ids = list((await db.execute(select(Agent.id).where(Agent.tenant_id == tenant_id))).scalars().all())
    for agent_id in agent_ids:
        await before_delete_agent(db, agent_id)
        agent = await db.get(Agent, agent_id)
        if agent:
            await db.delete(agent)

    flow_ids = list((await db.execute(select(Flow.id).where(Flow.tenant_id == tenant_id))).scalars().all())
    for flow_id in flow_ids:
        await before_delete_flow(db, flow_id)
        flow = await db.get(Flow, flow_id)
        if flow:
            await db.delete(flow)

    # Agent 附属表：before_delete_agent 只按 agent_id 清一份，且把定时任务置为软删；
    # 这里按 tenant_id 硬删，顺带清掉已软删行与「Agent 先被删」留下的孤儿。
    await db.execute(delete(AgentChatMessage).where(AgentChatMessage.tenant_id == tenant_id))
    await db.execute(delete(AgentChatSession).where(AgentChatSession.tenant_id == tenant_id))
    await db.execute(delete(AgentChatCall).where(AgentChatCall.tenant_id == tenant_id))
    await db.execute(delete(AgentScheduleRun).where(AgentScheduleRun.tenant_id == tenant_id))
    await db.execute(delete(AgentSchedule).where(AgentSchedule.tenant_id == tenant_id))
    await db.execute(delete(AgentUserMemory).where(AgentUserMemory.tenant_id == tenant_id))
    await db.execute(delete(AgentApiKey).where(AgentApiKey.tenant_id == tenant_id))
    # A2A 引用/宿主绑定**没有 tenant_id 列**（见 deletion/cascade.py 说明），删 Peer 前必须
    # 按 peer_id 显式清：别的租户的 Agent 可能引用了本租户的 Peer，留下悬空行后其对话
    # 编排仍会按 enabled 取到已不存在的 Peer。
    tenant_peer_ids = select(A2aPeer.id).where(A2aPeer.tenant_id == tenant_id)
    await db.execute(delete(AgentA2aPeerRef).where(AgentA2aPeerRef.peer_id.in_(tenant_peer_ids)))
    await db.execute(delete(A2aPeerBinding).where(A2aPeerBinding.peer_id.in_(tenant_peer_ids)))
    await db.execute(delete(A2aPeer).where(A2aPeer.tenant_id == tenant_id))

    # sys_categories 为全平台全局字典，删除租户时不删分类行
    await db.execute(delete(TenantAuditLog).where(TenantAuditLog.tenant_id == tenant_id))
    await db.execute(delete(AppInstallSnapshot).where(AppInstallSnapshot.tenant_id == tenant_id))
    await db.execute(delete(AppRating).where(AppRating.tenant_id == tenant_id))
    await db.execute(delete(AppInstall).where(AppInstall.tenant_id == tenant_id))
    await db.execute(delete(HookExecutionLog).where(HookExecutionLog.tenant_id == tenant_id))
    await db.execute(delete(HookBinding).where(HookBinding.tenant_id == tenant_id))
    await db.execute(delete(HookDefinition).where(HookDefinition.tenant_id == tenant_id))
    await db.execute(delete(PromptTemplate).where(PromptTemplate.tenant_id == tenant_id))
    await db.execute(delete(SkillPackage).where(SkillPackage.tenant_id == tenant_id))
    await asyncio.to_thread(remove_tenant_skills, tenant_id)
    await db.execute(delete(ComplianceLibraryBinding).where(ComplianceLibraryBinding.tenant_id == tenant_id))
    await db.execute(delete(LibraryWordBinding).where(LibraryWordBinding.library_id.in_(select(WordLibrary.id).where(WordLibrary.tenant_id == tenant_id))))
    await db.execute(delete(SensitiveWordEntry).where(SensitiveWordEntry.tenant_id == tenant_id))
    await db.execute(delete(WordLibrary).where(WordLibrary.tenant_id == tenant_id))
    await db.execute(delete(InterceptLog).where(InterceptLog.tenant_id == tenant_id))
    await db.execute(delete(ToolInvocationLog).where(ToolInvocationLog.tenant_id == tenant_id))
    await db.execute(delete(Tool).where(Tool.tenant_id == tenant_id))
    await db.execute(delete(McpRunnerSession).where(McpRunnerSession.tenant_id == tenant_id))
    await db.execute(delete(McpService).where(McpService.tenant_id == tenant_id))
    await db.execute(delete(CeleryTaskRecord).where(CeleryTaskRecord.tenant_id == tenant_id))
    await db.execute(delete(ModelConfig).where(ModelConfig.tenant_id == tenant_id))

    # 评测：items → runs → cases → datasets（子表先删）
    await db.execute(delete(EvalRunItem).where(EvalRunItem.tenant_id == tenant_id))
    await db.execute(delete(EvalRun).where(EvalRun.tenant_id == tenant_id))
    await db.execute(delete(EvalCase).where(EvalCase.tenant_id == tenant_id))
    await db.execute(delete(EvalDataset).where(EvalDataset.tenant_id == tenant_id))

    # 模型用量 / 租户模型密钥 / 生成任务 / 检索日志 / 租户对象存储凭证
    await db.execute(delete(ModelUsageLog).where(ModelUsageLog.tenant_id == tenant_id))
    await db.execute(delete(ModelTenantCredential).where(ModelTenantCredential.tenant_id == tenant_id))
    await db.execute(delete(GenerativeJob).where(GenerativeJob.tenant_id == tenant_id))
    await db.execute(delete(KbSearchLog).where(KbSearchLog.tenant_id == tenant_id))
    await db.execute(delete(TenantObjectStorageConfig).where(TenantObjectStorageConfig.tenant_id == tenant_id))

    # 租户标签：绑定先于标签定义
    await db.execute(delete(EntityTagBinding).where(EntityTagBinding.tenant_id == tenant_id))
    await db.execute(delete(TenantTag).where(TenantTag.tenant_id == tenant_id))

    # 附件与媒体资产：先删对象存储 blob，再删目录行与附件行
    attachment_rows = (await db.execute(select(Attachment.object_bucket, Attachment.object_key).where(Attachment.tenant_id == tenant_id))).all()
    cover_ids = list(
        (
            await db.execute(
                select(MediaAsset.cover_attachment_id).where(
                    MediaAsset.tenant_id == tenant_id,
                    MediaAsset.cover_attachment_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    # 封面附件同样必须限定本租户：``cover_attachment_id`` 只是逻辑引用，若历史数据里
    # 指向了别的租户（或已被转手的附件），无过滤会把别人的 blob 一起删掉。
    cover_rows = (
        (
            await db.execute(
                select(Attachment.object_bucket, Attachment.object_key).where(
                    Attachment.id.in_(cover_ids),
                    Attachment.tenant_id == tenant_id,
                )
            )
        ).all()
        if cover_ids
        else []
    )
    await _delete_objects_best_effort(storage, _object_refs(attachment_rows, cover_rows))
    await db.execute(delete(MediaAsset).where(MediaAsset.tenant_id == tenant_id))
    await db.execute(delete(Attachment).where(Attachment.tenant_id == tenant_id))

    user_ids = list((await db.execute(select(User.id).where(User.tenant_id == tenant_id))).scalars().all())
    if user_ids:
        await db.execute(delete(user_roles).where(user_roles.c.user_id.in_(user_ids)))
        for uid in user_ids:
            user = await db.get(User, uid)
            if user:
                await db.delete(user)

    role_ids = list((await db.execute(select(Role.id).where(Role.tenant_id == tenant_id))).scalars().all())
    if role_ids:
        await db.execute(delete(role_permissions).where(role_permissions.c.role_id.in_(role_ids)))
        await db.execute(delete(Role).where(Role.id.in_(role_ids)))
