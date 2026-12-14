"""``miles_ai.rag.graph`` 的延迟导出必须与 ``__all__`` 对齐。

包用 ``__getattr__`` 延迟导入，避免导入期拉起 checkpointer / rag_qa。代价是
``__all__`` 里写错名字、或新增导出忘了补分支时，**只有在首次访问时才报
AttributeError**（调用方拿到的是莫名其妙的「无此属性」，而不是导入期就暴露的拼写错误）。
"""

from typing import Any

import pytest

import miles_ai.rag.graph as rag_graph
from miles_ai.rag.graph.constants import GRADE_BRANCH_HANDLES, RELEVANCE_GOOD
from miles_ai.rag.graph.grading import evaluate_relevance, llm_grade_relevance, parse_llm_grade_response
from miles_ai.rag.graph.rag_qa import _cfg_model, build_rag_qa_graph, generate
from miles_ai.rag.graph.runner import build_rag_thread_id, run_rag_workflow, should_use_langgraph_rag
from miles_ai.rag.graph.state import RAGGraphState


@pytest.mark.parametrize("name", sorted(rag_graph.__all__))
def test_every_exported_name_resolves(name: str):
    assert getattr(rag_graph, name) is not None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("RELEVANCE_GOOD", RELEVANCE_GOOD),
        ("GRADE_BRANCH_HANDLES", GRADE_BRANCH_HANDLES),
        ("RAGGraphState", RAGGraphState),
        ("evaluate_relevance", evaluate_relevance),
        ("llm_grade_relevance", llm_grade_relevance),
        ("parse_llm_grade_response", parse_llm_grade_response),
        ("build_rag_qa_graph", build_rag_qa_graph),
        ("run_rag_workflow", run_rag_workflow),
        ("should_use_langgraph_rag", should_use_langgraph_rag),
        ("build_rag_thread_id", build_rag_thread_id),
    ],
)
def test_lazy_exports_point_at_real_objects(name: str, expected: Any):
    assert getattr(rag_graph, name) is expected


def test_unknown_attribute_raises_attribute_error():
    with pytest.raises(AttributeError):
        _ = rag_graph.not_a_real_export


def test_score_grade_private_reexport():
    """``_score_grade`` 虽非 ``__all__`` 成员，仍按调用方约定可延迟取到。"""
    assert callable(rag_graph._score_grade)  # noqa: SLF001 - 显式验证延迟导出分支


# ---------------------------------------------------------------- 缺少模型配置


def test_cfg_model_requires_configurable():
    with pytest.raises(ValueError, match="configurable"):
        _cfg_model(None)
    with pytest.raises(ValueError, match="configurable"):
        _cfg_model({})


def test_cfg_model_requires_model():
    with pytest.raises(ValueError, match="model"):
        _cfg_model({"configurable": {}})
    with pytest.raises(ValueError, match="model"):
        _cfg_model({"configurable": {"model": None}})


@pytest.mark.asyncio
async def test_generate_node_without_model_config_raises_actionably():
    """未装配模型是 L1 接线错误：报清晰 ValueError，而不是后续 AttributeError。"""
    with pytest.raises(ValueError, match="model"):
        await generate({"system_prompt": "p", "query": "q"}, {})  # type: ignore[arg-type]
