"""租户操作审计 ORM（append-only 操作流水，表 ``aud_logs``）。

与运营面 ``adm_audit_logs``（``miles_admin.models.audit``）分离：两者的保留期、
访问面与可见范围都不同。
"""

import uuid

from sqlalchemy import Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from miles_core.infra.db import Base
from miles_core.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class TenantAuditLog(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """租户内操作审计（与运营 adm_audit_logs 分离）。"""

    __tablename__ = "aud_logs"
    __table_args__ = (
        Index("idx_aud_logs_tenant_id", "tenant_id"),
        Index("idx_aud_logs_user_id", "user_id"),
        Index("idx_aud_logs_created_at", "created_at"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    detail: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
