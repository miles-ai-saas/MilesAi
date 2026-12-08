"""ORM 索引命名约定：``idx_*`` 普通索引。

逻辑外键（不建 DB 级 ForeignKey）由各模型直接写 ``mapped_column(UUID(as_uuid=True))``；
此处只保留索引构造简写，避免一个函数壳把「没有强约束」这件事藏起来。
"""

from __future__ import annotations

from sqlalchemy import Index


def idx(name: str, *columns: str) -> Index:
    """普通索引 ``idx_*``。"""
    return Index(name, *columns)
