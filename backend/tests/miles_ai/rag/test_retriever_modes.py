"""KB 检索入口：模式解析、limit/alpha 兜底、向量/混合/rerank 三条路径。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_ai.rag.retrieve import retriever as rt


def _kb(**overrides):
    base = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "retrieval_mode": "vector",
        "hybrid_alpha": 0.3,
        "rerank_candidate_k": 50,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _hit(chunk_id, score):
    return {"chunk_id": chunk_id, "score": score}


def test_safe_limit_rejects_non_positive():
    assert rt._safe_limit(0) == 1
    assert rt._safe_limit(-5) == 1
    assert rt._safe_limit(3) == 3


def test_hybrid_alpha_normalizes_dirty_values():
    assert rt._hybrid_alpha(_kb(hybrid_alpha=None)) == 0.5
    assert rt._hybrid_alpha(_kb(hybrid_alpha="0.7")) == pytest.approx(0.7)
    assert rt._hybrid_alpha(_kb(hybrid_alpha="oops")) == 0.5
    assert rt._hybrid_alpha(_kb(hybrid_alpha=float("nan"))) == 0.5
    assert rt._hybrid_alpha(_kb(hybrid_alpha=-3)) == 0.0
    assert rt._hybrid_alpha(_kb(hybrid_alpha=9)) == 1.0


@pytest.mark.asyncio
async def test_vector_mode_fills_score_vector_and_truncates():
    kb = _kb()
    hits = [_hit("a", 0.9), _hit("b", 0.8), _hit("c", 0.7)]
    with patch.object(rt, "search_vectors", return_value=hits) as search:
        out = await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=2, mode="default")

    assert [h["chunk_id"] for h in out] == ["a", "b"]
    assert out[0]["score_vector"] == 0.9
    search.assert_called_once()
    assert search.call_args.kwargs["limit"] == 2


@pytest.mark.asyncio
async def test_non_positive_limit_still_returns_one_hit():
    """limit<=0 不能变成 hits[:-1] 砍尾，也不应返回空。"""
    kb = _kb()
    with patch.object(rt, "search_vectors", return_value=[_hit("a", 0.5), _hit("b", 0.4)]):
        out = await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=-1, mode="default")

    assert [h["chunk_id"] for h in out] == ["a"]


@pytest.mark.asyncio
async def test_hybrid_uses_native_store_search_when_available():
    kb = _kb(retrieval_mode="hybrid")
    store = MagicMock()
    store.search_hybrid.return_value = [_hit("a", 0.5), _hit("b", 0.4)]
    with (
        patch.object(rt, "get_vector_store", return_value=store),
        patch.object(rt, "search_vectors") as search,
    ):
        out = await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=5, mode="hybrid")

    assert [h["chunk_id"] for h in out] == ["a", "b"]
    store.search_hybrid.assert_called_once()
    assert store.search_hybrid.call_args.kwargs["alpha"] == pytest.approx(0.3)
    search.assert_not_called()


@pytest.mark.asyncio
async def test_hybrid_clamps_alpha_into_unit_range():
    kb = _kb(retrieval_mode="hybrid", hybrid_alpha=5)
    store = MagicMock()
    store.search_hybrid.return_value = []
    with patch.object(rt, "get_vector_store", return_value=store):
        await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=5, mode="hybrid")

    assert store.search_hybrid.call_args.kwargs["alpha"] == 1.0


@pytest.mark.asyncio
async def test_hybrid_falls_back_to_rrf_when_store_has_no_native_hybrid():
    kb = _kb(retrieval_mode="hybrid")
    vector_hits = [_hit("a", 0.9), _hit("b", 0.8)]
    keyword_hits = [_hit("c", 0.7)]
    with (
        patch.object(rt, "get_vector_store", return_value=SimpleNamespace()),
        patch.object(rt, "search_vectors", return_value=vector_hits),
        patch.object(rt, "search_chunks_by_keyword", AsyncMock(return_value=keyword_hits)),
    ):
        out = await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=3, mode="hybrid")

    assert {h["chunk_id"] for h in out} == {"a", "b", "c"}
    assert vector_hits[0]["score_vector"] == 0.9


@pytest.mark.asyncio
async def test_hybrid_returns_vector_hits_when_keyword_empty():
    kb = _kb(retrieval_mode="hybrid")
    vector_hits = [_hit("a", 0.9)]
    with (
        patch.object(rt, "get_vector_store", return_value=SimpleNamespace()),
        patch.object(rt, "search_vectors", return_value=vector_hits),
        patch.object(rt, "search_chunks_by_keyword", AsyncMock(return_value=[])),
    ):
        out = await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=3, mode="hybrid")

    assert out == vector_hits


@pytest.mark.asyncio
async def test_hybrid_returns_keyword_hits_when_vector_empty():
    kb = _kb(retrieval_mode="hybrid")
    keyword_hits = [_hit("c", 0.7)]
    with (
        patch.object(rt, "get_vector_store", return_value=SimpleNamespace()),
        patch.object(rt, "search_vectors", return_value=[]),
        patch.object(rt, "search_chunks_by_keyword", AsyncMock(return_value=keyword_hits)),
    ):
        out = await rt.search_kb_chunks(AsyncMock(), kb=kb, query="q", query_vector=[0.1], limit=3, mode="hybrid")

    assert out == keyword_hits


@pytest.mark.asyncio
async def test_rerank_path_widens_fetch_and_delegates_truncation():
    kb = _kb(retrieval_mode="vector")
    rerank_model = SimpleNamespace(id=uuid4())
    hits = [_hit("a", 0.9)]
    with (
        patch.object(rt, "search_vectors", return_value=hits) as search,
        patch.object(rt, "apply_rerank_to_hits", return_value=hits) as rerank,
    ):
        out = await rt.search_kb_chunks(
            AsyncMock(),
            kb=kb,
            query="q",
            query_vector=[0.1],
            limit=4,
            mode="vector",
            rerank_model=rerank_model,
        )

    assert out == hits
    assert search.call_args.kwargs["limit"] == 12  # 3 倍候选
    assert rerank.call_args.kwargs["top_n"] == 4


@pytest.mark.asyncio
async def test_rerank_candidate_k_caps_fetch_limit():
    kb = _kb(retrieval_mode="vector", rerank_candidate_k=5)
    rerank_model = SimpleNamespace(id=uuid4())
    with (
        patch.object(rt, "search_vectors", return_value=[]) as search,
        patch.object(rt, "apply_rerank_to_hits", return_value=[]),
    ):
        await rt.search_kb_chunks(
            AsyncMock(),
            kb=kb,
            query="q",
            query_vector=[0.1],
            limit=4,
            mode="vector",
            rerank_model=rerank_model,
        )

    assert search.call_args.kwargs["limit"] == 5


def test_resolve_mode_handles_missing_and_uppercase_kb_config():
    assert rt.resolve_retrieval_mode(SimpleNamespace(retrieval_mode=None), None) == "vector"
    assert rt.resolve_retrieval_mode(SimpleNamespace(retrieval_mode="HYBRID"), "default") == "hybrid"
    assert rt.resolve_retrieval_mode(SimpleNamespace(retrieval_mode="hybrid"), "bogus") == "hybrid"
