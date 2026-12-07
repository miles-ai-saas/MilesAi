"""合规 ORM 的 L1 兼容入口。

定义已上移 ``miles_core.models.compliance.models``（ORM 统一放在核心模型层，
避免租户域持有 schema 源）。本模块仅 re-export，保持既有
``miles_portal.tenant.compliance.models`` import 稳定。
"""

from __future__ import annotations

from miles_core.models.compliance.constants import SensitiveAction
from miles_core.models.compliance.models import (
    COMPLIANCE_SCOPE_TENANT,
    DEFAULT_WORD_LIBRARY_NAME,
    ComplianceLibraryBinding,
    InterceptLog,
    LibraryWordBinding,
    SensitiveWordEntry,
    WordLibrary,
)

__all__ = [
    "COMPLIANCE_SCOPE_TENANT",
    "DEFAULT_WORD_LIBRARY_NAME",
    "ComplianceLibraryBinding",
    "InterceptLog",
    "LibraryWordBinding",
    "SensitiveAction",
    "SensitiveWordEntry",
    "WordLibrary",
]
