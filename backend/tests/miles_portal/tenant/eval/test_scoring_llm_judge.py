"""LLM Judge 打分与 score_case 模式分派。

judge 的响应是自由文本，解析失败必须落成「未打分」而不是 0 分——否则一次模型
跑偏就会被当成「全部不通过」，让评测结论反向。
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from miles_portal.tenant.eval.services.scoring import score_case, score_with_llm_judge


def _judge(monkeypatch, raw: str | Exception) -> AsyncMock:
    call = AsyncMock(side_effect=raw if isinstance(raw, Exception) else None)
    if not isinstance(raw, Exception):
        call.return_value = raw
    monkeypatch.setattr("miles_integrations.langchain.chat_models.ainvoke_chat", call)
    return call


@pytest.mark.asyncio
async def test_judge_parses_plain_json(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": 0.8, "passed": true, "reason": "不错"}')

    score, passed, detail = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert score == 0.8
    assert passed is True
    assert detail == {"method": "llm_judge", "reason": "不错"}


@pytest.mark.asyncio
async def test_judge_extracts_json_from_chatter(monkeypatch) -> None:
    _judge(monkeypatch, '好的，结果如下：\n```json\n{"score": 0.2, "passed": false}\n```')

    score, passed, _ = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert score == 0.2
    assert passed is False


@pytest.mark.asyncio
async def test_judge_clamps_score_range(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": 3.5}')
    assert (await score_with_llm_judge(answer="a", query="q", rubric="r", model=object()))[0] == 1.0

    _judge(monkeypatch, '{"score": -2}')
    assert (await score_with_llm_judge(answer="a", query="q", rubric="r", model=object()))[0] == 0.0


@pytest.mark.asyncio
async def test_judge_derives_passed_from_score(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": 0.7}')

    score, passed, _ = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert score == 0.7
    assert passed is True


@pytest.mark.asyncio
async def test_judge_without_json_returns_unscored(monkeypatch) -> None:
    _judge(monkeypatch, "我觉得还行")

    score, passed, detail = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert (score, passed) == (None, None)
    assert detail["error"] == "invalid_json"
    assert detail["raw"] == "我觉得还行"


@pytest.mark.asyncio
async def test_judge_with_bad_score_returns_unscored(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": "很高"}')

    score, passed, detail = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert (score, passed) == (None, None)
    assert "error" in detail


@pytest.mark.asyncio
async def test_judge_without_score_returns_unscored(monkeypatch) -> None:
    _judge(monkeypatch, '{"passed": true}')

    score, passed, _ = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert (score, passed) == (None, None)


@pytest.mark.asyncio
async def test_judge_model_exception_returns_unscored(monkeypatch) -> None:
    _judge(monkeypatch, RuntimeError("模型不可用"))

    score, passed, detail = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert (score, passed) == (None, None)
    assert "模型不可用" in detail["error"]


@pytest.mark.asyncio
async def test_judge_reason_is_truncated(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": 1, "reason": "' + "x" * 900 + '"}')

    _, _, detail = await score_with_llm_judge(answer="a", query="q", rubric="r", model=object())

    assert len(detail["reason"]) == 500


# ── score_case 模式分派 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_rules_mode_returns_none_without_expected() -> None:
    score, passed, detail = await score_case(answer="a", query="q", expected=None, scoring_mode="rules")

    assert (score, passed) == (None, None)
    assert detail == {"method": "none"}


@pytest.mark.asyncio
async def test_auto_prefers_rules_over_rubric(monkeypatch) -> None:
    judge = _judge(monkeypatch, '{"score": 0.1}')

    score, passed, detail = await score_case(
        answer="包含关键词",
        query="q",
        expected={"contains": "关键词", "rubric": "应该有引用"},
        scoring_mode="auto",
        model=object(),
    )

    assert (score, passed) == (1.0, True)
    assert detail["method"] == "contains"
    judge.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_falls_back_to_rubric(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": 0.9, "passed": true}')

    score, passed, detail = await score_case(
        answer="a",
        query="q",
        expected={"rubric": "应该有引用"},
        scoring_mode="auto",
        model=object(),
    )

    assert (score, passed) == (0.9, True)
    assert detail["method"] == "llm_judge"


@pytest.mark.asyncio
async def test_auto_without_model_stays_unscored(monkeypatch) -> None:
    judge = _judge(monkeypatch, '{"score": 1}')

    score, passed, _detail = await score_case(
        answer="a",
        query="q",
        expected={"rubric": "r"},
        scoring_mode="auto",
        model=None,
    )

    assert (score, passed) == (None, None)
    judge.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_judge_uses_default_rubric(monkeypatch) -> None:
    judge = _judge(monkeypatch, '{"score": 1, "passed": true}')

    await score_case(answer="a", query="q", expected=None, scoring_mode="llm_judge", model=object())

    prompt = judge.await_args.args[1][0]["content"]
    assert "回答应正确、完整、与问题相关" in prompt


@pytest.mark.asyncio
async def test_llm_judge_without_model_is_unscored() -> None:
    score, passed, detail = await score_case(answer="a", query="q", expected=None, scoring_mode="llm_judge", model=None)

    assert (score, passed) == (None, None)
    assert detail == {"method": "llm_judge", "error": "no_model"}


@pytest.mark.asyncio
async def test_unknown_mode_is_reported() -> None:
    score, passed, detail = await score_case(answer="a", query="q", expected=None, scoring_mode="vibes")

    assert (score, passed) == (None, None)
    assert detail == {"method": "unknown_mode", "scoring_mode": "vibes"}


@pytest.mark.asyncio
async def test_mode_is_case_and_space_insensitive(monkeypatch) -> None:
    _judge(monkeypatch, '{"score": 1, "passed": true}')

    score, _, _ = await score_case(
        answer="a",
        query="q",
        expected={"rubric": "r"},
        scoring_mode="  LLM_JUDGE ",
        model=object(),
    )

    assert score == 1.0
