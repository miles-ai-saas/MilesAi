"""Docling 后端：分页策略、临时文件后缀白名单与清理、失败回退。"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from miles_ai.rag.parse.backends import docling as dl

# ── markdown_pages_to_documents ─────────────────────────────


def test_empty_markdown_returns_no_documents():
    assert dl.markdown_pages_to_documents("   \n\n ", filename="a.pdf") == []


def test_page_break_placeholder_splits_into_zero_based_pages():
    markdown = f"page-one{dl.PAGE_BREAK_PLACEHOLDER}page-two{dl.PAGE_BREAK_PLACEHOLDER}page-three"
    docs = dl.markdown_pages_to_documents(markdown, filename="a.pdf")

    assert [d.page_content for d in docs] == ["page-one", "page-two", "page-three"]
    assert [d.metadata["page"] for d in docs] == [0, 1, 2]
    assert {d.metadata["parser"] for d in docs} == {"docling"}
    assert {d.metadata["source"] for d in docs} == {"a.pdf"}


def test_placeholder_with_single_part_falls_through_to_whole_text():
    """整篇只有一个占位符（前面没有正文）时不能返回空列表。"""
    markdown = f"{dl.PAGE_BREAK_PLACEHOLDER}only-body"
    docs = dl.markdown_pages_to_documents(markdown, filename="a.pdf")

    assert len(docs) == 1
    assert docs[0].metadata["page"] == 0
    assert "only-body" in docs[0].page_content


def test_per_page_export_used_when_document_has_pages():
    class FakeDoc:
        pages = [object(), object()]

        def __init__(self):
            self.calls: list[int] = []

        def export_to_markdown(self, *, page_no: int | None = None, page_break_placeholder: str | None = None):
            if page_no is None:
                return "whole"
            self.calls.append(page_no)
            return f"content-{page_no}"

    doc = FakeDoc()
    docs = dl.markdown_pages_to_documents("whole", filename="b.pdf", dl_doc=doc)

    assert [d.page_content for d in docs] == ["content-1", "content-2"]
    assert [d.metadata["page"] for d in docs] == [0, 1]
    assert doc.calls == [1, 2]


def test_blank_page_markdown_is_skipped():
    class FakeDoc:
        pages = [object(), object()]

        def export_to_markdown(self, *, page_no: int | None = None, page_break_placeholder: str | None = None):
            return "   " if page_no == 1 else "page-2"

    docs = dl.markdown_pages_to_documents("whole", filename="c.pdf", dl_doc=FakeDoc())

    assert [d.page_content for d in docs] == ["page-2"]
    assert docs[0].metadata["page"] == 1


def test_partial_page_export_failure_falls_back_to_whole_text():
    """第 2 页导出失败时，不能只返回第 1 页——后面的正文会整段静默丢失。"""

    class FakeDoc:
        pages = [object(), object(), object()]

        def export_to_markdown(self, *, page_no: int | None = None, page_break_placeholder: str | None = None):
            if page_no == 1:
                return "page-1"
            raise RuntimeError("docling page_no bug")

    docs = dl.markdown_pages_to_documents("whole-text-all-pages", filename="d.pdf", dl_doc=FakeDoc())

    assert len(docs) == 1
    assert docs[0].page_content == "whole-text-all-pages"
    assert docs[0].metadata["page"] == 0


def test_single_page_without_pages_attr_returns_whole_text():
    class FakeDoc:
        def export_to_markdown(self, *, page_no: int | None = None, page_break_placeholder: str | None = None):
            raise AssertionError("单页不应走按页导出")

    docs = dl.markdown_pages_to_documents("whole", filename="e.pdf", dl_doc=FakeDoc())
    assert [d.page_content for d in docs] == ["whole"]


# ── docling_available ───────────────────────────────────────


def test_docling_available_reflects_import(monkeypatch):
    fake = types.ModuleType("docling")
    monkeypatch.setitem(sys.modules, "docling", fake)
    assert dl.docling_available() is True

    monkeypatch.setitem(sys.modules, "docling", None)  # import 时抛 ImportError
    assert dl.docling_available() is False


# ── load_documents_with_docling ─────────────────────────────


class _FakeConverter:
    """记录 Docling 实际读到的临时文件路径/字节。"""

    instances: list[_FakeConverter] = []
    markdown = "hello"
    pages: list[object] | None = None
    fail_convert: Exception | None = None

    def __init__(self):
        self.converted_path: str | None = None
        self.converted_bytes: bytes | None = None
        _FakeConverter.instances.append(self)

    def convert(self, path: str):
        self.converted_path = path
        if self.fail_convert is not None:
            raise self.fail_convert
        self.converted_bytes = Path(path).read_bytes()
        document = _FakeDocument(self.markdown, self.pages)
        return types.SimpleNamespace(document=document)


class _FakeDocument:
    def __init__(self, markdown: str, pages: list[object] | None):
        if pages:
            self.pages = pages
        self._markdown = markdown

    def export_to_markdown(self, *, page_no: int | None = None, page_break_placeholder: str | None = None):
        return self._markdown


@pytest.fixture
def fake_docling(monkeypatch):
    _FakeConverter.instances = []
    _FakeConverter.markdown = "hello"
    _FakeConverter.pages = None
    _FakeConverter.fail_convert = None

    pkg = types.ModuleType("docling")
    mod = types.ModuleType("docling.document_converter")
    mod.DocumentConverter = _FakeConverter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docling", pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", mod)
    return _FakeConverter


@pytest.mark.parametrize("ext", [".pdf", ".docx", ".pptx", ".xlsx", ".html", ".png"])
def test_known_extension_is_preserved_for_converter(fake_docling, ext):
    docs = dl.load_documents_with_docling(b"%PDF-1.7", "f", ext)

    assert [d.page_content for d in docs] == ["hello"]
    assert fake_docling.instances[0].converted_path.endswith(ext)
    assert fake_docling.instances[0].converted_bytes == b"%PDF-1.7"


def test_unknown_or_traversing_extension_is_neutralised(fake_docling):
    """扩展名来自用户文件名，不能拼出 /tmp/xxx.pdf/../../evil 这类路径。"""
    dl.load_documents_with_docling(b"data", "evil.pdf/../../x", ".pdf/../../x")

    assert fake_docling.instances[0].converted_path.endswith(".bin")


def test_temp_file_removed_after_success(fake_docling):
    dl.load_documents_with_docling(b"data", "f", ".pdf")
    assert not Path(fake_docling.instances[0].converted_path).exists()


def test_temp_file_removed_after_converter_failure(fake_docling):
    fake_docling.fail_convert = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
        dl.load_documents_with_docling(b"data", "f", ".pdf")

    # 失败路径同样要清理，否则每次解析失败都留一个临时文件
    assert not Path(fake_docling.instances[0].converted_path).exists()


def test_empty_markdown_raises_value_error(fake_docling):
    fake_docling.markdown = "   "

    with pytest.raises(ValueError, match="未提取到有效文本"):
        dl.load_documents_with_docling(b"data", "f", ".pdf")


def test_multi_page_document_splits_per_page(fake_docling):
    """document 带 pages 且按页导出可用时，应产出逐页 Document（page 0-based）。"""
    fake_docling.markdown = "whole"
    fake_docling.pages = [object(), object()]
    docs = dl.load_documents_with_docling(b"data", "f", ".pdf")

    # 假 document 每页都返回同一段 markdown，故断言页数与页码而非拼接结果
    assert [d.metadata["page"] for d in docs] == [0, 1]
    assert {d.metadata["parser"] for d in docs} == {"docling"}
