"""执行流程钩子 ORM：切面扩展点，与内容合规（敏感词）分离。

表：``hook_definitions`` / ``hook_bindings`` / ``hook_execution_logs``。
"""

import enum
import uuid

from sqlalchemy import Boolean, Index, Integer, String
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from miles_core.infra.db import Base
from miles_core.models.base import AuditTimestampMixin, TimestampMixin, UUIDPrimaryKeyMixin


# 钩子实现类型：HTTP 回调或内置 Python 函数。
class HookType(enum.StrEnum):
    HTTP = "http"
    PYTHON = "python"


class HookTrigger(enum.StrEnum):
    """挂载时机：调用、推理、工具、错误等关键节点。"""

    BEFORE_CALL = "before_call"
    AFTER_CALL = "after_call"
    BEFORE_REASONING = "before_reasoning"
    AFTER_REASONING = "after_reasoning"
    BEFORE_TOOL = "before_tool"
    AFTER_TOOL = "after_tool"
    ON_ERROR = "on_error"


# 钩子作用域：全局、智能体、流程、工具、应用。
class HookScope(enum.StrEnum):
    GLOBAL = "global"
    AGENT = "agent"
    FLOW = "flow"
    TOOL = "tool"
    APP = "app"


class HookDefinition(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """钩子定义：承载类型与配置 JSON，通过绑定挂到具体作用域。"""

    __tablename__ = "hook_definitions"
    __table_args__ = (Index("idx_hook_definitions_tenant_id", "tenant_id"),)

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    hook_type: Mapped[HookType] = mapped_column(
        SAEnum(HookType, name="hook_type", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    config: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    bindings: Mapped[list["HookBinding"]] = relationship(
        "HookBinding",
        back_populates="hook",
        foreign_keys="HookBinding.hook_id",
        primaryjoin="HookDefinition.id == HookBinding.hook_id",
    )


class HookBinding(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """定义与作用域/触发时机的绑定；``priority`` 越小越先执行。"""

    __tablename__ = "hook_bindings"
    __table_args__ = (
        Index("idx_hook_bindings_tenant_id", "tenant_id"),
        Index("idx_hook_bindings_hook_id", "hook_id"),
        Index(
            "un_hook_bindings_hook_scope_target_trigger",
            "hook_id",
            "scope",
            "target_id",
            "trigger",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    hook_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    scope: Mapped[HookScope] = mapped_column(
        SAEnum(HookScope, name="hook_scope", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    target_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    trigger: Mapped[HookTrigger] = mapped_column(
        SAEnum(HookTrigger, name="hook_trigger", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    hook: Mapped["HookDefinition"] = relationship(
        "HookDefinition",
        back_populates="bindings",
        foreign_keys=[hook_id],
        primaryjoin="HookBinding.hook_id == HookDefinition.id",
    )


class HookExecutionLog(UUIDPrimaryKeyMixin, AuditTimestampMixin, Base):
    """钩子单次执行审计（HTTP 调用结果与响应 action）。"""

    __tablename__ = "hook_execution_logs"
    __table_args__ = (
        Index("idx_hook_execution_logs_tenant_id", "tenant_id"),
        Index("idx_hook_execution_logs_hook_id", "hook_id"),
        Index("idx_hook_execution_logs_created_at", "created_at"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    hook_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    binding_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
