"""通用附件：不占知识库文档表，仍计入租户存储配额；key 与 KB 文档路径分离。

对象存储客户端为同步实现，故读写经 ``asyncio.to_thread`` 离线，避免阻塞事件循环
（见 ``tests/test_no_blocking_calls_in_async.py``）。
"""

import asyncio
from uuid import UUID

from fastapi import UploadFile
from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from miles_ai.rag.parse.upload_policy import is_kb_upload_allowed, kb_upload_allowed_hint
from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams, PageResult
from miles_common.schemas.attachment import AttachmentOut, AttachmentUploadMeta
from miles_core.attachments import read_attachment_bytes as core_read_attachment_bytes
from miles_core.attachments import read_image_bytes as core_read_image_bytes
from miles_core.config import get_settings
from miles_core.infra.storage import build_attachment_object_key
from miles_core.infra.storage.resolve import resolve_object_storage_async
from miles_core.logging import get_logger
from miles_core.models.media.attachment import Attachment
from miles_core.service import BaseService
from miles_core.soft_delete import is_marked_deleted, mark_deleted, not_deleted
from miles_core.storage_quota import apply_storage_delta, assert_can_upload_bytes, get_max_upload_bytes
from miles_core.tenant import TenantContext, assert_tenant_access
from miles_portal.tenant.attachments.meta import attachments_meta_dict
from miles_portal.tenant.attachments.repositories.attachment import AttachmentRepository
from miles_portal.tenant.attachments.schemas.meta import AttachmentMetaOut

logger = get_logger(__name__)
settings = get_settings()

#: ``sys_attachments.filename`` 是 ``String(512)``；对象 key 拼接后再受 ``String(1024)``
#: 约束（``{tenant}/{attachments}/{id}/{filename}``）。文件名是**客户端可控**的
#: multipart 头部字段，不截断就会在 flush 时以 DataError 变成 500。
_MAX_FILENAME = 200
_MAX_MIME = 128
_FALLBACK_MIME = "application/octet-stream"


def sanitize_filename(raw: str | None) -> str | None:
    """文件名归一：去目录部分与控制字符、限长；空白/无有效字符返回 ``None``。

    客户端可能传 ``../../etc/passwd`` 或含 ``\\`` / 换行 / 超长串。对象存储里
    ``..`` 只是字面量，但 ``/`` 会切出伪目录层级，且超长会撞列宽 —— 这里一并收口。
    """
    if not raw:
        return None
    name = raw.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip().strip(".")
    if not name:
        return None
    if len(name) > _MAX_FILENAME:
        stem, dot, suffix = name.rpartition(".")
        if dot and 0 < len(suffix) <= 10:
            keep = max(1, _MAX_FILENAME - len(suffix) - 1)
            name = f"{stem[:keep]}.{suffix}"
        else:
            name = name[:_MAX_FILENAME]
    return name


def sanitize_mime(raw: str | None) -> str:
    """MIME 归一：去空白与参数（``; charset=...``）、限长，空白回退 octet-stream。"""
    value = str(raw or "").split(";")[0].strip().lower()
    value = "".join(ch for ch in value if ch.isprintable())
    if not value or "/" not in value:
        return _FALLBACK_MIME
    return value[:_MAX_MIME]


class AttachmentService(BaseService):
    """通用附件上传/列表/删除；object_key 与 KB 文档路径分离，仍扣 storage 配额。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        super().__init__(db, ctx)
        self.repo = AttachmentRepository(db)

    async def get_meta(self) -> AttachmentMetaOut:
        """返回枚举展示字典（无 DB 查询，文案来自 tenant/*/meta.py）。"""
        return AttachmentMetaOut.model_validate(attachments_meta_dict())

    async def list_attachments(
        self,
        params: PageParams,
        *,
        purpose: str | None = None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
    ) -> PageResult[AttachmentOut]:
        """按用途/关联资源过滤，分页列出当前租户未删附件（时间倒序）。"""
        filters: list[ColumnElement[bool]] = [
            Attachment.tenant_id == self.ctx.tenant_id,
            not_deleted(Attachment),
        ]
        if purpose:
            filters.append(Attachment.purpose == purpose)
        if resource_type:
            filters.append(Attachment.resource_type == resource_type)
        if resource_id:
            filters.append(Attachment.resource_id == resource_id)
        page = await self.repo.list_page(
            page=params.page,
            size=params.size,
            filters=filters,
            order_by=Attachment.created_at.desc(),
        )
        return PageResult(
            items=[AttachmentOut.model_validate(a) for a in page.items],
            total=page.total,
            page=page.page,
            size=page.size,
        )

    async def upload(
        self,
        file: UploadFile,
        meta: AttachmentUploadMeta,
    ) -> AttachmentOut:
        """校验类型与配额 → OSS → apply_storage_delta。"""
        filename = sanitize_filename(file.filename)
        if not filename:
            raise BadRequestError("文件名不能为空")
        if (meta.resource_type is None) != (meta.resource_id is None):
            # 只给一半会让附件挂在「无从反查」的资源上，列表按资源过滤永远查不到。
            raise BadRequestError("resource_type 与 resource_id 须同时提供或同时留空")
        # 多读 1 字节以便超限时由 assert_can_upload_bytes 判 400，避免超大上传整份进内存
        max_bytes = await get_max_upload_bytes(self.db)
        content = await file.read(max_bytes + 1)
        await assert_can_upload_bytes(self.db, self.ctx.tenant_id, len(content))
        mime = sanitize_mime(file.content_type)
        if not is_kb_upload_allowed(filename, mime):
            raise BadRequestError(f"不支持的文件类型: {mime}。{kb_upload_allowed_hint()}")

        storage = await resolve_object_storage_async(self.ctx.tenant_id, self.db)
        att = await self.repo.create(
            tenant_id=self.ctx.tenant_id,
            uploaded_by=self.ctx.user_id,
            filename=filename,
            mime_type=mime,
            file_size=len(content),
            object_bucket=storage.default_bucket,
            object_key="pending",
            purpose=meta.purpose or "general",
            resource_type=meta.resource_type,
            resource_id=meta.resource_id,
        )
        object_key = build_attachment_object_key(str(self.ctx.tenant_id), str(att.id), filename)
        att.object_key = object_key
        await asyncio.to_thread(storage.storage.upload_bytes, content, object_key, mime)
        await apply_storage_delta(self.db, self.ctx.tenant_id, len(content))
        await self.db.flush()
        await self.db.refresh(att)
        return AttachmentOut.model_validate(att)

    async def get(self, attachment_id: UUID) -> AttachmentOut:
        """读取附件详情（租户鉴权；不存在/已删抛 ``NotFoundError``）。"""
        att = await self._get_or_raise(attachment_id)
        return AttachmentOut.model_validate(att)

    async def read_image_bytes(self, attachment_id: UUID) -> tuple[bytes, str]:
        """读图片字节（委托 ``miles_core.attachments``）。"""
        return await core_read_image_bytes(self.db, self.ctx, attachment_id)

    async def read_attachment_bytes(self, attachment_id: UUID) -> tuple[bytes, str, str | None]:
        """读任意附件字节（委托 ``miles_core.attachments``）。"""
        return await core_read_attachment_bytes(self.db, self.ctx, attachment_id)

    async def delete(self, attachment_id: UUID) -> None:
        """软删并尝试删除 OSS 对象（存储回退由 quota 层处理）。"""
        att = await self._get_or_raise(attachment_id)
        if att.object_key and att.object_key != "pending":
            try:
                storage = await resolve_object_storage_async(att.tenant_id, self.db)
                await asyncio.to_thread(storage.storage.delete_object, att.object_key, att.object_bucket)
            except Exception:
                logger.warning(
                    "删除附件 OSS 对象失败 attachment_id=%s object_key=%s",
                    attachment_id,
                    att.object_key,
                    exc_info=True,
                )
        await mark_deleted(self.db, att)
        await apply_storage_delta(self.db, att.tenant_id, 0)

    async def _get_or_raise(self, attachment_id: UUID) -> Attachment:
        """按 ID 取未删附件并校验租户归属；缺失或已删抛 ``NotFoundError``，跨租户抛 ``ForbiddenError``。

        A2A 对外面会把跨租户压成 404（见 ``a2a.services.server.read_task_artifact``）——
        「不向对端确认存在性」是那一层自己的职责，本服务不改这一语义。
        """
        att = await self.repo.get_by_id(attachment_id)
        if not att or is_marked_deleted(att):
            raise NotFoundError("附件不存在")
        assert_tenant_access(self.ctx, att.tenant_id)
        return att
