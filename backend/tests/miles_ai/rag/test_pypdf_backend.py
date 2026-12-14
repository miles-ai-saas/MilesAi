"""pypdf 后端：每页 metadata、临时文件清理（含加载失败路径）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.documents import Document

from miles_ai.rag.parse.backends import pypdf as mod


class _Recorder:
    """替代 PyPDFLoader，记录临时文件路径并返回可控结果。"""

    def __init__(self, docs: list[Document], error: Exception | None = None):
        self.docs = docs
        self.error = error
        self.path: str | None = None
        self.bytes: bytes | None = None

    def load(self) -> list[Document]:
        assert self.path is not None
        self.bytes = Path(self.path).read_bytes()
        if self.error is not None:
            raise self.error
        return self.docs


def _patch_loader(monkeypatch, recorder: _Recorder) -> None:
    def factory(path: str):
        recorder.path = path
        return recorder

    monkeypatch.setattr(mod, "PyPDFLoader", factory)


def test_pages_get_source_and_zero_based_page(monkeypatch):
    recorder = _Recorder([Document(page_content="p1", metadata={}), Document(page_content="p2", metadata={})])
    _patch_loader(monkeypatch, recorder)

    docs = mod.load_pdf_documents(b"%PDF", "报告.pdf")

    assert [d.page_content for d in docs] == ["p1", "p2"]
    assert [d.metadata["source"] for d in docs] == ["报告.pdf", "报告.pdf"]
    assert [d.metadata["page"] for d in docs] == [0, 1]
    assert recorder.bytes == b"%PDF"


def test_existing_page_metadata_is_not_overwritten(monkeypatch):
    """PyPDFLoader 已给 page 时不能被 enumerate 下标覆盖。"""
    recorder = _Recorder([Document(page_content="p1", metadata={"page": 7})])
    _patch_loader(monkeypatch, recorder)

    docs = mod.load_pdf_documents(b"%PDF", "a.pdf")

    assert docs[0].metadata["page"] == 7
    assert docs[0].metadata["source"] == "a.pdf"


def test_temp_file_removed_on_success(monkeypatch):
    recorder = _Recorder([Document(page_content="p1", metadata={})])
    _patch_loader(monkeypatch, recorder)

    mod.load_pdf_documents(b"%PDF", "a.pdf")

    assert not Path(recorder.path).exists()


def test_temp_file_removed_when_loader_raises(monkeypatch):
    recorder = _Recorder([], error=RuntimeError("encrypted pdf"))
    _patch_loader(monkeypatch, recorder)

    with pytest.raises(RuntimeError, match="encrypted pdf"):
        mod.load_pdf_documents(b"%PDF", "a.pdf")

    assert not Path(recorder.path).exists()


def test_missing_temp_file_does_not_mask_real_error(monkeypatch):
    """加载器自行删了临时文件时，unlink 不能抛出覆盖原始异常。"""

    class _DeletingRecorder(_Recorder):
        def load(self) -> list[Document]:
            assert self.path is not None
            Path(self.path).unlink()
            raise RuntimeError("original failure")

    recorder = _DeletingRecorder([])
    _patch_loader(monkeypatch, recorder)

    with pytest.raises(RuntimeError, match="original failure"):
        mod.load_pdf_documents(b"%PDF", "a.pdf")


def test_empty_pdf_returns_empty_list(monkeypatch):
    _patch_loader(monkeypatch, _Recorder([]))
    assert mod.load_pdf_documents(b"%PDF", "empty.pdf") == []
