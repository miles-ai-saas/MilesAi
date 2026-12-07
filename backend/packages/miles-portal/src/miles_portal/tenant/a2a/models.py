"""A2A 数据模型 ORM 的 L1 兼容入口。

定义已上移 ``miles_core.models.a2a``（ORM 统一放在核心模型层，避免租户域持有
schema 源）。本模块仅 re-export，保持既有 ``miles_portal.tenant.a2a.models``
import 稳定 —— 与 ``tenant.marketplace.models`` 同一处理方式。
"""

from __future__ import annotations

from miles_core.models.a2a.models import (
    A2aInvokePolicy,
    A2aPeer,
    A2aPeerBinding,
    A2aPeerStatus,
    A2aPlanTrigger,
    AgentA2aPeerRef,
)

__all__ = [
    "A2aInvokePolicy",
    "A2aPeer",
    "A2aPeerBinding",
    "A2aPeerStatus",
    "A2aPlanTrigger",
    "AgentA2aPeerRef",
]
