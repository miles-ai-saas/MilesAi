"""租户标签库的 API 模型：标签管理接口的输出与入参。

资源响应里的 ``tags`` 字段用 ``miles_common.schemas.tag.TagRefOut``（中性 DTO），
不经本模块转手 —— 六个资源域直接引中立层，避免为一个 DTO 依赖标签域。
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

__all__ = ["TenantTagCreate", "TenantTagOut"]


class TenantTagOut(BaseModel):
    """租户标签库中的一条记录。"""

    id: UUID = Field(description="标签 ID")
    tenant_id: UUID = Field(description="租户 ID")
    name: str = Field(..., description="展示名")
    slug: str = Field(..., description="租户内唯一，由 name 自动 slugify")
    created_at: datetime = Field(description="创建时间")

    model_config = {"from_attributes": True}


class TenantTagCreate(BaseModel):
    """创建标签；同名（同 slug）冲突时返回 409。"""

    name: str = Field(..., min_length=1, max_length=64, description="展示名")
