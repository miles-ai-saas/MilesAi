"""文件类型判定（纯函数，零依赖）。

为什么在 ``miles_common``：``is_image_file`` 原先在 ``miles_ai.rag.parse.media``，
但它只是「扩展名 + MIME」的查表判定，不含任何解析逻辑。``miles_core``（更底层）
需要用它校验「读图片字节」的入参，而按分层契约 core 不能依赖 ai，故判定下沉最底层。

``miles_ai.rag.parse.media`` 从本模块 re-export，上传白名单（``upload_policy``）与
解析路由继续共用同一份常量，不会各写一套导致漂移。
"""

from __future__ import annotations

IMAGE_MIMES = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
    }
)
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def file_extension(filename: str) -> str:
    """小写扩展名（含点）。"""
    if "." not in filename:
        return ""
    return filename[filename.rfind(".") :].lower()


def is_image_file(filename: str, mime_type: str) -> bool:
    """是否为受支持的图片（jpeg/png/webp），按 MIME 或扩展名任一命中判定。"""
    ext = file_extension(filename)
    return mime_type in IMAGE_MIMES or ext in IMAGE_EXTENSIONS
