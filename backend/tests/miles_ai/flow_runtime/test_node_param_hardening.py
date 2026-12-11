"""画布节点对「配置写错」的容错。

``graph_json`` 是用户在画布编辑器里手写/粘贴的 JSON，字段类型不可控。
本文件锁定：脏类型要么走默认值，要么是 400（``BadRequestError``），
绝不能以 ``ValueError`` / ``TypeError`` / ``IndexError`` 冒成 500。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_ai.flow_runtime.nodes import image_generate as image_node
from miles_ai.flow_runtime.nodes import video_generate as video_node
from miles_ai.flow_runtime.nodes.coerce import (
    as_bool,
    as_dict,
    as_float,
    as_int,
    as_key,
    as_optional_uuid,
    as_required_uuid,
    hit_score,
)
from miles_ai.flow_runtime.nodes.compliance_nodes import compliance_check
from miles_ai.flow_runtime.nodes.control_nodes import condition_branch, parallel_join
from miles_ai.flow_runtime.nodes.grade_nodes import relevance_grade
from miles_ai.flow_runtime.nodes.io_nodes import static_response, text_input, text_output
from miles_ai.flow_runtime.nodes.llm_nodes import llm_call
from miles_ai.flow_runtime.nodes.loop_nodes import loop_node
from miles_ai.flow_runtime.nodes.rag_nodes import knowledge_search, prompt_template
from miles_ai.flow_runtime.nodes.tool_nodes import _build_invoke_params, platform_tool
from miles_ai.flow_runtime.types import RunContext
from miles_common.exceptions import BadRequestError

TENANT = str(uuid4())


def _ctx(**kw: Any) -> RunContext:
    defaults: dict[str, Any] = {"tenant_id": TENANT}
    defaults.update(kw)
    return RunContext(**defaults)


# ---------------------------------------------------------------- coerce


def test_as_int_handles_canvas_garbage():
    assert as_int("5", 1) == 5
    assert as_int(" 7 ", 1) == 7
    assert as_int("5.9", 1) == 5
    assert as_int("十次", 1) == 1
    assert as_int(None, 3) == 3
    assert as_int("", 3) == 3
    assert as_int(True, 4) == 4  # bool 是 int 子类，不能静默变成 1
    assert as_int([], 4) == 4
    assert as_int({"a": 1}, 4) == 4
    assert as_int(float("nan"), 9) == 9
    assert as_int(float("inf"), 9) == 9
    assert as_int(2.7, 1) == 2


def test_as_int_clamps():
    assert as_int(0, 5, minimum=1) == 1
    assert as_int(999, 5, maximum=100) == 100
    assert as_int(-5, 5, minimum=0) == 0


def test_as_float_keeps_zero():
    """``temperature: 0`` 是合法值，不能被 falsy 判断吞掉。"""
    assert as_float(0, 0.7) == 0.0
    assert as_float("0", 0.7) == 0.0
    assert as_float("0.3", 0.7) == 0.3
    assert as_float("高温", 0.7) == 0.7
    assert as_float(None, 0.7) == 0.7
    assert as_float(True, 0.7) == 0.7
    assert as_float([], 0.7) == 0.7


def test_as_bool_reads_string_booleans():
    assert as_bool("false", True) is False
    assert as_bool("0", True) is False
    assert as_bool("否", True) is False
    assert as_bool("", True) is False
    assert as_bool("true", False) is True
    assert as_bool(0, True) is False
    assert as_bool(1, False) is True
    assert as_bool(None, True) is True
    assert as_bool([], True) is True  # 非标量走默认值


def test_as_key_rejects_unhashable():
    assert as_key("query", "input") == "query"
    assert as_key("  ", "input") == "input"
    assert as_key(None, "input") == "input"
    assert as_key(["a"], "input") == "input"
    assert as_key({"a": 1}, "input") == "input"
    assert as_key(3, "input") == "3"
    assert as_key(True, "input") == "input"


def test_uuid_helpers():
    jid = uuid4()
    assert as_optional_uuid(str(jid), label="id") == jid
    assert as_optional_uuid(None, label="id") is None
    assert as_optional_uuid("", label="id") is None
    assert as_optional_uuid(False, label="id") is None
    assert as_optional_uuid(jid, label="id") == jid
    with pytest.raises(BadRequestError, match="不是合法的 UUID"):
        as_optional_uuid("not-a-uuid", label="参考图")
    with pytest.raises(BadRequestError, match="缺少 模型"):
        as_required_uuid("", label="模型")
    assert as_required_uuid(str(jid), label="模型") == jid


def test_hit_score_tolerates_dirty_payload():
    assert hit_score({"score": 0.8}) == 0.8
    assert hit_score({"score": "0.8"}) == 0.8
    assert hit_score({"score": None}) == 0.0
    assert hit_score({"score": "很高"}) == 0.0
    assert hit_score({"score": True}) == 0.0
    assert hit_score({}) == 0.0
    assert hit_score("not-a-dict") == 0.0
    assert hit_score(None, default=0.5) == 0.5


def test_as_dict_rejects_non_mapping():
    assert as_dict({"a": 1}) == {"a": 1}
    assert as_dict("abc") == {}
    assert as_dict([("a", 1)]) == {}
    assert as_dict(None) == {}


# ---------------------------------------------------------------- control_nodes


@pytest.mark.asyncio
async def test_condition_branch_dirty_threshold_falls_back():
    out = await condition_branch({"mode": "score_above", "threshold": "高"}, {"hits": [{"score": 0.9}]}, _ctx())
    assert out["branch"] == "true"  # 默认 0.35
    assert out["detail"] == 0.9


@pytest.mark.asyncio
async def test_condition_branch_score_above_without_dict_hits():
    """回归：hits 全是非 dict 时 max() 的生成器为空 → 曾抛 ValueError。"""
    out = await condition_branch({"mode": "score_above"}, {"hits": ["a", "b"]}, _ctx())
    assert out["branch"] == "false"
    assert out["detail"] == 0.0


@pytest.mark.asyncio
async def test_condition_branch_score_above_with_dirty_scores():
    """回归：``score`` 为 None / 字符串时与 float 比较曾抛 TypeError。"""
    out = await condition_branch(
        {"mode": "score_above", "threshold": 0.5},
        {"hits": [{"score": None}, {"score": "0.9"}, {"score": "很高"}]},
        _ctx(),
    )
    assert out["branch"] == "true"
    assert out["detail"] == 0.9


@pytest.mark.asyncio
async def test_condition_branch_modes():
    assert (await condition_branch({"mode": "text_contains", "keyword": "猫"}, {"value": "猫在睡觉"}, _ctx()))["branch"] == "true"
    assert (await condition_branch({"mode": "text_contains", "keyword": ""}, {"value": "猫"}, _ctx()))["branch"] == "false"
    assert (await condition_branch({"mode": "not_empty"}, {"value": "  "}, _ctx()))["branch"] == "false"
    assert (await condition_branch({"mode": "not_empty"}, {"value": "x"}, _ctx()))["branch"] == "true"
    assert (await condition_branch({"mode": "custom"}, {"value": 1}, _ctx()))["branch"] == "true"
    assert (await condition_branch({"mode": "custom"}, {"value": None}, _ctx()))["branch"] == "false"


@pytest.mark.asyncio
async def test_condition_branch_uses_input_list_as_hits_and_preview():
    out = await condition_branch({"mode": "has_hits"}, {"input": [{"score": 0.1}]}, _ctx())
    assert out["branch"] == "true"
    assert out["preview"] is not None
    empty = await condition_branch({"mode": "has_hits"}, {}, _ctx())
    assert empty["preview"] is None


@pytest.mark.asyncio
async def test_parallel_join_strategies():
    ctx = _ctx()
    concat = await parallel_join({"merge_strategy": "concat_text"}, {"a": 1, "b": None, "input": "x"}, ctx)
    assert concat["output"] == "1"
    first = await parallel_join({"merge_strategy": "first"}, {"a": 1, "b": 2}, ctx)
    assert first["output"] == 1
    merged = await parallel_join({}, {"input": "in", "a": 1}, ctx)
    assert merged["output"] == "in"
    fallback = await parallel_join({}, {"a": 1}, ctx)
    assert fallback["output"] == 1
    empty = await parallel_join({}, {}, ctx)
    assert empty["output"] is None


# ---------------------------------------------------------------- io_nodes


@pytest.mark.asyncio
async def test_text_input_with_unhashable_key_falls_back():
    """回归：input_key 写成数组时 ``key in ctx.inputs`` 抛 TypeError: unhashable。"""
    ctx = _ctx(inputs={"query": "默认问题"})
    assert await text_input({"input_key": ["a"]}, {}, ctx) == "默认问题"
    assert await text_input({"input_key": "q", "input_value": "兜底"}, {}, ctx) == "兜底"
    ctx2 = _ctx(inputs={"q": "命中"})
    assert await text_input({"input_key": "q"}, {}, ctx2) == "命中"


@pytest.mark.asyncio
async def test_static_response_placeholders():
    ctx = _ctx(inputs={"query": "原问题"})
    out = await static_response({"text": "关于 {{用户提问}} / {{query}}"}, {"query": "上游"}, ctx)
    assert out == "关于 上游 / 上游"
    default = await static_response({}, {}, ctx)
    assert "未在知识库中找到" in default


@pytest.mark.asyncio
async def test_text_output_returns_first_non_none():
    ctx = _ctx()
    assert await text_output({}, {"a": None, "b": "值"}, ctx) == "值"
    assert await text_output({}, {}, ctx) == ""


# ---------------------------------------------------------------- compliance_nodes


@pytest.mark.asyncio
async def test_compliance_check_with_unhashable_input_key():
    async def load_words(_tenant: str) -> list:
        return []

    out = await compliance_check({"input_key": ["x"]}, {"input": "文本"}, _ctx(load_scan_words=load_words))
    assert out["passed"] is True


@pytest.mark.asyncio
async def test_compliance_check_named_key_and_missing_callback():
    async def load_words(_tenant: str) -> list:
        return ["敏感"]

    out = await compliance_check({"input_key": "payload"}, {"payload": "含敏感"}, _ctx(load_scan_words=load_words))
    assert out["hit_count"] == 1
    with pytest.raises(BadRequestError, match="敏感词加载回调"):
        await compliance_check({}, {"input": "文本"}, _ctx())


# ---------------------------------------------------------------- loop_nodes


@pytest.mark.asyncio
async def test_loop_dirty_max_iterations_falls_back():
    """回归：``max_iterations="十次"`` 曾让 int() 抛 ValueError。"""
    graph = {"nodes": []}
    calls: list[int] = []

    async def load_graph(_node: dict, _tenant: str) -> dict:
        return graph

    async def run_subflow(_graph: dict, _ctx: RunContext) -> Any:
        calls.append(1)
        return type("R", (), {"output": "done", "steps": []})()

    ctx = _ctx(
        load_subflow_graph=load_graph,
        run_subflow=run_subflow,
        subflow_depth=0,
    )
    out = await loop_node({"sub_flow_id": "f1", "max_iterations": "十次"}, {}, ctx)
    assert out["iterations"] == 10
    assert len(calls) == 10
    assert out["max_iterations"] == 10


@pytest.mark.asyncio
async def test_loop_early_exit_is_bool_not_none():
    """没有 condition_field 时 ``early_exit`` 曾是 None（``"" and ...``），类型不一致。"""

    async def load_graph(_node: dict, _tenant: str) -> dict:
        return {"nodes": []}

    async def run_subflow(_graph: dict, _ctx: RunContext) -> Any:
        return type("R", (), {"output": "done", "steps": []})()

    ctx = _ctx(load_subflow_graph=load_graph, run_subflow=run_subflow, subflow_depth=0)
    out = await loop_node({"sub_flow_id": "f1", "max_iterations": 2}, {}, ctx)
    assert out["early_exit"] is False


@pytest.mark.asyncio
async def test_loop_string_false_carry_output_stops_carrying():
    """``carry_output: "false"`` 在 Python 里是 truthy，曾静默继续 carry。"""

    async def collect(carry_value: Any) -> list[dict]:
        seen: list[dict] = []

        async def load_graph(_node: dict, _tenant: str) -> dict:
            return {"nodes": []}

        async def run_subflow(_graph: dict, child_ctx: RunContext) -> Any:
            seen.append(dict(child_ctx.inputs))
            return type("R", (), {"output": f"o{len(seen)}", "steps": []})()

        ctx = _ctx(load_subflow_graph=load_graph, run_subflow=run_subflow, subflow_depth=0)
        await loop_node(
            {
                "sub_flow_id": "f1",
                "max_iterations": 2,
                "carry_output": carry_value,
                "input_mapping": {"v": "previous_output"},
            },
            {},
            ctx,
        )
        return seen

    assert await collect("false") == await collect(False)
    carried = await collect(True)
    assert carried[1] == {"v": "o1"}


@pytest.mark.asyncio
async def test_loop_condition_exit_and_depth_guard():
    calls: list[int] = []

    async def load_graph(_node: dict, _tenant: str) -> dict:
        return {"nodes": []}

    async def run_subflow(_graph: dict, _ctx: RunContext) -> Any:
        calls.append(1)
        return type("R", (), {"output": {"more": False}, "steps": [{"type": "llm"}]})()

    ctx = _ctx(load_subflow_graph=load_graph, run_subflow=run_subflow, subflow_depth=0)
    out = await loop_node(
        {"sub_flow_id": "f1", "max_iterations": 5, "condition_field": "more", "output_key": None},
        {},
        ctx,
    )
    assert out["iterations"] == 1
    assert out["early_exit"] is True

    with pytest.raises(BadRequestError, match="嵌套深度"):
        await loop_node({"sub_flow_id": "f1"}, {}, _ctx(subflow_depth=99))


@pytest.mark.asyncio
async def test_loop_missing_config_and_loader():
    with pytest.raises(BadRequestError, match="sub_flow_id"):
        await loop_node({}, {}, _ctx())
    with pytest.raises(BadRequestError, match="子流程图加载回调"):
        await loop_node({"sub_flow_id": "f1"}, {}, _ctx())


# ---------------------------------------------------------------- rag / grade


@pytest.mark.asyncio
async def test_knowledge_search_dirty_top_k_and_guards():
    assert await knowledge_search({"top_k": "5条"}, {"query": ""}, _ctx()) == []
    assert await knowledge_search({"top_k": "5条"}, {"query": "q"}, _ctx()) == []  # 无 kb_ids
    with pytest.raises(BadRequestError, match="知识库检索绑定"):
        await knowledge_search({}, {"query": "q"}, _ctx(kb_ids=["kb-1"]))


@pytest.mark.asyncio
async def test_prompt_template_placeholders_and_system_prompt():
    async def resolve(_tid: str, _tenant: str) -> str:
        return "模板：{{用户提问}}"

    out = await prompt_template(
        {"prompt_template_id": "t1"},
        {"query": "问题", "hits": [{"content": "片段", "score": 0.9}]},
        _ctx(resolve_prompt_template=resolve, system_prompt="系统"),
    )
    assert out.startswith("系统\n\n")
    assert "问题" in out


@pytest.mark.asyncio
async def test_prompt_template_defaults_and_non_list_hits():
    out = await prompt_template({}, {"query": "问", "hits": {"not": "list"}}, _ctx())
    assert "问" in out
    assert "{{" not in out


@pytest.mark.asyncio
async def test_relevance_grade_dirty_threshold():
    """回归：``relevance_threshold`` 写成 null/字符串时 float() 曾抛 500。"""
    out = await relevance_grade({"relevance_threshold": "高"}, {"hits": [{"score": 0.9}]}, _ctx())
    assert out["relevance"] == "good"
    out2 = await relevance_grade({"relevance_threshold": None}, {"hits": []}, _ctx())
    assert out2["relevance"] == "none"


@pytest.mark.asyncio
async def test_relevance_grade_llm_paths():
    with pytest.raises(BadRequestError, match="模型解析回调"):
        await relevance_grade(
            {"use_llm_grade": "true", "model_config_id": str(uuid4())},
            {"hits": [{"score": 0.9}]},
            _ctx(),
        )


# ---------------------------------------------------------------- tool_nodes


def test_build_invoke_params_rejects_non_dict_params():
    """回归：``dict("abc")`` 在类型校验之前就抛 ValueError。"""
    with pytest.raises(BadRequestError, match="params 须为对象"):
        _build_invoke_params({"params": "abc"}, {}, _ctx())
    with pytest.raises(BadRequestError, match="params 须为对象"):
        _build_invoke_params({"params": [1, 2]}, {}, _ctx())


def test_build_invoke_params_merges_and_skips_unhashable_mapping():
    ctx = _ctx(kb_ids=["kb-1"])
    params = _build_invoke_params(
        {
            "params": {"a": 1},
            "param_from_input": {"b": "bid", "c": ["unhashable"]},
            "tool_slug": "knowledge_search",
        },
        {"bid": "上游", "extra": 2, "input": "跳过", "true": "跳过"},
        ctx,
    )
    assert params["a"] == 1
    assert params["b"] == "上游"
    assert params["extra"] == 2
    assert "input" not in params
    assert params["kb_id"] == "kb-1"
    assert "c" not in params


def test_build_invoke_params_skill_run_script():
    params = _build_invoke_params({"tool_slug": "skill_run_script"}, {"hits": [1]}, _ctx())
    assert params["params"] == {"hits": [1]}


@pytest.mark.asyncio
async def test_platform_tool_requires_slug_and_invoker():
    with pytest.raises(BadRequestError, match="tool_slug"):
        await platform_tool({}, {}, _ctx())
    with pytest.raises(BadRequestError, match="执行回调未装配"):
        await platform_tool({"tool_slug": "x"}, {}, _ctx())


@pytest.mark.asyncio
async def test_platform_tool_passes_string_false_confirmed():
    invoker = AsyncMock(return_value="ok")
    out = await platform_tool({"tool_slug": "x", "confirmed": "false"}, {}, _ctx(invoke_platform_tool=invoker))
    assert out == {"output": "ok", "tool_slug": "x"}
    assert invoker.await_args.kwargs["confirmed"] is False


# ---------------------------------------------------------------- llm_nodes


@pytest.mark.asyncio
async def test_llm_call_keeps_zero_temperature():
    """回归：``temperature: 0`` 曾被 ``or 0.7`` 吃掉，确定性输出变成随机。"""
    captured: dict[str, Any] = {}

    async def fake_invoke(_model: Any, _messages: Any, **kw: Any) -> str:
        captured.update(kw)
        return "ok"

    async def resolve(_mid: str) -> Any:
        return object()

    import miles_ai.flow_runtime.nodes.llm_nodes as llm_mod

    original = llm_mod.ainvoke_chat
    llm_mod.ainvoke_chat = fake_invoke
    try:
        await llm_call(
            {"temperature": 0, "max_tokens": "4096", "model_config_id": str(uuid4())},
            {"prompt": "你好"},
            _ctx(resolve_model=resolve),
        )
    finally:
        llm_mod.ainvoke_chat = original

    assert captured["temperature"] == 0.0
    assert captured["max_tokens"] == 4096


@pytest.mark.asyncio
async def test_llm_call_dirty_numeric_params_fall_back():
    captured: dict[str, Any] = {}

    async def fake_invoke(_model: Any, _messages: Any, **kw: Any) -> str:
        captured.update(kw)
        return "ok"

    async def resolve(_mid: str) -> Any:
        return object()

    import miles_ai.flow_runtime.nodes.llm_nodes as llm_mod

    original = llm_mod.ainvoke_chat
    llm_mod.ainvoke_chat = fake_invoke
    try:
        await llm_call(
            {"temperature": "很热", "max_tokens": "很多", "model_config_id": str(uuid4())},
            {"prompt": "你好"},
            _ctx(resolve_model=resolve),
        )
    finally:
        llm_mod.ainvoke_chat = original

    assert captured["temperature"] == 0.7
    assert captured["max_tokens"] == 2048


@pytest.mark.asyncio
async def test_llm_call_null_max_media_does_not_crash():
    """回归：agent_config 里 max_media_per_turn=None 时 int(None) 曾 TypeError。"""
    from unittest.mock import patch

    from miles_common.schemas.media import MediaRefIn

    async def resolve(_mid: str) -> Any:
        return object()

    with (
        patch(
            "miles_ai.flow_runtime.nodes.llm_nodes.resolve_media_refs",
            new_callable=AsyncMock,
            return_value=[{"type": "image_url", "image_url": {"url": "data:x"}}],
        ) as media_refs_mock,
        patch("miles_ai.flow_runtime.nodes.llm_nodes.ainvoke_chat", new_callable=AsyncMock, return_value="ok"),
    ):
        out = await llm_call(
            {"model_config_id": str(uuid4())},
            {"prompt": "看图"},
            _ctx(
                resolve_model=resolve,
                agent_config={"max_media_per_turn": None},
                media=[MediaRefIn(attachment_id=uuid4())],
                media_reader=object(),
            ),
        )

    assert out == "ok"
    assert media_refs_mock.await_args.kwargs["max_count"] == 10


@pytest.mark.asyncio
async def test_llm_call_string_false_include_run_media_is_respected():
    """``include_run_media: "false"`` 曾因 truthy 字符串仍去读附图。"""
    from miles_common.schemas.media import MediaRefIn

    def boom(_ref: Any) -> bytes:
        raise AssertionError("不应读取附图")

    out = await llm_call(
        {"include_run_media": "false"},
        {"prompt": "纯文本"},
        _ctx(
            media=[MediaRefIn(attachment_id=uuid4())],
            media_reader=boom,
        ),
    )
    assert "未配置模型" in out


# ---------------------------------------------------------------- 生成节点


def test_image_node_rejects_malformed_model_uuid(monkeypatch):
    monkeypatch.setattr(image_node, "AsyncSessionLocal", _FakeSession)
    with pytest.raises(BadRequestError, match="不是合法的 UUID"):
        _run(image_node.image_generate({"prompt": "猫", "model_config_id": "not-a-uuid"}, {}, _ctx()))


def test_image_node_rejects_malformed_attachment_uuid(monkeypatch):
    monkeypatch.setattr(image_node, "AsyncSessionLocal", _FakeSession)
    with pytest.raises(BadRequestError, match="不是合法的 UUID"):
        _run(
            image_node.image_generate(
                {"prompt": "猫", "model_config_id": str(uuid4()), "image_attachment_id": "broken"},
                {},
                _ctx(),
            )
        )


def test_image_node_dirty_n_falls_back_to_one(monkeypatch):
    monkeypatch.setattr(image_node, "AsyncSessionLocal", _FakeSession)
    captured: dict[str, Any] = {}

    async def resolve(_db: Any, _ctx: Any, *, model_config_id: Any, agent_config: Any) -> Any:
        return object()

    async def generate(_db: Any, _ctx: Any, _model: Any, **kw: Any) -> Any:
        captured.update(kw)
        return type("R", (), {"attachment_ids": [], "mime_type": "image/png", "media_asset_ids": []})()

    out = _run(
        image_node.image_generate(
            {"prompt": "猫", "model_config_id": str(uuid4()), "n": "两张"},
            {},
            _ctx(
                user_id=str(uuid4()),
                generative_image_async=False,
                agent_config={},
                resolve_generative_image=resolve,
                generate_image_sync=generate,
            ),
        )
    )
    assert captured["n"] == 1
    # 编排返回空 attachment_ids 时曾 IndexError
    assert out["attachment_ids"] == []


def test_video_node_rejects_malformed_model_uuid(monkeypatch):
    monkeypatch.setattr(video_node, "AsyncSessionLocal", _FakeSession)
    with pytest.raises(BadRequestError, match="不是合法的 UUID"):
        _run(video_node.video_generate({"prompt": "视频", "model_config_id": "broken"}, {}, _ctx()))


def test_video_node_dirty_duration_falls_back(monkeypatch):
    monkeypatch.setattr(video_node, "AsyncSessionLocal", _FakeSession)
    captured: dict[str, Any] = {}

    async def resolve(_db: Any, _ctx: Any, *, model_config_id: Any, agent_config: Any) -> Any:
        return object()

    async def generate(_db: Any, _ctx: Any, _model: Any, **kw: Any) -> Any:
        captured.update(kw)
        return type("R", (), {"attachment_id": uuid4(), "mime_type": "video/mp4", "duration_sec": 5})()

    _run(
        video_node.video_generate(
            {"prompt": "视频", "duration": "5s"},
            {},
            _ctx(
                user_id=str(uuid4()),
                generative_video_async=False,
                agent_config={},
                resolve_generative_video=resolve,
                generate_video_sync=generate,
            ),
        )
    )
    assert captured["duration"] == 5


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def commit(self) -> None:
        pass


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


# ---------------------------------------------------------------- 覆盖率收口


def test_as_optional_uuid_whitespace_string_is_none():
    """空白字符串收敛为 None（而不是抛「不是合法 UUID」）。"""
    assert as_optional_uuid("   ", label="id") is None


@pytest.mark.asyncio
async def test_compliance_check_falls_back_to_input_key():
    """input_key 指向不存在的 key 时回退 ``inputs["input"]``。"""

    async def load_words(_tenant: str) -> list:
        return []

    out = await compliance_check({"input_key": "missing"}, {"input": "文本"}, _ctx(load_scan_words=load_words))
    assert out["reason"] == "未配置敏感词库"


@pytest.mark.asyncio
async def test_relevance_grade_accepts_input_list_and_rejects_non_list():
    out = await relevance_grade({}, {"input": [{"score": 0.9}]}, _ctx())
    assert out["relevance"] == "good"
    # hits 是字符串时按空列表处理，不能 AttributeError
    out2 = await relevance_grade({}, {"hits": "not-a-list"}, _ctx())
    assert out2["relevance"] == "none"


@pytest.mark.asyncio
async def test_relevance_grade_llm_model_resolved():
    async def resolve(_mid: str) -> Any:
        return object()

    out = await relevance_grade(
        {"use_llm_grade": True, "model_config_id": str(uuid4())},
        {"hits": [{"score": 0.9}]},
        _ctx(resolve_model=resolve),
    )
    # 假 model 无法走通 LLM 评分，evaluate_relevance 内部降级回分数法
    assert out["relevance"] == "good"


def test_image_node_requires_prompt(monkeypatch):
    monkeypatch.setattr(image_node, "AsyncSessionLocal", _FakeSession)
    with pytest.raises(BadRequestError, match="缺少 prompt"):
        _run(image_node.image_generate({"prompt": "  "}, {}, _ctx()))
    with pytest.raises(BadRequestError, match="未配置 image_gen 模型"):
        _run(image_node.image_generate({"prompt": "猫"}, {}, _ctx()))


def test_image_node_async_submit_branch(monkeypatch):
    monkeypatch.setattr(image_node, "AsyncSessionLocal", _FakeSession)
    jid = uuid4()
    captured: dict[str, Any] = {}

    async def submit(_db: Any, _ctx: Any, **kw: Any) -> Any:
        captured.update(kw)
        return jid

    out = _run(
        image_node.image_generate(
            {"prompt": "猫", "model_config_id": str(uuid4()), "size": "1024x1024", "n": 99},
            {},
            _ctx(
                user_id=str(uuid4()),
                generative_image_async=True,
                submit_generative_image=submit,
                agent_config={},
            ),
        )
    )
    assert out["generative_job_id"] == str(jid)
    assert captured["n"] == 4  # 夹取上限
    assert captured["size"] == "1024x1024"


def test_image_node_prompt_from_upstream(monkeypatch):
    monkeypatch.setattr(image_node, "AsyncSessionLocal", _FakeSession)
    captured: dict[str, Any] = {}

    async def submit(_db: Any, _ctx: Any, **kw: Any) -> Any:
        captured.update(kw)
        return uuid4()

    _run(
        image_node.image_generate(
            {"model_config_id": str(uuid4())},
            {"input": "上游提示词"},
            _ctx(
                user_id=str(uuid4()),
                generative_image_async=True,
                submit_generative_image=submit,
                agent_config={},
            ),
        )
    )
    assert captured["prompt"] == "上游提示词"


def test_video_node_requires_prompt(monkeypatch):
    monkeypatch.setattr(video_node, "AsyncSessionLocal", _FakeSession)
    with pytest.raises(BadRequestError, match="缺少 prompt"):
        _run(video_node.video_generate({}, {}, _ctx()))


def test_video_node_async_submit_branch(monkeypatch):
    monkeypatch.setattr(video_node, "AsyncSessionLocal", _FakeSession)
    jid = uuid4()
    captured: dict[str, Any] = {}

    async def submit(_db: Any, _ctx: Any, **kw: Any) -> Any:
        captured.update(kw)
        return jid

    out = _run(
        video_node.video_generate(
            {"prompt": "短片", "duration": 999, "resolution": "720p"},
            {},
            _ctx(
                user_id=str(uuid4()),
                generative_video_async=True,
                submit_generative_video=submit,
                agent_config={},
            ),
        )
    )
    assert out["generative_job_id"] == str(jid)
    assert captured["duration"] == 60  # 夹取上限
    assert captured["model_config_id"] is None


@pytest.mark.asyncio
async def test_llm_call_requires_resolve_model_and_includes_system_prompt():
    with pytest.raises(BadRequestError, match="模型解析回调"):
        await llm_call({"model_config_id": str(uuid4())}, {"prompt": "hi"}, _ctx())

    captured: dict[str, Any] = {}

    async def fake_invoke(_model: Any, messages: Any, **kw: Any) -> str:
        captured["messages"] = messages
        return "ok"

    async def resolve(_mid: str) -> Any:
        return object()

    import miles_ai.flow_runtime.nodes.llm_nodes as llm_mod

    original = llm_mod.ainvoke_chat
    llm_mod.ainvoke_chat = fake_invoke
    try:
        await llm_call(
            {"model_config_id": str(uuid4())},
            {"prompt": "hi"},
            _ctx(resolve_model=resolve, system_prompt="你是助手"),
        )
    finally:
        llm_mod.ainvoke_chat = original

    assert captured["messages"][0] == {"role": "system", "content": "你是助手"}


@pytest.mark.asyncio
async def test_loop_falls_back_to_runtime_factory(monkeypatch):
    """``ctx.run_subflow`` 未注入时走 runtime_factory 兜底。"""
    import miles_ai.flow_runtime.runtime_factory as factory_mod

    calls: list[int] = []

    class _Runtime:
        async def run(self, _graph: dict, _ctx: RunContext) -> Any:
            calls.append(1)
            return type("R", (), {"output": "ok", "steps": []})()

    monkeypatch.setattr(factory_mod, "get_flow_runtime", lambda: _Runtime())

    async def load_graph(_node: dict, _tenant: str) -> dict:
        return {"nodes": []}

    ctx = _ctx(load_subflow_graph=load_graph, subflow_depth=0)
    out = await loop_node({"sub_flow_id": "f1", "max_iterations": 1}, {}, ctx)
    assert out["output"] == "ok"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_subflow_node_guards():
    from miles_ai.flow_runtime.nodes.subflow_nodes import sub_flow

    with pytest.raises(BadRequestError, match="嵌套深度"):
        await sub_flow({"sub_flow_id": "f1"}, {}, _ctx(subflow_depth=99))
    with pytest.raises(BadRequestError, match="sub_flow_id"):
        await sub_flow({}, {}, _ctx())
    with pytest.raises(BadRequestError, match="子流程图加载回调"):
        await sub_flow({"sub_flow_id": "f1"}, {}, _ctx())


@pytest.mark.asyncio
async def test_subflow_node_falls_back_to_runtime_factory(monkeypatch):
    import miles_ai.flow_runtime.runtime_factory as factory_mod
    from miles_ai.flow_runtime.nodes.subflow_nodes import sub_flow

    class _Runtime:
        async def run(self, _graph: dict, _ctx: RunContext) -> Any:
            return type("R", (), {"output": "child", "steps": [{"type": "llm"}]})()

    monkeypatch.setattr(factory_mod, "get_flow_runtime", lambda: _Runtime())

    async def load_graph(_node: dict, _tenant: str) -> dict:
        return {"nodes": []}

    out = await sub_flow({"sub_flow_id": "f1"}, {}, _ctx(load_subflow_graph=load_graph, subflow_depth=0))
    assert out["child_step_count"] == 1


def test_registry_covers_every_canvas_node_type():
    """``execute_node`` 直接索引注册表，故注册表必须与枚举一一对应。"""
    from miles_ai.flow_runtime.constants import CanvasNodeType
    from miles_ai.flow_runtime.nodes.registry import NODE_REGISTRY

    assert set(NODE_REGISTRY) == set(CanvasNodeType)


@pytest.mark.asyncio
async def test_execute_node_dispatches_and_rejects_unknown():
    from miles_ai.flow_runtime.nodes.registry import execute_node

    ctx = _ctx(inputs={"query": "问"})
    assert await execute_node("TextInput", {}, {}, ctx) == "问"
    with pytest.raises(ValueError):
        await execute_node("Nope", {}, {}, ctx)
