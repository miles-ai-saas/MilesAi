"""
PDF 解析：LangChain PyPDFLoader（轻量、无 docling 依赖）。

当 ``PARSE_PDF_BACKEND`` 非 docling，或 docling 失败且 ``parse_docling_fallback_pypdf=true`` 时使用。
每页一个 Document，metadata.page 为 0-based。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from langchain_community.document_loaders import PyPDFLoader
from langchain_core.documents import Document


def load_pdf_documents(data: bytes, filename: str) -> list[Document]:
    """PyPDF 按页加载 PDF，metadata.parser=pypdf（PARSE_PDF_BACKEND 非 docling 或回退）。"""
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        docs = PyPDFLoader(tmp_path).load()
        for i, doc in enumerate(docs):
            doc.metadata["source"] = filename
            # page 为 0-based；入库时由 chunk.page_no_from_metadata 转为 1-based
            doc.metadata.setdefault("page", i)
        return docs
    finally:
        # missing_ok：加载器自身或操作系统清理过临时文件时，不能让 unlink 的
        # FileNotFoundError 盖掉真正的解析异常。
        Path(tmp_path).unlink(missing_ok=True)
