"""附件 DTO（已下沉 ``miles_common.schemas.attachment``）。

``AttachmentOut`` 被媒体资产响应嵌入、``AttachmentUploadMeta`` 被 A2A 入站构造，
都是纯数据结构，放中立层后使用方不必依赖附件域。本模块仅 re-export。
"""

from miles_common.schemas.attachment import AttachmentOut, AttachmentUploadMeta

__all__ = ["AttachmentOut", "AttachmentUploadMeta"]
