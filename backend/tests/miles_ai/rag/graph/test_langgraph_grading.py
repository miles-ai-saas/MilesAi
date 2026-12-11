"""LLM 评分解析。"""

from unittest.mock import AsyncMock, patch

import pytest

from miles_ai.rag.graph.constants import RELEVANCE_GOOD, RELEVANCE_NONE, RELEVANCE_POOR
from miles_ai.rag.graph.grading import parse_llm_grade_response


def test_parse_partial_json():
    rel, reason = parse_llm_grade_response('说明如下 {"relevance":"poor","reason":"偏题"} 结束')
    assert rel == RELEVANCE_POOR
    assert "偏题" in reason


# ---------------------------------------------------------------- 脏 payload 与 LLM 评分路径


def test_score_grade_tolerates_dirty_hits():
    """回归：``score`` 为 None/字符串/非 dict 命中时，``max()`` 与比较曾抛 TypeError。"""
    from miles_ai.rag.graph.grading import _score_grade

    assert _score_grade([{"score": None}], 0.35) == (RELEVANCE_POOR, 0.0)
    assert _score_grade([{"score": "0.9"}], 0.35) == (RELEVANCE_GOOD, 0.9)
    assert _score_grade([{"score": "很高"}], 0.35) == (RELEVANCE_POOR, 0.0)
    assert _score_grade([{"score": True}], 0.35) == (RELEVANCE_POOR, 0.0)
    assert _score_grade([{"score": 0.5}, "not-a-dict"], 0.35) == (RELEVANCE_GOOD, 0.5)
    assert _score_grade([{"score": {"nested": 1}}], 0.35) == (RELEVANCE_POOR, 0.0)


def test_parse_empty_text_returns_empty():
    assert parse_llm_grade_response("") == ("", "")
    assert parse_llm_grade_response("   ") == ("", "")


@pytest.mark.asyncio
async def test_evaluate_relevance_llm_success_marks_method():
    from miles_ai.rag.graph.grading import evaluate_relevance

    with patch(
        "miles_ai.rag.graph.grading.llm_grade_relevance",
        new_callable=AsyncMock,
        return_value=(RELEVANCE_NONE, "完全不相关"),
    ):
        out = await evaluate_relevance(
            [{"score": 0.9}],
            query="问题",
            threshold=0.35,
            use_llm_grade=True,
            model=object(),
        )
    assert out["relevance"] == RELEVANCE_NONE
    assert out["grade_method"] == "llm"


@pytest.mark.asyncio
async def test_evaluate_relevance_llm_failure_falls_back():
    from miles_ai.rag.graph.grading import evaluate_relevance

    with patch(
        "miles_ai.rag.graph.grading.llm_grade_relevance",
        new_callable=AsyncMock,
        side_effect=RuntimeError("模型超时"),
    ):
        out = await evaluate_relevance(
            [{"score": 0.9}],
            query="问题",
            use_llm_grade=True,
            model=object(),
        )
    assert out["grade_method"] == "score_fallback"
    assert "模型超时" in (out["reason"] or "")


@pytest.mark.asyncio
async def test_llm_grade_relevance_truncates_long_snippets():
    from miles_ai.rag.graph.grading import llm_grade_relevance

    with (
        patch(
            "miles_ai.rag.graph.grading.format_hits_context",
            return_value="x" * 5000,
        ),
        patch(
            "miles_ai.rag.graph.grading.ainvoke_chat",
            new_callable=AsyncMock,
            return_value="poor 偏题",
        ) as invoke,
    ):
        rel, reason = await llm_grade_relevance(object(), query="问", hits=[{"score": 0.9}])

    assert rel == RELEVANCE_POOR
    assert "偏题" in reason
    prompt = invoke.await_args.args[1][0]["content"]
    assert "已截断" in prompt


@pytest.mark.asyncio
async def test_llm_grade_relevance_defaults_when_model_says_nothing():
    from miles_ai.rag.graph.grading import llm_grade_relevance

    with patch("miles_ai.rag.graph.grading.ainvoke_chat", new_callable=AsyncMock, return_value="  "):
        rel, reason = await llm_grade_relevance(object(), query="问", hits=[])
    assert rel == RELEVANCE_POOR
    assert not reason.strip()


def test_parse_llm_grade_text_fallbacks():
    """非 JSON 文本按关键词降级；都不命中返回空 relevance。"""
    assert parse_llm_grade_response("资料 good，可用")[0] == RELEVANCE_GOOD
    assert parse_llm_grade_response("结果 poor")[0] == RELEVANCE_POOR
    assert parse_llm_grade_response("完全 none")[0] == RELEVANCE_NONE
    assert parse_llm_grade_response("看不懂")[0] == ""
