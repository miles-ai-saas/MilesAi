"""媒体附件读取器（实现中性 ``MediaReader`` 契约）。

为什么在 ``miles_core``：它只做两件事 —— 必要时开一个短会话、调用字节读取原语。
契约 ``AttachmentBytes`` 本就在 ``miles_core.models.media.reader``，实现也跟着放同层，
``agents``（RAG / 直连对话）与 ``flows``（调试运行）装配时就不再需要指向附件域。

两种实现互补：

- ``FlowMediaReader``：持有 tenant_id/user_id，每次读取开短会话并构造带
  ``attachment:read`` 权限的 ``TenantContext``；装配点为 chat_rag.flow_run_context
  与 flows flow debug-run。
- ``SessionMediaReader``：复用调用方 ``db``/``ctx``，适用于已持有租户会话的
  请求/图节点场景（RAG、图节点等）；tool_agent 循环改用 ``FlowMediaReader``。

两者均委托 ``miles_core.attachments`` 完成租户鉴权 + 对象存储读取。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.attachments import read_attachment_bytes as _read_attachment_bytes
from miles_core.attachments import read_image_bytes as _read_image_bytes
from miles_core.infra.db import AsyncSessionLocal
from miles_core.models.media.reader import AttachmentBytes
from miles_core.tenant import TenantContext


class FlowMediaReader:
    """短会话媒体读取器（每调用新开会话，与调用方事务无关）。"""

    def __init__(self, *, tenant_id: UUID, user_id: UUID | None) -> None:
        self._tenant_id = tenant_id
        self._user_id = user_id

    def _ctx(self) -> TenantContext:
        return TenantContext(
            user_id=self._user_id,
            tenant_id=self._tenant_id,
            username="flow_media",
            is_superuser=False,
            permissions=frozenset(["attachment:read"]),
        )

    async def read_image_bytes(self, attachment_id: UUID) -> AttachmentBytes:
        """自开短会话读取图片字节；脏数据由读取原语兜底占位图。"""
        async with AsyncSessionLocal() as db:
            data, mime = await _read_image_bytes(db, self._ctx(), attachment_id)
        return AttachmentBytes(data=data, mime=mime)

    async def read_attachment_bytes(self, attachment_id: UUID) -> AttachmentBytes:
        """自开短会话读取任意附件字节（不做图片类型校验）。"""
        async with AsyncSessionLocal() as db:
            data, mime, filename = await _read_attachment_bytes(db, self._ctx(), attachment_id)
        return AttachmentBytes(data=data, mime=mime, filename=filename)


def build_flow_media_reader(
    *,
    tenant_id: str | UUID,
    user_id: str | UUID | None = None,
) -> FlowMediaReader:
    """构造 RunContext.media_reader（str/UUID 均可；None user_id 表示匿名运行）。"""
    return FlowMediaReader(
        tenant_id=UUID(str(tenant_id)),
        user_id=UUID(str(user_id)) if user_id else None,
    )


class SessionMediaReader:
    """会话绑定的媒体读取器（复用调用方 ``db``/``ctx``，不再开短会话）。

    适用于请求/图节点已持有租户会话的场景（RAG、图节点等）；
    tool_agent 循环装配 ``FlowMediaReader``（每调用新开会话）。
    """

    def __init__(self, *, db: AsyncSession, ctx: TenantContext) -> None:
        self._db = db
        self._ctx = ctx

    async def read_image_bytes(self, attachment_id: UUID) -> AttachmentBytes:
        """复用调用方会话读取图片字节。"""
        data, mime = await _read_image_bytes(self._db, self._ctx, attachment_id)
        return AttachmentBytes(data=data, mime=mime)

    async def read_attachment_bytes(self, attachment_id: UUID) -> AttachmentBytes:
        """复用调用方会话读取任意附件字节（不做图片类型校验）。"""
        data, mime, filename = await _read_attachment_bytes(self._db, self._ctx, attachment_id)
        return AttachmentBytes(data=data, mime=mime, filename=filename)


def build_session_media_reader(db: AsyncSession, ctx: TenantContext) -> SessionMediaReader:
    """构造复用既有会话的 ``MediaReader``（装配点：仍持请求会话的 RAG/图节点）。"""
    return SessionMediaReader(db=db, ctx=ctx)
