"""``rag.generate.answer.retrieve_hits``：检索阶段的绑定装配。

``retrieve_hits`` 不写审计、不持有连接，只做「加载 KB → 交给 multi_kb 检索」。
绑定（embed/rerank 回调）必须由 L1 注入：缺了直接拒，而不是悄悄退化成
「无向量/无重排」的检索 —— 那种退化只会表现为「结果质量变差」，没人会去查。
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_ai.rag.generate.answer import retrieve_hits
from miles_ai.rag.retrieve.bindings import KbRetrievalBindings


@pytest.mark.asyncio
async def test_missing_bindings_is_explicit_error():
    db = AsyncMock()
    with (
        patch("miles_ai.rag.generate.answer.load_kbs_for_tenant", new=AsyncMock(return_value=[MagicMock()])),
        patch("miles_ai.rag.generate.answer.search_multi_kb_async", new_callable=AsyncMock) as mock_search,
        pytest.raises(ValueError, match="bindings"),
    ):
        await retrieve_hits(
            "问题",
            tenant_id=uuid4(),
            kb_ids=[str(uuid4())],
            db=db,
            bindings=None,
        )

    mock_search.assert_not_awaited()


@pytest.mark.asyncio
async def test_bindings_callbacks_are_unpacked_not_forwarded():
    """回归：曾把整个 ``bindings`` 透传给 ``search_multi_kb_async``，调用时 TypeError。"""
    kbs = [MagicMock()]
    bindings = KbRetrievalBindings(
        embed_query=AsyncMock(return_value=[0.1]),
        resolve_rerank=MagicMock(return_value=None),
    )
    db = AsyncMock()
    tenant_id = uuid4()

    with (
        patch("miles_ai.rag.generate.answer.load_kbs_for_tenant", new=AsyncMock(return_value=kbs)) as mock_load,
        patch(
            "miles_ai.rag.generate.answer.search_multi_kb_async",
            new_callable=AsyncMock,
            return_value=[{"chunk_id": "c1"}],
        ) as mock_search,
    ):
        hits = await retrieve_hits(
            "问题",
            tenant_id=tenant_id,
            kb_ids=["kb-1"],
            db=db,
            top_k=7,
            mode="hybrid",
            bindings=bindings,
        )

    assert hits == [{"chunk_id": "c1"}]
    mock_load.assert_awaited_once_with(db, tenant_id, ["kb-1"])
    kwargs = mock_search.await_args.kwargs
    assert kwargs["top_k"] == 7
    assert kwargs["mode"] == "hybrid"
    assert kwargs["embed_query"] is bindings.embed_query
    assert kwargs["resolve_rerank"] is bindings.resolve_rerank
    assert "bindings" not in kwargs
