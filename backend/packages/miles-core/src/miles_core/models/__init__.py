"""核心 ORM 聚合导出（Alembic / FastAPI 启动时加载）。

ORM 定义统一落在本包 ``miles_core.models.<域>``；租户域 ``miles_portal.tenant.*.models``
只保留 re-export shim，不再持有表定义（由 ``tests/test_orm_placement.py`` 守住）。

本 ``__init__`` 不是完整清单：``a2a`` / ``audit_log`` / ``compliance`` / ``hook`` / ``mcp``
/ ``prompt`` / ``skill`` / ``tool`` 等域未在此聚合导出，统一由
``miles_server.registry.load_all_models`` 导入（顺序无关，避免循环引用）。

域目录：platform / kb / flow / model / media / meta / task / storage / agent / marketplace
/ risk / a2a / audit_log / compliance / hook / mcp / prompt / skill / tool。
"""

from miles_core.models.agent import (
    Agent,
    AgentChatCall,
    AgentChatMessage,
    AgentChatSession,
    AgentSchedule,
    AgentScheduleRun,
    AgentStatus,
    AgentSubAgentBinding,
    agent_kb_bindings,
)
from miles_core.models.flow import Flow, FlowStatus, FlowVersion
from miles_core.models.kb import Document, DocumentChunk, DocumentStatus, KbSearchLog, KnowledgeBase, VectorRef
from miles_core.models.marketplace import (
    AppCategory,
    AppInstall,
    AppInstallSnapshot,
    AppRating,
    MarketplaceApp,
    MarketplaceAppStatus,
    MarketplaceAppVisibility,
)
from miles_core.models.media import Attachment, MediaAsset
from miles_core.models.meta import CategoryDomain, SysCategory
from miles_core.models.model import (
    GenerativeJob,
    GenerativeJobStatus,
    ModelConfig,
    ModelTenantCredential,
    ModelUsageLog,
)
from miles_core.models.platform import Permission, Role, SystemConfig, Tenant, User, role_permissions, user_roles
from miles_core.models.task import CeleryTaskRecord, TaskStatus

__all__ = [
    "Agent",
    "AgentChatCall",
    "AgentChatMessage",
    "AgentChatSession",
    "AgentSchedule",
    "AgentScheduleRun",
    "AgentStatus",
    "AgentSubAgentBinding",
    "AppCategory",
    "AppInstall",
    "AppInstallSnapshot",
    "AppRating",
    "Attachment",
    "CategoryDomain",
    "CeleryTaskRecord",
    "Document",
    "DocumentChunk",
    "DocumentStatus",
    "Flow",
    "FlowStatus",
    "FlowVersion",
    "GenerativeJob",
    "GenerativeJobStatus",
    "KbSearchLog",
    "KnowledgeBase",
    "MarketplaceApp",
    "MarketplaceAppStatus",
    "MarketplaceAppVisibility",
    "MediaAsset",
    "ModelConfig",
    "ModelTenantCredential",
    "ModelUsageLog",
    "Permission",
    "Role",
    "SysCategory",
    "SystemConfig",
    "TaskStatus",
    "Tenant",
    "User",
    "VectorRef",
    "agent_kb_bindings",
    "role_permissions",
    "user_roles",
]
