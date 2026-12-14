"""关键词检索（hybrid 的关键词路）：ILIKE 转义、脏输入与 hit 结构。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_ai.rag.retrieve import keyword as kw
from miles_ai.rag.retrieve.keyword import (
    MAX_KEYWORD_QUERY_CHARS,
    build_like_pattern,
    escape_like,
    search_chunks_by_keyword,
)


def test_escape_like_treats_wildcards_as_literals():
    assert escape_like("100%") == "100\\%"
    assert escape_like("a_b") == "a\\_b"
    assert escape_like("c:\\tmp") == "c:\\\\tmp"


def test_build_like_pattern_rejects_empty_and_nul_only():
    assert build_like_pattern("") is None
    assert build_like_pattern("   ") is None
    # PG text 不接受 NUL 字节，纯 NUL 查询须直接放弃关键词路
    assert build_like_pattern("\x00\x00") is None


def test_build_like_pattern_strips_nul_and_wraps_wildcards():
    # 查询里的 % 必须被转义，否则 `%100%%` 会把整张分片表的命中都召回来
    assert build_like_pattern(" 收益 100% ") == "%收益 100\\%%"


def test_build_like_pattern_truncates_overlong_query():
    pattern = build_like_pattern("x" * (MAX_KEYWORD_QUERY_CHARS + 50))
    assert pattern is not None
    assert pattern == "%" + "x" * MAX_KEYWORD_QUERY_CHARS + "%"


def test_keyword_stmt_uses_explicit_escape_char():
    """ILIKE 必须带 ESCAPE，否则转义符在标准 SQL 下无效。"""
    stmt = kw._keyword_stmt(uuid4(), uuid4(), "%abc\\%%", 5)
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "ESCAPE" in compiled.upper()
    assert "LIMIT 5" in compiled.upper()


@pytest.mark.asyncio
async def test_search_chunks_by_keyword_skips_sql_for_blank_query():
    db = MagicMock()
    db.execute = AsyncMock()
    hits = await search_chunks_by_keyword(db, tenant_id=uuid4(), kb_id=uuid4(), query="  ")
    assert hits == []
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_search_chunks_by_keyword_maps_rows_to_hits():
    chunk_a, doc_a = uuid4(), uuid4()
    result = MagicMock()
    result.all.return_value = [
        (chunk_a, doc_a, "内容" * 400),
        (uuid4(), uuid4(), None),
    ]
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)

    hits = await search_chunks_by_keyword(
        db,
        tenant_id=uuid4(),
        kb_id=uuid4(),
        query="内容",
        limit=2,
    )

    assert [h["chunk_id"] for h in hits] == [str(chunk_a), hits[1]["chunk_id"]]
    assert hits[0]["document_id"] == str(doc_a)
    assert len(hits[0]["content_preview"]) == 500
    assert hits[1]["content_preview"] == ""
    assert hits[0]["score"] == pytest.approx(1.0)
    assert hits[1]["score"] == pytest.approx(0.5)
    assert hits[1]["score_keyword"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_search_chunks_by_keyword_tolerates_zero_limit():
    """limit=0 时分数公式不能除零。"""
    result = MagicMock()
    result.all.return_value = [(uuid4(), uuid4(), "x")]
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)

    hits = await search_chunks_by_keyword(db, tenant_id=uuid4(), kb_id=uuid4(), query="x", limit=0)

    assert len(hits) == 1
    assert hits[0]["score"] == 1.0


@pytest.mark.asyncio
async def test_search_chunks_by_keyword_accepts_async_mock_execute_with_result_only():
    """db.execute 返回带 .all() 的对象即可（不依赖 result.scalars）。"""
    db = MagicMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    assert await search_chunks_by_keyword(db, tenant_id=uuid4(), kb_id=uuid4(), query="q") == []
