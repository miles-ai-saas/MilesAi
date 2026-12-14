"""``flow_runtime`` 门面与 ``graph_runner`` 入口测试。

入口只有两条不变式，但两条错了都很难查：
- 不可编译的画布必须回 ``BadRequestError``（而不是让 LangGraph 在编译期抛原始异常，
  那种堆栈对画布用户毫无意义）；
- ``ctx.run_subflow`` 只在**未设置**时注入：子流程节点递归调用本函数时，若把外层
  已注入的回调覆盖成 ``run_flow_graph``，自定义子流程执行器（如带缓存/配额的外壳）
  会被静默绕过。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import miles_ai.flow_runtime as facade
from miles_ai.flow_runtime import graph_runner
from miles_ai.flow_runtime.runtime_factory import LangGraphFlowRuntime, get_flow_runtime
from miles_ai.flow_runtime.types import RunContext, RunResult
from miles_common.exceptions import BadRequestError


@pytest.fixture
def patched(monkeypatch):
    records = SimpleNamespace(reports=[], canvas_calls=[])

    def _validate(graph):  # noqa: ANN001
        return records.reports.pop(0)

    async def _run(graph, ctx):  # noqa: ANN001
        records.canvas_calls.append((graph, ctx))
        return {"answer": "ok"}, [{"node": "n1"}]

    monkeypatch.setattr(graph_runner, "validate_graph_for_compile", _validate)
    monkeypatch.setattr(graph_runner, "run_compiled_canvas", _run)
    return records


def _ctx(**overrides):  # noqa: ANN001
    base = dict(
        tenant_id="t",
        user_id="u",
        input="hi",
        run_subflow=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


async def test_uncompilable_graph_raises_bad_request_with_all_errors(patched):
    patched.reports = [SimpleNamespace(compilable=False, errors=["缺少入口节点", "存在悬空边"])]

    with pytest.raises(BadRequestError) as excinfo:
        await graph_runner.run_flow_graph({"nodes": []}, _ctx())

    assert "缺少入口节点" in str(excinfo.value)
    assert "存在悬空边" in str(excinfo.value)
    assert patched.canvas_calls == []


async def test_uncompilable_graph_without_errors_gets_fallback_message(patched):
    patched.reports = [SimpleNamespace(compilable=False, errors=[])]

    with pytest.raises(BadRequestError) as excinfo:
        await graph_runner.run_flow_graph({"nodes": []}, _ctx())

    assert "流程图无法编译" in str(excinfo.value)


async def test_compilable_graph_returns_run_result(patched):
    patched.reports = [SimpleNamespace(compilable=True, errors=[])]
    ctx = _ctx()

    result = await graph_runner.run_flow_graph({"nodes": []}, ctx)

    assert isinstance(result, RunResult)
    assert result.output == {"answer": "ok"}
    assert len(patched.canvas_calls) == 1
    assert patched.canvas_calls[0][1] is ctx


async def test_injects_self_as_run_subflow_when_unset(patched):
    patched.reports = [SimpleNamespace(compilable=True, errors=[])]
    ctx = _ctx()

    await graph_runner.run_flow_graph({"nodes": []}, ctx)

    assert ctx.run_subflow is graph_runner.run_flow_graph


async def test_preserves_caller_supplied_run_subflow(patched):
    """自定义子流程执行器（带缓存/配额外壳）不得被入口覆盖。"""
    patched.reports = [SimpleNamespace(compilable=True, errors=[])]

    async def _custom(graph, ctx):  # noqa: ANN001
        return RunResult(output={}, steps=[])

    ctx = _ctx(run_subflow=_custom)

    await graph_runner.run_flow_graph({"nodes": []}, ctx)

    assert ctx.run_subflow is _custom


async def test_runtime_facade_delegates_to_graph_runner(patched):
    patched.reports = [SimpleNamespace(compilable=True, errors=[])]
    ctx = _ctx()

    result = await LangGraphFlowRuntime().run({"nodes": []}, ctx)

    assert result.output == {"answer": "ok"}
    assert ctx.run_subflow is graph_runner.run_flow_graph


def test_get_flow_runtime_is_process_singleton():
    get_flow_runtime.cache_clear()
    try:
        first = get_flow_runtime()
        assert first is get_flow_runtime()
        assert isinstance(first, LangGraphFlowRuntime)
    finally:
        get_flow_runtime.cache_clear()


# --------------------------------------------------------------------------- #
# 惰性门面 __getattr__
# --------------------------------------------------------------------------- #


def test_facade_exports_run_types():
    assert facade.__getattr__("RunContext") is RunContext
    assert facade.__getattr__("RunResult") is RunResult
    assert facade.__getattr__("FlowGraph").__name__ == "FlowGraph"


def test_facade_exports_runtime_factory():
    assert facade.__getattr__("get_flow_runtime") is get_flow_runtime


def test_facade_unknown_attribute_raises_attribute_error():
    with pytest.raises(AttributeError):
        facade.__getattr__("nope")


def test_facade_all_names_are_resolvable():
    for name in facade.__all__:
        assert facade.__getattr__(name) is not None


def test_module_level_lazy_import_works():
    """``from miles_ai.flow_runtime import get_flow_runtime`` 走模块 __getattr__。"""
    assert facade.get_flow_runtime is get_flow_runtime
    assert facade.RunResult is RunResult


def test_public_run_context_contract_holds():
    """入口只依赖 ctx.run_subflow 这一约定，类型定义要保证它存在。"""
    assert "run_subflow" in RunContext.__annotations__ or hasattr(RunContext, "run_subflow")
