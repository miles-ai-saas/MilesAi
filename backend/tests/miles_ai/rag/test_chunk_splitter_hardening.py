"""分片参数与页码的脏输入：入库管道不得因一处元数据异常而整篇失败。

``chunk_size`` / ``chunk_overlap`` 在 KB schema 上是**各自独立**的范围校验
（``ge=100`` / ``0..500``），所以 ``chunk_size=100`` + ``chunk_overlap=500``
这种组合能存进库，而 LangChain 对此直接抛
``ValueError: Got a larger chunk overlap (500) than chunk size (100)`` —— 该文档
从此永远无法入库，且报错是英文内部信息。页码 metadata 也同样不保证是数字。
"""

from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.documents import Document

from miles_ai.rag.chunk import splitter as splitter_mod
from miles_ai.rag.chunk.splitter import (
    _chunk_markdown_document,
    _resolve_chunk_params,
    chunk_documents,
    page_no_from_metadata,
    split_text,
)

# ---------------------------------------------------------------- 参数收敛


@pytest.mark.parametrize(
    ("size", "overlap", "expected"),
    [
        (100, 500, (100, 99)),
        (500, 500, (500, 499)),
        (500, None, (500, 50)),
        (None, None, (500, 50)),
        (0, 0, (1, 0)),
        (-10, -10, (1, 0)),
        ("800", "100", (800, 100)),
        ("abc", "xyz", (500, 50)),
        (True, True, (500, 50)),
    ],
)
def test_resolve_chunk_params_clamps_invalid_combinations(size: Any, overlap: Any, expected: tuple[int, int]):
    assert _resolve_chunk_params(size, overlap) == expected


def test_split_text_with_overlap_larger_than_size():
    """回归：overlap ≥ size 时 LangChain 抛 ValueError，整篇文档无法入库。"""
    parts = split_text("hello world " * 30, chunk_size=100, overlap=500)

    assert parts


def test_split_text_empty():
    assert split_text("   ") == []
    assert split_text("") == []


def test_chunk_documents_empty_inputs():
    assert chunk_documents([]) == []
    assert chunk_documents([Document(page_content="  \n\t ")]) == []


# ---------------------------------------------------------------- 页码


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        (None, None),
        ("page:3", None),
        ({}, None),
        ({"page_no": 3}, 3),
        ({"page_no": "3"}, 3),
        ({"page_no": 0}, None),
        ({"page_no": "abc"}, None),
        ({"page_no": True}, None),
        ({"page_number": 2}, 2),
        ({"page_no": None, "page_number": 4}, 4),
        ({"page": 0}, 1),
        ({"page": "2"}, 3),
        ({"page": None}, None),
        ({"page": "N/A"}, 1),
        ({"page": -1}, None),
    ],
)
def test_page_no_from_metadata_tolerates_dirty_values(meta: Any, expected: int | None):
    assert page_no_from_metadata(meta) == expected


def test_pypdf_dirty_page_metadata_does_not_break_chunking():
    docs = [
        Document(page_content="page one " * 20, metadata={"parser": "pypdf", "page": "N/A"}),
        Document(page_content="page two " * 20, metadata={"parser": "pypdf", "page": 1}),
    ]

    chunks = chunk_documents(docs, chunk_size=40, overlap=0)

    assert {c.page_no for c in chunks} == {1, 2}


# ---------------------------------------------------------------- Markdown 分支


def test_markdown_long_section_is_recursively_split():
    """超长 Markdown 段落在保留标题边界后再按长度切分。"""
    body = "内容很长。" * 40
    chunks = chunk_documents(
        [Document(page_content=f"# 标题\n\n{body}", metadata={"parser": "docling", "page": 0})],
        chunk_size=60,
        overlap=0,
    )

    assert len(chunks) > 1
    assert all(c.page_no == 1 for c in chunks)


def test_markdown_falls_back_when_splitter_returns_nothing(monkeypatch):
    """标题切分器返回空列表时退回整段，而不是丢掉这一页。"""
    monkeypatch.setattr(
        splitter_mod.MarkdownHeaderTextSplitter,
        "split_text",
        lambda self, text: [],
    )

    pieces = _chunk_markdown_document(
        Document(page_content="正文", metadata={"page": 0}),
        chunk_size=100,
        overlap=0,
    )

    assert [p.content for p in pieces] == ["正文"]
    assert pieces[0].page_no == 1


def test_markdown_skips_blank_sub_chunks(monkeypatch):
    """递归切分产生空白片段时跳过，不能写入空 chunk。"""
    monkeypatch.setattr(
        splitter_mod,
        "_recursive_split_document",
        lambda doc, **kwargs: [Document(page_content="   ", metadata={})],
    )

    pieces = _chunk_markdown_document(
        Document(page_content="x" * 200, metadata={"page": 0}),
        chunk_size=10,
        overlap=0,
    )

    assert pieces == []


def test_markdown_document_without_content_returns_nothing():
    assert _chunk_markdown_document(Document(page_content="  "), chunk_size=100, overlap=0) == []


def test_markdown_keeps_existing_page_metadata():
    """段落已带 page 时不要用外层页码覆盖（docling 按页导出时 Metadata 自带页码）。"""
    with patch.object(
        splitter_mod.MarkdownHeaderTextSplitter,
        "split_text",
        lambda self, text: [Document(page_content="段落", metadata={"page": 4})],
    ):
        pieces = _chunk_markdown_document(
            Document(page_content="# 标题\n正文", metadata={"page": 0}),
            chunk_size=100,
            overlap=0,
        )

    assert pieces[0].page_no == 5
