"""
LangGraph 运行入口（Agent RAG，L2）。
状态图定义见 ``rag.graph.rag_qa``；多轮状态后端见 ``miles_integrations.langgraph.checkpointer``。

RAG 图
------
``build_rag_qa_graph``：retrieve → grade → generate | retry | fallback。
编译实例由 ``rag.graph.compiled.get_compiled_rag_graph()`` 提供，多轮状态后端见 ``integrations.langgraph.checkpointer``。

``should_use_langgraph_rag`` 关闭条件（``agent.config``）
-------------------------------------------------------
- 无绑定 KB
- ``runtime_mode`` 为 ``legacy`` / ``autonomous``
- ``use_langgraph_rag: false``

否则默认走 LangGraph；线性路径见 ``rag.generate.generate_rag_answer``。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from miles_ai.rag.graph.compiled import get_compiled_rag_graph
from miles_ai.rag.retrieve.bindings import KbRetrievalBindings
from miles_common.schemas.media import MediaRefIn
from miles_common.values import as_config, as_float, as_int, cfg_bool
from miles_core.models.agent import Agent
from miles_core.models.agent.constants import AgentRuntimeMode
from miles_core.models.media.reader import MediaReader
from miles_core.models.model import ModelConfig
from miles_integrations.langchain.chat_models import OnDelta
from miles_integrations.langgraph.checkpointer import checkpoint_backend
from miles_integrations.litellm.usage_sink import UsageSink

#: 重试次数的业务上限：每次重试都重新 embedding + 检索，写错一个数字
#: （``rag_max_retries: 100``）会让单次对话打上几十次厂商调用。
MAX_RAG_RETRIES = 5


def should_use_langgraph_rag(agent: Agent, *, kb_ids: list[str]) -> bool:
    """有 KB 且未显式关闭时默认 True（LangGraph 带相关性评分与重试）。"""
    if not kb_ids:
        return False
    cfg = as_config(agent.config)
    # 手写 JSON 里常见 ``"Legacy"`` / 尾随空格；大小写不归一就会静默走错引擎。
    runtime_mode = str(cfg.get("runtime_mode") or "").strip().lower()
    if runtime_mode in (AgentRuntimeMode.LEGACY.value, AgentRuntimeMode.AUTONOMOUS.value):
        return False
    # ``"use_langgraph_rag": "false"`` 是字符串，``is False`` 判定不到；
    # 反过来 ``bool("false")`` 又恒为真。统一走 as_bool 的假值表。
    return cfg_bool(cfg, "use_langgraph_rag", True)


def build_rag_thread_id(
    *,
    tenant_id: UUID,
    agent_id: UUID,
    conversation_id: str | None = None,
) -> str:
    """LangGraph checkpointer 线程 id，隔离租户/智能体/会话。"""
    suffix = (conversation_id or "default").strip()[:128] or "default"
    return f"{tenant_id}:{agent_id}:{suffix}"


async def run_rag_workflow(
    *,
    model: ModelConfig,
    system_prompt: str,
    query: str,
    prompt_query: str | None = None,
    kb_ids: list[str],
    tenant_id: UUID,
    agent_id: UUID,
    top_k: int = 5,
    temperature: float = 0.7,
    thread_id: str | None = None,
    conversation_id: str | None = None,
    agent_config: dict | None = None,
    media: list[MediaRefIn] | None = None,
    on_delta: OnDelta | None = None,
    usage_sink: UsageSink | None = None,
    bindings: KbRetrievalBindings | None = None,
    media_reader: MediaReader | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """执行 RAG LangGraph，返回 (answer, hits, steps)。

    ``model`` 由调用方 resolve（装配点语义，见 ``resolve_invoke_model``），
    直接写入 ``configurable.model`` 供各节点 ``_cfg_model`` 读取；
    ``usage_sink`` 同写入 configurable，由 generate/fallback 透传给 ``ainvoke_chat``；
    ``bindings``（KB 检索绑定）同写入 configurable，由 retrieve 节点透传 ``retrieve_hits``；
    ``media_reader``（L1 注入的媒体读取器）写入 configurable，由 generate/fallback
    节点读取以解析附图。
    ``thread_id`` 写入 checkpointer。
    """
    graph = get_compiled_rag_graph()
    cfg = as_config(agent_config)
    tid = thread_id or build_rag_thread_id(
        tenant_id=tenant_id,
        agent_id=agent_id,
        conversation_id=conversation_id,
    )
    initial: dict[str, Any] = {
        "query": query,
        "prompt_query": (prompt_query or query).strip(),
        "system_prompt": system_prompt,
        "kb_ids": kb_ids,
        "tenant_id": str(tenant_id),
        "top_k": as_int(top_k, 5, minimum=1, maximum=50),
        "temperature": as_float(temperature, 0.7, minimum=0.0, maximum=2.0),
        # ``agent.config`` 是用户可编辑 JSON：``"abc"`` / ``"false"`` / ``null`` 都要
        # 收敛（``bool("false")`` 为真会让 LLM 评分被意外开启，``int("abc")`` 直接 500）。
        "max_retries": as_int(cfg.get("rag_max_retries"), 1, minimum=0, maximum=MAX_RAG_RETRIES),
        "retry_count": 0,
        "relevance_threshold": as_float(cfg.get("relevance_threshold"), 0.35, minimum=0.0, maximum=1.0),
        "use_llm_grade": cfg_bool(cfg, "use_llm_grade", False),
        "media": [m.model_dump(mode="json") for m in (media or [])],
        "agent_id": str(agent_id),
        "hits": [],
        "steps": [
            {
                "type": "graph_start",
                "engine": "langgraph",
                "checkpointer": checkpoint_backend(),
                "thread_id": tid,
            }
        ],
    }
    run_config = {
        "configurable": {
            "thread_id": tid,
            "model": model,
            "on_delta": on_delta,
            "usage_sink": usage_sink,
            "kb_retrieval": bindings,
            "media_reader": media_reader,
        }
    }
    final = await graph.ainvoke(initial, run_config)
    return (
        final.get("answer") or "",
        final.get("hits") or [],
        final.get("steps") or [],
    )
