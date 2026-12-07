"""提示词模板 ORM 的 L1 兼容入口。

定义已上移 ``miles_core.models.prompt``（ORM 统一放在核心模型层，避免租户域持有
schema 源）。本模块仅 re-export，保持既有 ``miles_portal.tenant.prompts.models``
import 稳定 —— 与 ``tenant.marketplace.models`` 同一处理方式。
"""

from __future__ import annotations

from miles_core.models.prompt.models import (
    PromptTemplate,
)

__all__ = [
    "PromptTemplate",
]
