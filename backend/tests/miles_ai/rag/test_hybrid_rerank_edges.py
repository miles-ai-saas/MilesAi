"""RRF 融合、rerank 精排与 retrieve 包的延迟导出。"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from miles_ai.rag import retrieve as retrieve_pkg
from miles_ai.rag.retrieve.hybrid import rrf_fuse
from miles_ai.rag.retrieve.rerank import DEFAULT_CANDIDATE_K, apply_rerank_to_hits, compute_rerank_fetch_limit


def _rerank_model():
    model = MagicMock()
    model.id = uuid4()
    return model


# ---------------- RRF 边界 ----------------


def test_rrf_empty_input():
    assert rrf_fuse([]) == []


def test_rrf_single_list_is_sliced():
    hits = [{"chunk_id": "a", "score": 0.5}, {"chunk_id": "b", "score": 0.4}]
    assert [h["chunk_id"] for h in rrf_fuse([hits], limit=1)] == ["a"]


def test_rrf_skips_hits_without_chunk_id_and_keeps_source_scores():
    ranked = [
        [{"chunk_id": None, "score": 0.9}, {"chunk_id": "a", "score": 0.8}],
        [{"score": 0.7}, {"chunk_id": "a", "score": 0.95}],
    ]
    out = rrf_fuse(ranked, limit=5)

    assert len(out) == 1
    assert out[0]["chunk_id"] == "a"
    assert out[0]["score_vector"] == 0.8
    assert out[0]["score_keyword"] == 0.95
    assert out[0]["score"] == pytest.approx(1 / 62 + 1 / 62)


def test_rrf_higher_rank_wins_on_equal_lists():
    out = rrf_fuse(
        [[{"chunk_id": "a", "score": 1.0}], [{"chunk_id": "b", "score": 1.0}]],
        limit=2,
    )
    # 同分按插入顺序稳定
    assert [h["chunk_id"] for h in out] == ["a", "b"]


# ---------------- rerank ----------------


def test_compute_fetch_limit_default_pool_when_candidate_k_missing():
    assert compute_rerank_fetch_limit(100, rerank_model=_rerank_model()) == DEFAULT_CANDIDATE_K
    assert compute_rerank_fetch_limit(10, rerank_model=_rerank_model(), candidate_k=0) == 30


def test_apply_rerank_empty_hits_or_non_positive_top_n():
    assert apply_rerank_to_hits([], query="q", rerank_model=_rerank_model(), top_n=3) == []
    hits = [{"chunk_id": "a", "content": "x"}]
    assert apply_rerank_to_hits(hits, query="q", rerank_model=_rerank_model(), top_n=0) == []


def test_apply_rerank_falls_back_when_all_documents_empty():
    hits = [{"chunk_id": "a", "content": None}, {"chunk_id": "b"}]
    with patch("miles_ai.rag.retrieve.rerank.rerank_documents_for_model") as call:
        out = apply_rerank_to_hits(hits, query="q", rerank_model=_rerank_model(), top_n=1)

    assert out == hits[:1]
    call.assert_not_called()


def test_apply_rerank_skips_invalid_index_and_string_scores():
    hits = [
        {"chunk_id": "a", "content": "doc-a", "score": 0.1},
        {"chunk_id": "b", "content": "doc-b", "score": 0.2},
    ]
    ranked = [
        {"index": True, "relevance_score": 0.99},  # bool 不是合法 index
        {"index": "1", "relevance_score": 0.99},  # 字符串 index 丢弃
        {"index": 5, "relevance_score": 0.99},  # 越界丢弃
        {"index": -1, "relevance_score": 0.99},  # 负数丢弃
        {"index": 1, "relevance_score": 0.87},
        {"index": 1, "relevance_score": 0.5},  # 重复 index 只取一次
        {"index": 0},  # 缺 relevance_score 丢弃
        {"index": 0, "relevance_score": "NaN?"},  # 分数非数值丢弃
    ]
    with patch("miles_ai.rag.retrieve.rerank.rerank_documents_for_model", return_value=ranked):
        out = apply_rerank_to_hits(hits, query="q", rerank_model=_rerank_model(), top_n=2)

    assert [h["chunk_id"] for h in out] == ["b"]
    assert out[0]["score"] == pytest.approx(0.87)
    assert out[0]["score_rerank"] == pytest.approx(0.87)


def test_apply_rerank_prefers_content_over_preview():
    hits = [{"chunk_id": "a", "content": "full", "content_preview": "prev"}]
    with patch(
        "miles_ai.rag.retrieve.rerank.rerank_documents_for_model",
        return_value=[{"index": 0, "relevance_score": 0.5}],
    ) as call:
        apply_rerank_to_hits(hits, query="q", rerank_model=_rerank_model(), top_n=1)

    assert call.call_args.kwargs["documents"] == ["full"]


def test_apply_rerank_falls_back_when_provider_raises():
    hits = [{"chunk_id": "a", "content": "doc"}]
    with patch(
        "miles_ai.rag.retrieve.rerank.rerank_documents_for_model",
        side_effect=RuntimeError("vendor down"),
    ):
        with pytest.raises(RuntimeError):
            apply_rerank_to_hits(hits, query="q", rerank_model=_rerank_model(), top_n=1)


# ---------------- 包导出 ----------------


def test_lazy_export_of_multi_kb():
    from miles_ai.rag.retrieve.multi_kb import search_multi_kb_async

    assert retrieve_pkg.__getattr__("search_multi_kb_async") is search_multi_kb_async


def test_unknown_lazy_attr_raises():
    with pytest.raises(AttributeError):
        retrieve_pkg.__getattr__("missing_thing")
