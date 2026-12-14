"""多 KB 异步检索：合并排序、单 KB 失败隔离、审计日志容错。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_ai.rag.retrieve import multi_kb as mk


def _kb(**overrides):
    base = {"id": uuid4(), "tenant_id": uuid4(), "retrieval_mode": "vector", "rerank_model_config_id": None}
    base.update(overrides)
    return SimpleNamespace(**base)


async def _embed(db, tenant_id, kb, query):
    return [0.1, 0.2]


@pytest.mark.asyncio
async def test_no_kbs_returns_empty():
    assert await mk.search_multi_kb_async("q", kbs=[], db=AsyncMock(), tenant_id=uuid4(), embed_query=_embed) == []


@pytest.mark.asyncio
async def test_merges_hits_across_kbs_and_truncates_to_top_k():
    kb1, kb2 = _kb(), _kb()
    hits_by_kb = {
        kb1.id: [{"chunk_id": "a", "score": 0.4}, {"chunk_id": "b", "score": 0.9}],
        kb2.id: [{"chunk_id": "c", "score": 0.6}],
    }

    async def fake_search(db, *, kb, **kwargs):
        return hits_by_kb[kb.id]

    with patch.object(mk, "search_kb_chunks", side_effect=fake_search):
        out = await mk.search_multi_kb_async("q", kbs=[kb1, kb2], db=AsyncMock(), tenant_id=uuid4(), top_k=2, embed_query=_embed)

    assert [h["chunk_id"] for h in out] == ["b", "c"]


@pytest.mark.asyncio
async def test_partial_kb_failure_is_skipped():
    """单个 KB 的 embedding 模型被禁用时，其他 KB 仍应命中。"""
    kb_bad, kb_good = _kb(), _kb()

    async def embed(db, tenant_id, kb, query):
        if kb is kb_bad:
            raise RuntimeError("embedding model disabled")
        return [0.1]

    async def fake_search(db, *, kb, **kwargs):
        return [{"chunk_id": "good", "score": 0.5}]

    with patch.object(mk, "search_kb_chunks", side_effect=fake_search):
        out = await mk.search_multi_kb_async("q", kbs=[kb_bad, kb_good], db=AsyncMock(), tenant_id=uuid4(), embed_query=embed)

    assert [h["chunk_id"] for h in out] == ["good"]


@pytest.mark.asyncio
async def test_all_kbs_failing_reraises_first_error():
    kb1, kb2 = _kb(), _kb()

    async def embed(db, tenant_id, kb, query):
        raise RuntimeError(f"boom-{kb.id}")

    with pytest.raises(RuntimeError, match="boom-"):
        await mk.search_multi_kb_async("q", kbs=[kb1, kb2], db=AsyncMock(), tenant_id=uuid4(), embed_query=embed)


@pytest.mark.asyncio
async def test_hit_with_none_or_bad_score_sorts_last():
    """脏 score（None / 非数值）不能参与比较砸出 TypeError。"""
    kb = _kb()

    async def fake_search(db, *, kb, **kwargs):
        return [
            {"chunk_id": "none", "score": None},
            {"chunk_id": "bad", "score": "high"},
            {"chunk_id": "ok", "score": 0.1},
        ]

    with patch.object(mk, "search_kb_chunks", side_effect=fake_search):
        out = await mk.search_multi_kb_async("q", kbs=[kb], db=AsyncMock(), tenant_id=uuid4(), embed_query=_embed)

    assert out[0]["chunk_id"] == "ok"


@pytest.mark.asyncio
async def test_non_positive_top_k_returns_one_hit():
    kb = _kb()

    async def fake_search(db, *, kb, **kwargs):
        return [{"chunk_id": "a", "score": 0.9}, {"chunk_id": "b", "score": 0.8}]

    with patch.object(mk, "search_kb_chunks", side_effect=fake_search):
        out = await mk.search_multi_kb_async("q", kbs=[kb], db=AsyncMock(), tenant_id=uuid4(), top_k=0, embed_query=_embed)

    assert [h["chunk_id"] for h in out] == ["a"]


@pytest.mark.asyncio
async def test_log_hook_receives_mode_rerank_and_actor():
    kb = _kb(retrieval_mode="hybrid", rerank_model_config_id=uuid4())
    db = AsyncMock()
    log = AsyncMock()
    actor_id, agent_id, tenant_id = uuid4(), uuid4(), uuid4()

    async def embed(db_, tenant_id_, kb_, query):
        return [0.1]

    async def resolve_rerank(db_, kb_, tenant_id_):
        return SimpleNamespace(id=uuid4())

    with patch.object(mk, "search_kb_chunks", AsyncMock(return_value=[{"chunk_id": "a", "score": 0.9}])):
        out = await mk.search_multi_kb_async(
            "q",
            kbs=[kb],
            db=db,
            tenant_id=tenant_id,
            mode="hybrid",
            embed_query=embed,
            resolve_rerank=resolve_rerank,
            on_complete=log,
            source="flow",
            actor_user_id=actor_id,
            agent_id=agent_id,
        )

    assert len(out) == 1
    _, payload = log.await_args.args
    assert payload["retrieval_mode"] == "hybrid+rerank"
    assert payload["hit_count"] == 1
    assert payload["source"] == "flow"
    assert payload["actor_user_id"] == actor_id
    assert payload["agent_id"] == agent_id
    assert payload["tenant_id"] == tenant_id


@pytest.mark.asyncio
async def test_log_hook_failure_does_not_break_retrieval():
    """审计表异常不应让整次 RAG 检索 500。"""
    kb = _kb()
    log = AsyncMock(side_effect=RuntimeError("kb_search_logs insert failed"))

    with patch.object(mk, "search_kb_chunks", AsyncMock(return_value=[{"chunk_id": "a", "score": 0.9}])):
        out = await mk.search_multi_kb_async("q", kbs=[kb], db=AsyncMock(), tenant_id=uuid4(), embed_query=_embed, on_complete=log)

    assert [h["chunk_id"] for h in out] == ["a"]
    log.assert_awaited_once()


@pytest.mark.asyncio
async def test_rerank_resolution_skipped_without_model_or_hook():
    kb = _kb(retrieval_mode="vector")
    resolve = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    with patch.object(mk, "search_kb_chunks", AsyncMock(return_value=[])):
        # 未配置 rerank_model_config_id：不解析
        await mk.search_multi_kb_async("q", kbs=[kb], db=AsyncMock(), tenant_id=uuid4(), embed_query=_embed, resolve_rerank=resolve)
    resolve.assert_not_awaited()

    kb2 = _kb(rerank_model_config_id=uuid4())
    with patch.object(mk, "search_kb_chunks", AsyncMock(return_value=[])):
        # 未注入 hook：不解析
        await mk.search_multi_kb_async("q", kbs=[kb2], db=AsyncMock(), tenant_id=uuid4(), embed_query=_embed)
    resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_log_mode_defaults_to_vector_without_hybrid():
    kb = _kb(retrieval_mode="vector")
    log = AsyncMock()
    with patch.object(mk, "search_kb_chunks", AsyncMock(return_value=[])):
        await mk.search_multi_kb_async("q", kbs=[kb], db=AsyncMock(), tenant_id=uuid4(), embed_query=_embed, on_complete=log)

    _, payload = log.await_args.args
    assert payload["retrieval_mode"] == "vector"
    assert payload["hit_count"] == 0
