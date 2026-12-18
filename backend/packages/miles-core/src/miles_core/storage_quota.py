"""租户存储计量：上传前校验、用量统计、用额回写。

为什么在 ``miles_core`` 而不是某个租户域：这个模块的口径是**全租户内容存储**，
同时统计知识库文档（``kb.Document``）与附件（``media.Attachment``），扣的是
``Tenant.max_storage_mb`` / ``storage_used_mb``。它原先住在 ``tenant/kb/services/quota.py``，
于是 ``attachments``、``generative``、``media_assets`` 三个域为了「算一下存储用量」
各自产生了一条指向 ``kb`` 的 import 边 —— 而它们与知识库毫无关系。

口径与运营侧统计一致：``storage_used_mb`` 由实际字节数换算后回写，不做增量累加，
避免删除/失败上传后计量漂移。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError, ForbiddenError
from miles_core.models.kb import Document
from miles_core.models.media.attachment import Attachment
from miles_core.models.platform.system import SystemConfig
from miles_core.models.platform.tenant import Tenant
from miles_core.soft_delete import not_deleted
from miles_core.utils.config_value import system_config_int

DEFAULT_MAX_FILE_MB = 50

_BYTES_PER_MB = 1024 * 1024


async def get_max_file_mb(db: AsyncSession) -> int:
    """单文件大小上限（MB），来自 ``ingest.max_file_mb``，默认 50。"""
    row = await db.scalar(select(SystemConfig.value).where(SystemConfig.key == "ingest.max_file_mb"))
    return system_config_int(row, default=DEFAULT_MAX_FILE_MB, minimum=1)


async def get_max_upload_bytes(db: AsyncSession) -> int:
    """单文件字节上限；供服务层有界读取上传体，避免在体积校验前整份读入内存。"""
    return await get_max_file_mb(db) * _BYTES_PER_MB


async def _load_tenant(db: AsyncSession, tenant_id: UUID) -> Tenant:
    """加载租户行，不存在抛 ``ForbiddenError``。"""
    tenant = await db.get(Tenant, tenant_id)
    if not tenant:
        raise ForbiddenError("租户不存在")
    return tenant


async def sum_storage_bytes(db: AsyncSession, tenant_id: UUID) -> int:
    """文档 + 附件的 ``file_size`` 合计（字节）。"""
    doc_bytes = await db.scalar(
        select(func.coalesce(func.sum(Document.file_size), 0)).where(
            Document.tenant_id == tenant_id,
            not_deleted(Document),
        )
    )
    att_bytes = await db.scalar(
        select(func.coalesce(func.sum(Attachment.file_size), 0)).where(
            Attachment.tenant_id == tenant_id,
            not_deleted(Attachment),
        )
    )
    return int(doc_bytes or 0) + int(att_bytes or 0)


async def assert_can_upload_bytes(db: AsyncSession, tenant_id: UUID, file_size: int) -> None:
    """校验单文件大小与租户总存储上限。"""
    if file_size <= 0:
        raise BadRequestError("文件内容为空")
    max_mb = await get_max_file_mb(db)
    if file_size > max_mb * _BYTES_PER_MB:
        raise BadRequestError(f"单文件不能超过 {max_mb} MB")

    tenant = await _load_tenant(db, tenant_id)
    used_bytes = await sum_storage_bytes(db, tenant_id)
    projected_mb = (used_bytes + file_size + _BYTES_PER_MB - 1) // _BYTES_PER_MB
    if projected_mb > tenant.max_storage_mb:
        raise ForbiddenError(f"存储空间不足（已用约 {used_bytes // _BYTES_PER_MB} MB / 上限 {tenant.max_storage_mb} MB）")


async def apply_storage_delta(db: AsyncSession, tenant_id: UUID, delta_bytes: int) -> None:
    """触发租户 ``storage_used_mb`` 重算（与运营侧统计口径一致）。

    计量口径是**全量重算**而非增量累加，所以 ``delta_bytes`` 只是调用方的
    语义标记（上传传文件大小、删除传 0），不参与计算。

    注意：早先这里写的是「``0`` 表示内容已删除，请重算」却在开头
    ``if delta_bytes == 0: return`` —— 删除路径（文档 / 附件）传的正是 0，
    于是用量永远停在删除前的值。删除后必须重算，才能把腾出的空间还回去。
    """
    tenant = await _load_tenant(db, tenant_id)
    used_bytes = await sum_storage_bytes(db, tenant_id)
    tenant.storage_used_mb = max(0, used_bytes // _BYTES_PER_MB)
    await db.flush()
