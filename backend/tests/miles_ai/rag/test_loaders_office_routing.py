"""loaders 路由的剩余分支：Office+docling 缺依赖、纯 MIME 判定 PDF、空文本合并。"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from langchain_core.documents import Document

from miles_ai.rag.parse.loaders import documents_to_plain_text, load_documents_from_bytes
from miles_common.exceptions import BadRequestError
from miles_core.config import get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_office_with_docling_backend_but_missing_dependency_reports_install_hint(monkeypatch):
    """已配 docling 但 Worker 没装包：文案要指向依赖，而不是让用户改配置。"""
    monkeypatch.setenv("PARSE_PDF_BACKEND", "docling")

    with patch("miles_ai.rag.parse.loaders.docling_available", return_value=False):
        with pytest.raises(BadRequestError, match="需要 docling"):
            load_documents_from_bytes(b"PK", "季度报告.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")


def test_office_uses_docling_when_available(monkeypatch):
    monkeypatch.setenv("PARSE_PDF_BACKEND", "docling")
    fake_docs = [Document(page_content="表格", metadata={"parser": "docling"})]

    with (
        patch("miles_ai.rag.parse.loaders.docling_available", return_value=True),
        patch("miles_ai.rag.parse.loaders.load_documents_with_docling", return_value=fake_docs) as docling,
    ):
        docs = load_documents_from_bytes(b"PK", "季度报告.xlsx", "application/octet-stream")

    docling.assert_called_once()
    assert docs == fake_docs


def test_pdf_mime_without_extension_routes_to_docling(monkeypatch):
    """扩展名缺失时仍要按 MIME 识别成 PDF，而不是落到「不支持该文件类型」。"""
    monkeypatch.setenv("PARSE_PDF_BACKEND", "docling")
    fake_docs = [Document(page_content="page", metadata={"parser": "docling"})]

    with (
        patch("miles_ai.rag.parse.loaders.docling_available", return_value=True),
        patch("miles_ai.rag.parse.loaders.load_documents_with_docling", return_value=fake_docs) as docling,
    ):
        docs = load_documents_from_bytes(b"%PDF", "download", "application/pdf")

    docling.assert_called_once()
    assert docs == fake_docs


def test_pdf_mime_without_extension_falls_back_to_pypdf(monkeypatch):
    monkeypatch.setenv("PARSE_PDF_BACKEND", "pypdf")
    fake_docs = [Document(page_content="page", metadata={})]

    with patch("miles_ai.rag.parse.loaders.load_pdf_documents", return_value=fake_docs) as pypdf:
        docs = load_documents_from_bytes(b"%PDF", "download", "application/pdf")

    pypdf.assert_called_once()
    assert docs[0].metadata["parser"] == "pypdf"


def test_documents_to_plain_text_returns_empty_for_blank_docs():
    assert documents_to_plain_text([]) == ""
    assert documents_to_plain_text([Document(page_content="   ", metadata={})]) == ""


def test_documents_to_plain_text_trims_each_page():
    text = documents_to_plain_text(
        [
            Document(page_content="  第一页  ", metadata={}),
            Document(page_content="", metadata={}),
            Document(page_content="  第二页", metadata={}),
        ]
    )
    assert text == "第一页\n\n第二页"


def test_binary_office_ext_with_pypdf_backend_is_rejected(monkeypatch):
    monkeypatch.setenv("PARSE_PDF_BACKEND", "pypdf")

    with pytest.raises(BadRequestError, match="PARSE_PDF_BACKEND"):
        load_documents_from_bytes(b"PK", "a.pptx", "application/octet-stream")


def test_unknown_type_rejected_even_with_docling_backend(monkeypatch):
    """docling 后端只覆盖已知扩展名/PDF，其余类型仍要给「暂不支持」而不是硬塞给 docling。"""
    monkeypatch.setenv("PARSE_PDF_BACKEND", "docling")

    with patch("miles_ai.rag.parse.loaders.load_documents_with_docling") as docling:
        with pytest.raises(BadRequestError, match="暂不支持"):
            load_documents_from_bytes(b"MZ", "setup.exe", "application/x-msdownload")

    docling.assert_not_called()
