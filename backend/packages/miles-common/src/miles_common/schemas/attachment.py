"""附件 DTO：上传元数据与对外输出。

为什么在 ``miles_common``：``AttachmentOut`` 被嵌进媒体资产的响应模型，``AttachmentUploadMeta``
被 A2A 入站解析构造 —— 二者都是**纯数据结构**，与「附件怎么上传/删除」无关。原先放在
``tenant/attachments/schemas``，任何需要描述一个附件的域都得依赖附件域。

与 ``miles_common.schemas.tag.TagRefOut``、``miles_common.schemas.task.TaskSummary``
同一处理口径：跨域传递的 DTO 放中立层。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class AttachmentUploadMeta(BaseModel):
    """上传附件时携带的业务归属信息（用途与关联资源）。"""

    purpose: str = Field(default="general", max_length=64, description="附件用途")
    resource_type: str | None = Field(default=None, max_length=64, description="关联资源类型")
    resource_id: UUID | None = Field(default=None, description="关联资源 ID")


class AttachmentOut(BaseModel):
    """附件对外输出；不含对象存储 key，读取需走内容接口鉴权。"""

    id: UUID = Field(description="附件 ID")
    tenant_id: UUID = Field(description="租户 ID")
    uploaded_by: UUID = Field(description="上传用户 ID")
    filename: str = Field(description="原始文件名")
    mime_type: str = Field(description="MIME 类型")
    file_size: int = Field(description="文件大小（字节）")
    object_bucket: str = Field(description="对象存储桶名")
    purpose: str = Field(description="附件用途")
    resource_type: str | None = Field(default=None, description="关联资源类型")
    resource_id: UUID | None = Field(default=None, description="关联资源 ID")
    created_at: datetime = Field(description="上传时间")

    model_config = {"from_attributes": True}
