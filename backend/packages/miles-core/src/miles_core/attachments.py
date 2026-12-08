"""附件表的通用读能力（查行 + 租户鉴权 + 对象存储读取 + 分页）。

为什么在 ``miles_core``：``generative``（朗读生成结果）、``compliance``（视觉审核图片）、
``a2a``（对外回传产物）、``tools``（列附件工具）都要「按 attachment_id 取字节」或
「按资源范围列出附件」，但它们与附件的上传/软删管理毫无关系 —— 需要的只是读。

原先这些读能力挂在 ``tenant/attachments/services``，于是四个域被一个纯读原语粘在了
附件域上。附件域保留的是管理侧：上传、软删、meta 字典。

与 ``miles_core.storage_quota`` 同层、同口径：对象存储客户端是同步实现，故读写一律经
``asyncio.to_thread`` 离线，避免阻塞事件循环（见 ``tests/test_no_blocking_calls_in_async.py``）。
"""

from __future__ import annotations

import asyncio
from uuid import UUID

from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.media_kind import is_image_file
from miles_common.schema import PageParams, PageResult
from miles_common.schemas.attachment import AttachmentOut
from miles_core.infra.storage.resolve import resolve_object_storage_async
from miles_core.logging import get_logger
from miles_core.models.media.attachment import Attachment
from miles_core.pagination import paginate
from miles_core.soft_delete import is_marked_deleted
from miles_core.tenant import TenantContext, assert_tenant_access

logger = get_logger(__name__)

# 1x1 透明 PNG（脏数据兜底，避免前端 broken image）
_EMPTY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6260000000000500013fd608ec0000000049454e44ae426082"
)


async def get_attachment_or_raise(db: AsyncSession, ctx: TenantContext, attachment_id: UUID) -> Attachment:
    """按 ID 取未删附件并校验租户归属。

    缺失/已删抛 ``NotFoundError``，跨租户抛 ``ForbiddenError``。A2A 对外面会把跨租户
    压成 404（见 ``a2a.services.server.read_task_artifact``）—— 「不向对端确认存在性」
    是那一层自己的职责，本函数不改这一语义。
    """
    att = await db.get(Attachment, attachment_id)
    if not att or is_marked_deleted(att):
        raise NotFoundError("附件不存在")
    assert_tenant_access(ctx, att.tenant_id)
    return att


async def read_attachment_bytes(
    db: AsyncSession,
    ctx: TenantContext,
    attachment_id: UUID,
) -> tuple[bytes, str, str | None]:
    """按租户鉴权读取任意附件字节（不做类型校验）。

    返回 ``(data, mime_type, filename)``；不存在/已删抛 ``NotFoundError``，
    文件未就绪抛 ``BadRequestError``。读取失败不吞异常（与 ``read_image_bytes``
    的图片占位兜底不同，音频等需真实字节）。
    """
    att = await get_attachment_or_raise(db, ctx, attachment_id)
    if not att.object_key or att.object_key == "pending":
        raise BadRequestError("附件文件未就绪")
    storage = await resolve_object_storage_async(att.tenant_id, db)
    data = await asyncio.to_thread(storage.storage.download_bytes, att.object_key, att.object_bucket)
    return data, att.mime_type or "application/octet-stream", att.filename


async def read_image_bytes(
    db: AsyncSession,
    ctx: TenantContext,
    attachment_id: UUID,
) -> tuple[bytes, str]:
    """校验租户与图片类型后读取字节（供 vision / 内容 API）。

    若文件已不存在（脏数据），返回透明占位图而非 500。
    """
    att = await get_attachment_or_raise(db, ctx, attachment_id)
    if not is_image_file(att.filename, att.mime_type):
        raise BadRequestError("附件不是支持的图片格式（jpeg/png/webp）")
    if not att.object_key or att.object_key == "pending":
        raise BadRequestError("附件文件未就绪")
    try:
        storage = await resolve_object_storage_async(att.tenant_id, db)
        data = await asyncio.to_thread(storage.storage.download_bytes, att.object_key, att.object_bucket)
    except Exception:
        logger.warning(
            "读取附件对象存储失败 attachment_id=%s object_key=%s",
            attachment_id,
            att.object_key,
            exc_info=True,
        )
        data = b""
    if not data:
        data = _EMPTY_PNG
    return data, "image/png"


async def list_attachments_page(
    db: AsyncSession,
    ctx: TenantContext,
    params: PageParams,
    *,
    purpose: str | None = None,
    resource_type: str | None = None,
    resource_id: UUID | None = None,
) -> PageResult[AttachmentOut]:
    """按用途/关联资源过滤，分页列出当前租户未删附件（时间倒序）。

    只做「查表 + 装配 DTO」；附件生命周期规则（配额、OSS 删除）仍归附件域。
    """
    filters: list[ColumnElement[bool]] = [Attachment.tenant_id == ctx.tenant_id]
    if purpose:
        filters.append(Attachment.purpose == purpose)
    if resource_type:
        filters.append(Attachment.resource_type == resource_type)
    if resource_id:
        filters.append(Attachment.resource_id == resource_id)
    page = await paginate(
        db,
        Attachment,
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
