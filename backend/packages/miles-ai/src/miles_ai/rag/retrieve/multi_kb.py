"""
KB 检索实现（L2）：异步多 KB ``search_multi_kb_async``。

行为
----
- 每个 KB **独立** ``embed_query``（embedding 模型/维度可能不同，不可共用一条 query 向量）。
- 每个 KB 调用 ``search_kb_chunks``（vector/hybrid/rerank 按 KB 配置）。
- 合并所有 hit 后按 ``score`` 全局降序，截断 ``top_k``。

多 KB 部分失败（某个 KB 的 embedding 模型被禁用 / 向量后端对该 KB 报错）时跳过该
KB 并记 warning，其余 KB 照常返回；**全部** KB 失败则抛出首个异常，不把配置错误
伪装成「无命中」。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from miles_ai.rag.retrieve.retriever import (
    resolve_retrieval_mode,
    search_kb_chunks,
)
from miles_core.models.kb import KnowledgeBase
from miles_core.models.model import ModelConfig

logger = logging.getLogger(__name__)

SearchLogHook = Callable[
    [AsyncSession, dict[str, Any]],
    Awaitable[None],
]

EmbedQueryAsync = Callable[
    [AsyncSession, UUID, KnowledgeBase, str],
    Awaitable[list[float]],
]
ResolveRerankAsync = Callable[
    [AsyncSession, KnowledgeBase, UUID],
    Awaitable[ModelConfig | None],
]


def _hit_score(hit: dict[str, Any]) -> float:
    """合并排序用分数：缺失/非数值一律按 0（避免 None 参与比较抛 TypeError）。"""
    try:
        return float(hit.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


async def search_multi_kb_async(
    query: str,
    *,
    kbs: list[KnowledgeBase],
    db: AsyncSession,
    tenant_id: UUID,
    top_k: int = 5,
    mode: str = "default",
    embed_query: EmbedQueryAsync,
    resolve_rerank: ResolveRerankAsync | None = None,
    on_complete: SearchLogHook | None = None,
    source: str = "agent",
    actor_user_id: UUID | None = None,
    agent_id: UUID | None = None,
) -> list[dict[str, Any]]:
    """异步多 KB 检索；可选 on_complete 写审计日志。"""
    if not kbs:
        return []
    top_k = top_k if isinstance(top_k, int) and top_k > 0 else 1
    started = time.perf_counter()
    all_hits: list[dict[str, Any]] = []
    modes_used: list[str] = []
    rerank_used = False
    first_error: Exception | None = None
    succeeded = 0
    for kb in kbs:
        try:
            vector = await embed_query(db, tenant_id, kb, query)
            modes_used.append(resolve_retrieval_mode(kb, mode))
            rerank_model = None
            if resolve_rerank is not None and kb.rerank_model_config_id:
                rerank_model = await resolve_rerank(db, kb, tenant_id)
                rerank_used = rerank_used or rerank_model is not None
            hits = await search_kb_chunks(
                db,
                kb=kb,
                query=query,
                query_vector=vector,
                limit=top_k,
                mode=mode,
                rerank_model=rerank_model,
            )
        except Exception as exc:  # noqa: BLE001 - 单 KB 失败隔离，见模块 docstring
            first_error = first_error or exc
            logger.warning("KB %s 检索失败，已跳过：%s", getattr(kb, "id", None), exc, exc_info=True)
            continue
        succeeded += 1
        all_hits.extend(hits)
    if succeeded == 0 and first_error is not None:
        raise first_error

    all_hits.sort(key=_hit_score, reverse=True)
    result = all_hits[:top_k]
    if on_complete is not None:
        latency_ms = int((time.perf_counter() - started) * 1000)
        log_mode = "hybrid" if "hybrid" in modes_used else "vector"
        if rerank_used:
            log_mode = f"{log_mode}+rerank"
        try:
            await on_complete(
                db,
                {
                    "tenant_id": tenant_id,
                    "kbs": kbs,
                    "query": query,
                    "top_k": top_k,
                    "hit_count": len(result),
                    "latency_ms": latency_ms,
                    "retrieval_mode": log_mode,
                    "source": source,
                    "actor_user_id": actor_user_id,
                    "agent_id": agent_id,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 审计写入失败不应让检索 500
            logger.warning("KB 检索日志写入失败：%s", exc, exc_info=True)
    return result
