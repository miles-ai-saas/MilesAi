"""KB 检索绑定载体（L2，不依赖 tenant 域）。

供 L1 kb 域 ``tenant.kb.services.embeddings`` 构造，注入 ``rag.retrieve.multi_kb``
与 ``rag.graph.runner``；类型别名直接复用 multi_kb 的回调签名。
"""

from __future__ import annotations

from dataclasses import dataclass

from miles_ai.rag.retrieve.multi_kb import (
    EmbedQueryAsync,
    ResolveRerankAsync,
)


@dataclass(frozen=True)
class KbRetrievalBindings:
    """KB 检索能力载体：embed/rerank 回调。

    由 L1 装配并注入，L3/L2 只调用回调、不感知租户细节。
    """

    embed_query: EmbedQueryAsync
    resolve_rerank: ResolveRerankAsync | None = None
