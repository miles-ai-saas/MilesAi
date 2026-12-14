"""检索结果按 vector_type（text/image/audio/video）过滤。"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_ai.rag.retrieve import media_filter as mf
from miles_ai.rag.retrieve.media_filter import filter_hits_by_media_types_async


def _db_returning(rows):
    result = MagicMock()
    result.all.return_value = rows
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_no_media_types_returns_hits_untouched():
    hits = [{"chunk_id": str(uuid4()), "score": 0.5}]
    db = _db_returning([])
    assert await filter_hits_by_media_types_async(db, hits, None) is hits
    assert await filter_hits_by_media_types_async(db, hits, []) is hits
    assert await filter_hits_by_media_types_async(db, hits, ["  ", ""]) is hits
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_empty_hits_short_circuits():
    db = _db_returning([])
    assert await filter_hits_by_media_types_async(db, [], ["image"]) == []
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_all_chunk_ids_invalid_returns_empty_without_sql():
    db = _db_returning([])
    hits = [{"chunk_id": "not-a-uuid"}, {"chunk_id": None}]
    assert await filter_hits_by_media_types_async(db, hits, ["image"]) == []
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_filters_by_vector_type_and_annotates_hits():
    image_chunk = uuid4()
    audio_chunk = uuid4()
    orphan_chunk = uuid4()
    db = _db_returning([(image_chunk, "IMAGE"), (audio_chunk, "audio")])
    hits = [
        {"chunk_id": str(image_chunk), "score": 0.9},
        {"chunk_id": str(audio_chunk), "score": 0.8},
        # kb_vector_refs 无记录（历史索引缺失）→ 按 text 处理
        {"chunk_id": str(orphan_chunk), "score": 0.7},
    ]

    out = await filter_hits_by_media_types_async(db, hits, ["image"])

    assert [h["chunk_id"] for h in out] == [str(image_chunk)]
    assert out[0]["vector_type"] == "image"
    assert out[0]["score"] == 0.9
    # 原 hit 不被就地改写
    assert "vector_type" not in hits[0]


@pytest.mark.asyncio
async def test_orphan_chunk_defaults_to_text():
    chunk = uuid4()
    db = _db_returning([])
    out = await filter_hits_by_media_types_async(db, [{"chunk_id": str(chunk)}], ["text"])
    assert out == [{"chunk_id": str(chunk), "vector_type": "text"}]


@pytest.mark.asyncio
async def test_duplicate_chunk_ids_queried_once():
    chunk = uuid4()
    db = _db_returning([(chunk, "image")])
    hits = [{"chunk_id": str(chunk)}, {"chunk_id": str(chunk)}]

    out = await filter_hits_by_media_types_async(db, hits, ["image"])

    assert len(out) == 2
    stmt = db.execute.call_args.args[0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert compiled.count(chunk.hex) == 1  # 去重后 IN 参数只出现一组


@pytest.mark.asyncio
async def test_tenant_scope_applied_when_given():
    chunk = uuid4()
    tenant_id = uuid4()
    db = _db_returning([(chunk, "image")])

    await filter_hits_by_media_types_async(db, [{"chunk_id": str(chunk)}], ["image"], tenant_id=tenant_id)

    stmt = db.execute.call_args.args[0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert tenant_id.hex in compiled
    assert "deleted_at IS NULL" in compiled


@pytest.mark.asyncio
async def test_no_tenant_scope_when_not_given():
    chunk = uuid4()
    db = _db_returning([(chunk, "image")])

    await filter_hits_by_media_types_async(db, [{"chunk_id": str(chunk)}], ["image"])

    stmt = db.execute.call_args.args[0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "tenant_id =" not in compiled
    assert "deleted_at IS NULL" in compiled


def test_allowed_types_normalizes_case_and_blanks():
    assert mf._allowed_types([" Image ", "AUDIO", ""]) == {"image", "audio"}
    assert mf._allowed_types(None) is None
    assert mf._allowed_types([" ", ""]) is None
