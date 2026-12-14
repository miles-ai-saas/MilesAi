"""
RAG 问答 LangGraph（Agent 默认 RAG 引擎）。

节点流
------
START → retrieve（``retrieve_hits`` 多 KB；仅用 ``query`` 文本，不用附图）
     → grade_documents（分数阈值或 LLM 评判 good/poor/none）
     → route_after_grade
         - good → generate（``build_rag_prompt`` / ``generate_rag_answer``，可带 media）
         - poor → prepare_retry（top_k×2，≤20）→ retrieve
         - none / 重试耗尽 → fallback（低相关或无命中话术）

``query`` 用于检索；``prompt_query`` 写入生成 prompt（Agent 附图场景可与 query 不同）。
有附图（``state.media``）但 configurable 缺 ``media_reader`` 时显式报错，避免静默丢图。

状态字段见 ``rag.graph.state.RAGGraphState``；
``agent.config`` 可设 ``rag_max_retries``、``relevance_threshold``、``use_llm_grade``。
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from miles_ai.rag.generate import build_rag_prompt, format_hits_context, generate_rag_answer, retrieve_hits
from miles_ai.rag.graph.constants import RELEVANCE_NONE, RELEVANCE_POOR
from miles_ai.rag.graph.grading import _score_grade, llm_grade_relevance
from miles_ai.rag.graph.state import RAGGraphState
from miles_common.values import as_float, as_int
from miles_core.infra.db import AsyncSessionLocal
from miles_core.models.model import ModelConfig
from miles_integrations.chat.multimodal import media_refs_from_items


def _top_score(hits: list[Any]) -> float:
    """命中最高分；``score`` 为 ``None``/字符串/非 dict 时按 0 处理。

    向量库 payload 与上游节点输出都不保证 score 是数字，``max()`` 直接比较
    ``None`` 或 ``str`` 会抛 TypeError，一条脏命中就把整次 RAG 打成 500。
    """
    best = 0.0
    for hit in hits:
        if isinstance(hit, dict):
            best = max(best, as_float(hit.get("score"), 0.0))
    return best


def _cfg_model(config: RunnableConfig | None) -> ModelConfig:
    """从 RunnableConfig.configurable 取已 resolve 的 ModelConfig。"""
    if not config or "configurable" not in config:
        raise ValueError("LangGraph 缺少 configurable.model")
    model = config["configurable"].get("model")  # type: ignore[union-attr]
    if not model:
        raise ValueError("LangGraph 缺少 model 配置")
    return model


def _cfg_on_delta(config: RunnableConfig | None) -> Any:
    """从 RunnableConfig.configurable 取 on_delta（可为 None）。"""
    return (config.get("configurable") or {}).get("on_delta") if config else None


def _cfg_usage_sink(config: RunnableConfig | None) -> Any:
    """从 RunnableConfig.configurable 取 usage_sink（可为 None）。"""
    return (config.get("configurable") or {}).get("usage_sink") if config else None


def _cfg_media_reader(config: RunnableConfig | None) -> Any:
    """从 RunnableConfig.configurable 取 media_reader（可为 None）。"""
    return (config.get("configurable") or {}).get("media_reader") if config else None


async def retrieve(state: RAGGraphState, config: RunnableConfig) -> dict[str, Any]:
    """节点：多 KB retrieve_hits，写入 hits 与 steps（仅用文本 query，不用附图）。"""
    tenant_id = UUID(str(state.get("tenant_id") or ""))
    search_q = str(state.get("query") or "").strip()
    kb_retrieval = (config.get("configurable") or {}).get("kb_retrieval") if config else None
    top_k = as_int(state.get("top_k"), 5, minimum=1, maximum=50)
    async with AsyncSessionLocal() as db:
        hits = await retrieve_hits(
            search_q,
            tenant_id=tenant_id,
            kb_ids=list(state.get("kb_ids") or []),
            db=db,
            top_k=top_k,
            bindings=kb_retrieval,
        )
    return {
        "hits": hits,
        "steps": [
            {
                "type": "retrieve",
                "node": "retrieve",
                "retry_count": state.get("retry_count", 0),
                "hit_count": len(hits),
                "top_score": _top_score(hits),
            }
        ],
    }


async def grade_documents(state: RAGGraphState, config: RunnableConfig) -> dict[str, Any]:
    """节点：按分数或 LLM 评判检索相关性（good/poor/none）。"""
    hits = state.get("hits") or []
    # 阈值来自 ``agent.config.relevance_threshold``（用户可编辑 JSON），
    # 直接 float() 遇到 "高"/None 会让整次对话 500。
    threshold = as_float(state.get("relevance_threshold"), 0.35, minimum=0.0, maximum=1.0)
    relevance, top_score = _score_grade(hits, threshold)
    grade_method = "score"
    reason = ""

    if state.get("use_llm_grade") and hits:
        try:
            model = _cfg_model(config)
            llm_rel, reason = await llm_grade_relevance(
                model,
                query=str(state.get("query") or ""),
                hits=hits,
            )
            if llm_rel:
                relevance = llm_rel
                grade_method = "llm"
        except Exception as exc:
            grade_method = "score_fallback"
            reason = str(exc)[:200]

    return {
        "relevance": relevance,
        "steps": [
            {
                "type": "grade",
                "node": "grade_documents",
                "relevance": relevance,
                "top_score": top_score,
                "threshold": threshold,
                "grade_method": grade_method,
                "reason": reason[:300] if reason else None,
            }
        ],
    }


def route_after_grade(state: RAGGraphState) -> Literal["generate", "retry", "fallback"]:
    """poor 且未超重试次数 → 扩大 top_k 再检索；none → 无依据兜底话术。"""
    relevance = state.get("relevance", RELEVANCE_NONE)
    retry_count = as_int(state.get("retry_count"), 0, minimum=0)
    max_retries = as_int(state.get("max_retries"), 1, minimum=0)

    if relevance == RELEVANCE_NONE:
        return "fallback"
    if relevance == RELEVANCE_POOR:
        if retry_count < max_retries:
            return "retry"
        return "fallback"
    return "generate"


async def prepare_retry(state: RAGGraphState) -> dict[str, Any]:
    """节点：扩大 top_k 后回到 retrieve 重试。"""
    new_retry = as_int(state.get("retry_count"), 0, minimum=0) + 1
    new_top_k = min(as_int(state.get("top_k"), 5, minimum=1, maximum=20) * 2, 20)
    return {
        "retry_count": new_retry,
        "top_k": new_top_k,
        "steps": [
            {
                "type": "retry",
                "node": "prepare_retry",
                "retry_count": new_retry,
                "top_k": new_top_k,
            }
        ],
    }


def _prompt_user_query(state: RAGGraphState) -> str:
    """生成阶段用户问题：优先 prompt_query，否则 query。"""
    return (state.get("prompt_query") or state.get("query") or "").strip()


async def generate(state: RAGGraphState, config: RunnableConfig) -> dict[str, Any]:
    """节点：有相关命中时正常 RAG 生成答案（生成阶段可带附图）。"""
    model = _cfg_model(config)
    hits = state.get("hits") or []
    user_q = _prompt_user_query(state)
    prompt = build_rag_prompt(system_prompt=str(state.get("system_prompt") or ""), query=user_q, hits=hits)
    media_refs = media_refs_from_items(state.get("media"))
    answer = await generate_rag_answer(
        model=model,
        prompt=prompt,
        media=media_refs or None,
        media_reader=_cfg_media_reader(config),
        temperature=as_float(state.get("temperature"), 0.7, minimum=0.0, maximum=2.0),
        on_delta=_cfg_on_delta(config),
        usage_sink=_cfg_usage_sink(config),
    )
    return {
        "answer": answer,
        "steps": [
            {
                "type": "generate",
                "node": "generate",
                "hit_count": len(hits),
                "answer_preview": answer[:300],
            }
        ],
    }


async def fallback(state: RAGGraphState, config: RunnableConfig) -> dict[str, Any]:
    """节点：无命中或相关性差时的保守回答话术（生成阶段可带附图）。"""
    model = _cfg_model(config)
    hits = state.get("hits") or []
    system_prompt = state.get("system_prompt") or ""
    if hits:
        context = format_hits_context(hits)
        prompt = f"{system_prompt}\n\n检索到的内容相关性较低，请谨慎回答并说明依据有限。\n\n参考片段：\n{context}\n\n用户问题：{_prompt_user_query(state)}"
    else:
        prompt = (
            f"{system_prompt}\n\n"
            f"知识库中未检索到与问题直接相关的内容。请基于通用知识简要回答，"
            f"并明确说明未命中企业知识库。\n\n用户问题：{_prompt_user_query(state)}"
        )
    media_refs = media_refs_from_items(state.get("media"))
    answer = await generate_rag_answer(
        model=model,
        prompt=prompt,
        media=media_refs or None,
        media_reader=_cfg_media_reader(config),
        temperature=as_float(state.get("temperature"), 0.7, minimum=0.0, maximum=2.0),
        on_delta=_cfg_on_delta(config),
        usage_sink=_cfg_usage_sink(config),
    )
    return {
        "answer": answer,
        "steps": [
            {
                "type": "fallback",
                "node": "fallback",
                "hit_count": len(hits),
                "relevance": state.get("relevance"),
            }
        ],
    }


def build_rag_qa_graph():
    """编译前 StateGraph：retrieve → grade → generate|retry|fallback（不含 checkpointer）。"""
    graph = StateGraph(RAGGraphState)
    graph.add_node("retrieve", retrieve)
    graph.add_node("grade_documents", grade_documents)
    graph.add_node("prepare_retry", prepare_retry)
    graph.add_node("generate", generate)
    graph.add_node("fallback", fallback)

    graph.add_edge(START, "retrieve")
    graph.add_edge("retrieve", "grade_documents")
    graph.add_conditional_edges(
        "grade_documents",
        route_after_grade,
        {
            "generate": "generate",
            "retry": "prepare_retry",
            "fallback": "fallback",
        },
    )
    graph.add_edge("prepare_retry", "retrieve")
    graph.add_edge("generate", END)
    graph.add_edge("fallback", END)
    return graph
