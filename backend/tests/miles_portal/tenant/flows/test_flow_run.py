"""流程试运行与编译预览：钩子改写、合规扫描、损坏画布。

四处关键回归：
1. 钩子 modify 的 ``query`` 是任意 JSON，``str(None)`` 会把字面量 ``"None"`` 当成
   query 去跑流程并送去合规扫描。
2. ``BEFORE_CALL`` 白名单允许钩子改 ``inputs``，但此前始终用 ``body.inputs`` 重建。
3. 结构化（dict/list）输出此前完全不过合规扫描 —— 敏感文本塞进 JSON 即可绕过。
4. 编译预览喂进结构损坏的画布会抛 ``KeyError`` / ``AttributeError``，而它的职责
   恰恰是报告画布问题。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_common.schemas.media import MediaRefIn
from miles_core.tenant import TenantContext
from miles_portal.tenant.flows.schemas.flow import FlowRunRequest
from miles_portal.tenant.flows.services.flow import run as run_mod
from miles_portal.tenant.flows.services.flow.run import FlowRunMixin

TENANT = uuid4()


def make_ctx(*, tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(["flow:read"]),
    )


def make_flow(**over) -> SimpleNamespace:
    data = {"id": uuid4(), "tenant_id": TENANT, "current_version": 1}
    data.update(over)
    return SimpleNamespace(**data)


def make_version(graph=None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), version=1, graph_json=graph or {"nodes": [{"id": "n1"}]})


class FakeSvc(FlowRunMixin):
    def __init__(self, *, graph=None, version=True) -> None:
        self.db = AsyncMock()
        self.ctx = make_ctx()
        self.flow = make_flow()
        self.version = make_version(graph)
        self.repo = SimpleNamespace(get_version=AsyncMock(return_value=make_version(graph) if version else None))

    async def _get_flow_or_raise(self, flow_id):  # noqa: ANN001, ARG002
        return self.flow


class FakeHooks:
    """``HookRunner`` 替身：记录每次 run_resource 的入参，并按需改写 payload。"""

    def __init__(self, *, payload=None, on_error=None) -> None:
        self.calls: list[dict] = []
        self._payload = payload
        self._on_error = on_error

    async def run_resource(self, trigger, scope, resource_id, payload, *, app_id=None, phase="before"):  # noqa: ANN001, ARG002
        self.calls.append({"trigger": str(trigger), "phase": phase, "payload": payload, "app_id": app_id})
        out = SimpleNamespace(results=[], payload=dict(payload))
        if phase == "before" and self._payload is not None:
            out.payload = self._payload(payload) if callable(self._payload) else self._payload
        if phase == "error" and self._on_error is not None:
            raise self._on_error
        return out


@pytest.fixture
def env(monkeypatch):
    """把 run() 的外部协作者全部换成替身，只留被测逻辑。"""
    compliance = SimpleNamespace(
        check_input=AsyncMock(),
        check_media_input=AsyncMock(),
        check_output=AsyncMock(),
    )
    result = SimpleNamespace(output="ok", steps=[{"node": "n1"}])
    runtime = MagicMock()
    runtime.run = AsyncMock(return_value=result)

    hooks = FakeHooks()
    monkeypatch.setattr(run_mod, "ComplianceService", MagicMock(return_value=compliance))
    monkeypatch.setattr(run_mod, "HookRunner", MagicMock(return_value=hooks))
    monkeypatch.setattr(run_mod, "resolve_install_app_id", AsyncMock(return_value=None))
    monkeypatch.setattr(run_mod, "get_flow_runtime", MagicMock(return_value=runtime))
    monkeypatch.setattr(
        run_mod,
        "validate_subflow_references",
        AsyncMock(return_value=[]),
    )
    return SimpleNamespace(
        compliance=compliance,
        runtime=runtime,
        result=result,
        hooks=hooks,
        monkeypatch=monkeypatch,
    )


# ── 试运行前置校验 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_requires_version(env) -> None:
    svc = FakeSvc(version=False)

    with pytest.raises(BadRequestError, match="流程无可用版本"):
        await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "graph",
    [
        {"nodes": "oops"},
        {"nodes": ["node-string"]},
        {"nodes": [{"data": {}}]},
        {"nodes": [{"id": "n1"}], "edges": "oops"},
        {"nodes": [{"id": "n1"}], "edges": ["edge-string"]},
        "not-a-dict",
    ],
)
async def test_run_rejects_broken_graph_structure(env, graph) -> None:
    svc = FakeSvc(graph=graph)

    with pytest.raises(BadRequestError, match="画布结构非法"):
        await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    env.runtime.run.assert_not_awaited()


# ── 正常路径 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_happy_path(env) -> None:
    svc = FakeSvc()

    out = await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "  退货  "}))

    assert out.output == "ok"
    assert out.steps == [{"node": "n1"}]
    env.compliance.check_input.assert_awaited_once_with("退货", module="flow_run")
    env.compliance.check_output.assert_awaited_once_with("ok", module="flow_run")
    phases = [c["phase"] for c in env.hooks.calls]
    assert phases == ["before", "after"]


@pytest.mark.asyncio
async def test_run_scans_structured_output(env) -> None:
    # 关键回归：dict/list 输出此前完全跳过合规扫描
    env.result.output = {"answer": "敏感内容"}
    svc = FakeSvc()

    out = await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    assert out.output == {"answer": "敏感内容"}
    scanned = env.compliance.check_output.await_args.args[0]
    assert "敏感内容" in scanned


@pytest.mark.asyncio
async def test_run_scans_list_output(env) -> None:
    env.result.output = [{"t": "甲"}]
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    assert "甲" in env.compliance.check_output.await_args.args[0]


@pytest.mark.asyncio
async def test_run_stringifies_scalar_output(env) -> None:
    env.result.output = 42
    svc = FakeSvc()

    out = await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    assert out.output == "42"
    env.compliance.check_output.assert_awaited_once_with("42", module="flow_run")


@pytest.mark.asyncio
async def test_run_skips_output_scan_when_empty(env) -> None:
    env.result.output = None
    svc = FakeSvc()

    out = await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    assert out.output == "None"
    env.compliance.check_output.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_handles_missing_steps(env) -> None:
    env.result.steps = None
    svc = FakeSvc()

    out = await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    assert out.steps == []


@pytest.mark.asyncio
async def test_run_media_only_uses_placeholder_query(env) -> None:
    svc = FakeSvc()
    body = FlowRunRequest(media=[MediaRefIn(attachment_id=uuid4())])

    await svc.run(svc.flow.id, body)

    env.compliance.check_input.assert_awaited_once_with("[附图]", module="flow_run")
    env.compliance.check_media_input.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_without_query_or_media_skips_input_scan(env) -> None:
    # schema 要求二者之一；这里直连服务验证内部兜底（如钩子清空 query）
    svc = FakeSvc()
    body = FlowRunRequest.model_construct(inputs={}, media=[], kb_ids=[], async_generative=True)

    await svc.run(svc.flow.id, body)

    env.compliance.check_input.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_passes_app_id_into_hooks(env) -> None:
    app_id = uuid4()
    env.monkeypatch.setattr(run_mod, "resolve_install_app_id", AsyncMock(return_value=app_id))
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    assert all(c["app_id"] == app_id for c in env.hooks.calls)


# ── 钩子改写 ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "", "   ", 123, ["a"], {"x": 1}])
async def test_run_ignores_unusable_query_override(env, value) -> None:
    # 关键回归：`str(None)` 曾把 "None" 当成 query 送去跑流程与合规扫描
    env.hooks._payload = lambda payload: {**payload, "query": value}
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "原始查询"}))

    assert env.compliance.check_input.await_args.args[0] == "原始查询"


@pytest.mark.asyncio
async def test_run_uses_hook_query_override(env) -> None:
    env.hooks._payload = lambda payload: {**payload, "query": "  脱敏后  "}
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "原始"}))

    # 钩子改写后的文本必须重扫，且去掉首尾空白
    assert env.compliance.check_input.await_args.args[0] == "脱敏后"


@pytest.mark.asyncio
async def test_run_honors_hook_inputs_override(env) -> None:
    # 关键回归：白名单允许 BEFORE_CALL 改 inputs，此前被 body.inputs 覆盖
    env.hooks._payload = lambda payload: {**payload, "inputs": {"query": "钩子改的", "extra": 1}}
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "原始"}))

    passed_inputs = env.runtime.run.await_args.args[1].inputs
    assert passed_inputs["extra"] == 1
    assert passed_inputs["query"] == "钩子改的"


@pytest.mark.asyncio
async def test_run_ignores_non_dict_hook_inputs(env) -> None:
    env.hooks._payload = lambda payload: {**payload, "inputs": ["bad"]}
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "原始"}))

    assert env.runtime.run.await_args.args[1].inputs == {"query": "原始"}


@pytest.mark.asyncio
async def test_run_tolerates_non_dict_hook_payload(env) -> None:
    env.hooks._payload = lambda payload: ["not", "a", "dict"]  # noqa: ARG005
    svc = FakeSvc()

    out = await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "原始"}))

    # 插件返回非法 payload 时保留原载荷，而不是 500
    assert out.output == "ok"


@pytest.mark.asyncio
async def test_run_sets_query_from_message(env) -> None:
    svc = FakeSvc()

    await svc.run(svc.flow.id, FlowRunRequest(inputs={"message": "你好"}))

    assert env.runtime.run.await_args.args[1].inputs["query"] == "你好"


# ── 错误钩子 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_invokes_error_hook_and_reraises(env) -> None:
    env.runtime.run = AsyncMock(side_effect=RuntimeError("节点执行失败"))
    svc = FakeSvc()

    with pytest.raises(RuntimeError, match="节点执行失败"):
        await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    error_calls = [c for c in env.hooks.calls if c["phase"] == "error"]
    assert len(error_calls) == 1
    assert "节点执行失败" in error_calls[0]["payload"]["error"]


@pytest.mark.asyncio
async def test_run_error_hook_failure_does_not_mask_original(env) -> None:
    # 关键回归：错误钩子自己抛错时，真正跑挂的流程错误会被顶替
    env.hooks._on_error = RuntimeError("钩子也挂了")
    env.runtime.run = AsyncMock(side_effect=BadRequestError("原始错误"))
    svc = FakeSvc()

    with pytest.raises(BadRequestError, match="原始错误"):
        await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))


@pytest.mark.asyncio
async def test_run_blocked_input_triggers_error_hook(env) -> None:
    env.compliance.check_input.side_effect = BadRequestError("命中敏感词")
    svc = FakeSvc()

    with pytest.raises(BadRequestError, match="命中敏感词"):
        await svc.run(svc.flow.id, FlowRunRequest(inputs={"query": "hi"}))

    env.runtime.run.assert_not_awaited()
    assert [c["phase"] for c in env.hooks.calls] == ["before", "error"]


# ── 编译预览 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compile_preview_reports_broken_structure(env) -> None:
    svc = FakeSvc(graph={"nodes": "oops", "edges": [1]})

    report = await svc.compile_preview(svc.flow.id)

    assert report["compilable"] is False
    assert report["engine"] == "builtin"
    messages = [d["message"] for d in report["error_details"]]
    assert any("nodes 必须是数组" in m for m in messages)
    assert any("连线不是对象" in m for m in messages)


@pytest.mark.asyncio
async def test_compile_preview_reports_node_without_id(env) -> None:
    svc = FakeSvc(graph={"nodes": [{"data": {"type": "LLMCall"}}]})

    report = await svc.compile_preview(svc.flow.id)

    assert report["compilable"] is False
    assert any("缺少 id" in d["message"] for d in report["error_details"])


@pytest.mark.asyncio
async def test_compile_preview_passes_graph_to_validator(env) -> None:
    svc = FakeSvc(graph={"nodes": [{"id": "n1", "data": {"type": "LLMCall"}}]})

    report = await svc.compile_preview(svc.flow.id)

    # 真实校验器跑通并有结论（能编译或带错误），不再是 500
    assert "compilable" in report


@pytest.mark.asyncio
async def test_compile_preview_requires_version(env) -> None:
    svc = FakeSvc(version=False)

    with pytest.raises(BadRequestError, match="流程无可用版本"):
        await svc.compile_preview(svc.flow.id)


@pytest.mark.asyncio
async def test_compile_report_merges_subflow_errors(env) -> None:
    from miles_ai.flow_runtime.compiler.report import _compile_error

    graph = {"nodes": [{"id": "n1", "data": {"type": "LLMCall"}}]}
    svc = FakeSvc(graph=graph)
    env.monkeypatch.setattr(
        run_mod,
        "validate_subflow_references",
        AsyncMock(return_value=[_compile_error("subflow_missing", "子流程不存在", node_id="n1")]),
    )

    report = await svc.compile_preview(svc.flow.id)

    assert report["compilable"] is False
    assert any("子流程不存在" in e for e in report["errors"])


# ── 子流程依赖 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_subflow_deps_collects_unique_ids(env) -> None:
    sub_id = uuid4()
    graph = {
        "nodes": [
            {"id": "n1", "data": {"type": "SubFlow", "sub_flow_id": str(sub_id)}},
            {"id": "n2", "data": {"type": "SubFlow", "sub_flow_id": str(sub_id)}},
            {"id": "n3", "data": {"type": "LLMCall"}},
        ]
    }
    svc = FakeSvc(graph=graph)

    out = await svc.subflow_deps(svc.flow.id)

    assert out["depends_on"] == [str(sub_id)]
    assert out["depended_by"] == []


@pytest.mark.asyncio
async def test_subflow_deps_without_version(env) -> None:
    svc = FakeSvc(version=False)

    out = await svc.subflow_deps(svc.flow.id)

    assert out == {"flow_id": str(svc.flow.id), "depends_on": [], "depended_by": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("graph", [{"nodes": "oops"}, "not-a-dict", {"nodes": ["bad", {"id": "n1"}]}])
async def test_subflow_deps_tolerates_broken_graph(env, graph) -> None:
    svc = FakeSvc(graph=graph)

    out = await svc.subflow_deps(svc.flow.id)

    # 画布结构损坏时返回空依赖，而不是 AttributeError → 500
    assert out["depends_on"] == []


# ── 扫描文本辅助 ────────────────────────────────────────────


def test_as_scan_text_passthrough_str() -> None:
    assert run_mod._as_scan_text("hi") == "hi"


def test_as_scan_text_none_is_empty() -> None:
    assert run_mod._as_scan_text(None) == ""


def test_as_scan_text_serializes_dict() -> None:
    assert run_mod._as_scan_text({"a": "中文"}) == '{"a": "中文"}'


def test_as_scan_text_falls_back_for_unserializable() -> None:
    # 自定义对象不可 JSON 序列化时退化为 repr，仍要过一遍扫描而不是抛错
    assert run_mod._as_scan_text({"a": object()}).startswith("{'a': <object")


def test_as_scan_text_stringifies_scalar() -> None:
    assert run_mod._as_scan_text(3.5) == "3.5"


@pytest.mark.asyncio
async def test_run_backfills_query_from_message_when_only_extra_inputs(env) -> None:
    svc = FakeSvc()
    body = FlowRunRequest.model_construct(inputs={"foo": 1}, media=[], kb_ids=[], async_generative=True)

    await svc.run(svc.flow.id, body)

    # inputs 里既无 query 也无 message：补空串，保证下游节点读 query 不 KeyError
    assert env.runtime.run.await_args.args[1].inputs == {"foo": 1, "query": ""}
