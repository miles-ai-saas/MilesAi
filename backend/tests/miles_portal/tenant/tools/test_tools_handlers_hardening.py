"""内置 handler 的脏参数与出站故障收敛（``handlers.py``）。

覆盖的不是 happy path：
- calculator 收到 ``1+`` / ``10 % 3`` / ``1/0`` 必须回 400，而不是 500；
- http_request 的 method / timeout / params 来自模型，脏值不能冒成 500，
  目标不可达要转 502 可读错误；
- code_execution 的 timeout 常被写成 ``"30s"``，必须收敛并夹取；
- knowledge_search 的 ``limit`` 必须夹取上界，否则模型传 999999 会打爆向量库；
- ``_bound_kb_config`` 的注入字段可能被写成字符串/脏值。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from miles_common.exceptions import AppError, BadRequestError
from miles_portal.tenant.tools.handlers import handlers as mod

# --------------------------------------------------------------------------- #
# calculator
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_calculator_ok() -> None:
    assert await mod.handle_calculator({"expression": "1+2*3"}) == {"result": 7.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("expr", ["1+", "10 % 3", "1/0", "x+1"])
async def test_calculator_invalid_expression_is_400(expr: str) -> None:
    """过去未收录运算符抛 KeyError、除零抛 ZeroDivisionError → 直接 500。"""
    with pytest.raises(BadRequestError, match="表达式无效"):
        await mod.handle_calculator({"expression": expr})


@pytest.mark.asyncio
async def test_calculator_requires_expression() -> None:
    with pytest.raises(BadRequestError, match="需要 expression"):
        await mod.handle_calculator({})


@pytest.mark.asyncio
async def test_calculator_error_message_is_truncated() -> None:
    """错误文案回显表达式，超长输入不能把响应体撑大。"""
    with pytest.raises(BadRequestError) as excinfo:
        await mod.handle_calculator({"expression": "9" * 5000})
    assert len(excinfo.value.message) < 200


# --------------------------------------------------------------------------- #
# http_request
# --------------------------------------------------------------------------- #


class _FakeResponse:
    def __init__(self, *, status_code: int = 200, text: str = "ok") -> None:
        self.status_code = status_code
        self.text = text


class _FakeClient:
    """``httpx.AsyncClient`` 替身：记录入参，可注入异常。"""

    def __init__(self, *, error: Exception | None = None, response: _FakeResponse | None = None) -> None:
        self.init_kwargs: dict = {}
        self.error = error
        self.response = response or _FakeResponse()
        self.calls: list[dict] = []

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def request(self, method: str, url: str, **kwargs) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.error is not None:
            raise self.error
        return self.response


def _patch_client(monkeypatch, client: _FakeClient) -> None:  # noqa: ANN001
    def factory(**kwargs: object) -> _FakeClient:
        client.init_kwargs = dict(kwargs)
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_http_request_passes_timeout_and_query(monkeypatch) -> None:  # noqa: ANN001
    client = _FakeClient()
    _patch_client(monkeypatch, client)

    out = await mod.handle_http_request({"url": "https://api.example.com/x", "timeout": "5s", "params": {"a": "1"}})

    assert out == {"status_code": 200, "body": "ok"}
    assert client.init_kwargs["timeout"] == 10.0, "脏值回退默认 10s，而不是 float('5s') 抛错"
    call = client.calls[0]
    assert call["method"] == "GET"
    assert call["params"] == {"a": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected"), [(0, 1.0), (-3, 1.0), (9999, 60.0), ("2.5", 2.5)])
async def test_http_request_clamps_timeout(monkeypatch, raw: object, expected: float) -> None:  # noqa: ANN001
    client = _FakeClient()
    _patch_client(monkeypatch, client)

    await mod.handle_http_request({"url": "https://api.example.com/x", "timeout": raw})

    assert client.init_kwargs["timeout"] == expected


@pytest.mark.asyncio
async def test_http_request_rejects_dirty_method(monkeypatch) -> None:  # noqa: ANN001
    client = _FakeClient()
    _patch_client(monkeypatch, client)

    with pytest.raises(BadRequestError, match="method"):
        await mod.handle_http_request({"url": "https://api.example.com/x", "method": "GET /etc/passwd"})
    assert client.calls == []


@pytest.mark.asyncio
async def test_http_request_rejects_non_object_params(monkeypatch) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient())

    with pytest.raises(BadRequestError, match="params"):
        await mod.handle_http_request({"url": "https://api.example.com/x", "params": "a=1"})


@pytest.mark.asyncio
async def test_http_request_requires_url() -> None:
    with pytest.raises(BadRequestError, match="需要 url"):
        await mod.handle_http_request({})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ConnectError("boom"), "连接失败"),
        (httpx.ReadTimeout("slow"), "请求超时"),
    ],
)
async def test_http_request_maps_outbound_failure_to_502(monkeypatch, error: Exception, reason: str) -> None:  # noqa: ANN001
    """目标不可达是上游故障：给可读 502，而不是把 httpx 原文冒成 500。"""
    _patch_client(monkeypatch, _FakeClient(error=error))

    with pytest.raises(AppError) as excinfo:
        await mod.handle_http_request({"url": "https://api.example.com/x"})

    assert excinfo.value.status_code == 502
    assert reason in excinfo.value.message


@pytest.mark.asyncio
async def test_http_request_truncates_body(monkeypatch) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient(response=_FakeResponse(text="x" * 5000)))

    out = await mod.handle_http_request({"url": "https://api.example.com/x"})

    assert len(out["body"]) == 4000


# --------------------------------------------------------------------------- #
# code_execution
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_code_execution_clamps_dirty_limits(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake_exec(code, *, timeout_sec, max_memory_mb):  # noqa: ANN001, ANN202
        seen.update(code=code, timeout_sec=timeout_sec, max_memory_mb=max_memory_mb)
        return {"exit_code": 0}

    monkeypatch.setattr(mod, "execute_code", fake_exec)

    await mod.handle_code_execution({"code": "print(1)", "timeout": "30s", "memory": 1})

    assert seen["code"] == "print(1)"
    assert seen["timeout_sec"] == mod.DEFAULT_TIMEOUT_SEC, "脏 timeout 回退默认值，而不是 int('30s') 抛错"
    assert seen["max_memory_mb"] == 64, "内存下夹取"


@pytest.mark.asyncio
async def test_code_execution_clamps_upper_bounds(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake_exec(code, *, timeout_sec, max_memory_mb):  # noqa: ANN001, ANN202
        seen.update(timeout_sec=timeout_sec, max_memory_mb=max_memory_mb)
        return {}

    monkeypatch.setattr(mod, "execute_code", fake_exec)

    await mod.handle_code_execution({"code": "x", "timeout": 9999, "memory": 99999})

    assert seen == {"timeout_sec": 120, "max_memory_mb": 512}


@pytest.mark.asyncio
async def test_code_execution_coerces_non_string_code(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake_exec(code, *, timeout_sec, max_memory_mb):  # noqa: ANN001, ANN202
        seen["code"] = code
        return {}

    monkeypatch.setattr(mod, "execute_code", fake_exec)

    await mod.handle_code_execution({"code": None})

    assert seen["code"] == ""


# --------------------------------------------------------------------------- #
# knowledge_search
# --------------------------------------------------------------------------- #


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())


def _patch_retrieval(monkeypatch) -> dict:  # noqa: ANN001
    seen: dict = {}

    async def fake_retrieve(query, *, tenant_id, kb_ids, db, top_k, bindings):  # noqa: ANN001, ANN202
        seen.update(query=query, kb_ids=kb_ids, top_k=top_k)
        return [{"id": "h1"}]

    monkeypatch.setattr(mod, "retrieve_hits", fake_retrieve)
    monkeypatch.setattr(mod, "build_kb_retrieval_bindings", lambda: MagicMock())
    return seen


@pytest.mark.asyncio
async def test_knowledge_search_clamps_top_k(monkeypatch) -> None:  # noqa: ANN001
    seen = _patch_retrieval(monkeypatch)

    out = await mod.handle_knowledge_search({"query": "q", "kb_id": "kb1", "limit": 999999}, db=AsyncMock(), ctx=_ctx())

    assert seen["top_k"] == mod.MAX_KNOWLEDGE_TOP_K
    assert out["hit_count"] == 1
    assert out["kb_ids"] == ["kb1"]


@pytest.mark.asyncio
async def test_knowledge_search_dirty_limit_falls_back_to_bound(monkeypatch) -> None:  # noqa: ANN001
    seen = _patch_retrieval(monkeypatch)

    async def fake_bound(db, agent_id):  # noqa: ANN001, ANN202
        return ["kb-bound"], 7

    monkeypatch.setattr(mod, "_bound_kb_config", fake_bound)

    await mod.handle_knowledge_search({"query": "q", "limit": "abc"}, db=AsyncMock(), ctx=_ctx(), agent_id=uuid4())

    assert seen["top_k"] == 7
    assert seen["kb_ids"] == ["kb-bound"]


@pytest.mark.asyncio
async def test_knowledge_search_requires_query() -> None:
    with pytest.raises(BadRequestError, match="query"):
        await mod.handle_knowledge_search({}, db=AsyncMock(), ctx=_ctx())


@pytest.mark.asyncio
async def test_knowledge_search_requires_scope(monkeypatch) -> None:  # noqa: ANN001
    async def fake_bound(db, agent_id):  # noqa: ANN001, ANN202
        return [], None

    monkeypatch.setattr(mod, "_bound_kb_config", fake_bound)

    with pytest.raises(BadRequestError, match="kb_id"):
        await mod.handle_knowledge_search({"query": "q"}, db=AsyncMock(), ctx=_ctx())


# --------------------------------------------------------------------------- #
# _resolve_kb_ids / _bound_kb_config
# --------------------------------------------------------------------------- #


def test_resolve_kb_ids_accepts_str_and_dedupes() -> None:
    assert mod._resolve_kb_ids({"kb_ids": " kb1, kb2 ,kb1", "kb_id": "kb3"}) == ["kb1", "kb2", "kb3"]


def test_resolve_kb_ids_accepts_list_and_ignores_other_types() -> None:
    assert mod._resolve_kb_ids({"kb_ids": ["a", " a ", 3]}) == ["a", "3"]
    assert mod._resolve_kb_ids({"kb_ids": 123}) == []


@pytest.mark.asyncio
async def test_bound_kb_config_without_agent() -> None:
    assert await mod._bound_kb_config(AsyncMock(), None) == ([], None)


@pytest.mark.asyncio
async def test_bound_kb_config_missing_agent() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    assert await mod._bound_kb_config(db, uuid4()) == ([], None)


@pytest.mark.asyncio
async def test_bound_kb_config_reads_injected_fields() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(config={"_bound_kb_ids": "kb1", "_bound_kb_top_k": "9999"}, knowledge_bases=[]))

    kb_ids, top_k = await mod._bound_kb_config(db, uuid4())

    assert kb_ids == ["kb1"]
    assert top_k == mod.MAX_KNOWLEDGE_TOP_K


@pytest.mark.asyncio
async def test_bound_kb_config_falls_back_to_db_kbs() -> None:
    db = AsyncMock()
    db.get = AsyncMock(
        return_value=SimpleNamespace(
            config={"_bound_kb_ids": [], "_bound_kb_top_k": "abc"},
            knowledge_bases=[SimpleNamespace(id="kb-a"), SimpleNamespace(id="kb-b")],
        )
    )

    kb_ids, top_k = await mod._bound_kb_config(db, uuid4())

    assert kb_ids == ["kb-a", "kb-b"]
    assert top_k is None, "脏 top_k 视为未设置"


@pytest.mark.asyncio
async def test_bound_kb_config_tolerates_non_dict_config() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(config=["not", "a", "dict"], knowledge_bases=[]))

    assert await mod._bound_kb_config(db, uuid4()) == ([], None)


@pytest.mark.asyncio
async def test_bound_kb_config_tolerates_non_sequence_ids() -> None:
    db = AsyncMock()
    db.get = AsyncMock(
        return_value=SimpleNamespace(
            config={"_bound_kb_ids": {"a": 1}},
            knowledge_bases=[SimpleNamespace(id="kb-a")],
        )
    )

    kb_ids, top_k = await mod._bound_kb_config(db, uuid4())

    assert kb_ids == ["kb-a"], "非序列脏值降级为空列表，回退到 DB 绑定"
    assert top_k is None


# --------------------------------------------------------------------------- #
# 其余 handler 的委托与参数兜底
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_current_datetime_rejects_bad_timezone() -> None:
    with pytest.raises(BadRequestError, match="无效时区"):
        await mod.handle_get_current_datetime({"timezone": "Bad/Zone"})


@pytest.mark.asyncio
async def test_get_current_datetime_accepts_alias() -> None:
    out = await mod.handle_get_current_datetime({"tz": "Asia/Shanghai"})
    assert out["timezone"] == "Asia/Shanghai"


@pytest.mark.asyncio
async def test_skill_read_reference_delegates(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake(db, ctx, params, *, bound_skill_ids=None):  # noqa: ANN001, ANN202
        seen.update(params=params, bound=bound_skill_ids)
        return {"text": "t"}

    monkeypatch.setattr(mod, "skill_read_reference", fake)

    out = await mod.handle_skill_read_reference({"path": "a.md"}, db=AsyncMock(), ctx=_ctx(), bound_skill_ids=[uuid4()])

    assert out == {"text": "t"}
    assert seen["params"] == {"path": "a.md"}


@pytest.mark.asyncio
async def test_run_flow_once_normalizes_inputs(monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.tools.services import flow_once as flow_once_mod

    seen: dict = {}

    async def fake(db, ctx, *, flow_id, inputs, timeout_sec):  # noqa: ANN001, ANN202
        seen.update(flow_id=flow_id, inputs=inputs, timeout=timeout_sec)
        return {"status": "ok"}

    monkeypatch.setattr(flow_once_mod, "run_published_flow_once", fake)

    out = await mod.handle_run_flow_once(
        {"flow_id": "f1", "inputs": ["bad"], "query": "q", "timeout_sec": 5},
        db=AsyncMock(),
        ctx=_ctx(),
    )

    assert out == {"status": "ok"}
    assert seen["inputs"] == {"query": "q"}, "非 dict inputs 归一化为空，再注入 query"
    assert seen["timeout"] == 5


@pytest.mark.asyncio
async def test_run_flow_once_keeps_explicit_query_input(monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.tools.services import flow_once as flow_once_mod

    seen: dict = {}

    async def fake(db, ctx, *, flow_id, inputs, timeout_sec):  # noqa: ANN001, ANN202
        seen.update(inputs=inputs)
        return {}

    monkeypatch.setattr(flow_once_mod, "run_published_flow_once", fake)

    await mod.handle_run_flow_once({"inputs": {"query": "keep"}, "query": "drop"}, db=AsyncMock(), ctx=_ctx())

    assert seen["inputs"] == {"query": "keep"}


@pytest.mark.asyncio
async def test_invoke_tenant_hook_normalizes_payload(monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.tools.services import hook_once as hook_once_mod

    seen: dict = {}

    async def fake(db, ctx, *, trigger, scope, target_id, payload):  # noqa: ANN001, ANN202
        seen.update(trigger=trigger, scope=scope, target_id=target_id, payload=payload)
        return {"fired": 1}

    monkeypatch.setattr(hook_once_mod, "run_registered_http_hooks", fake)

    out = await mod.handle_invoke_tenant_hook(
        {"trigger": "manual", "scope": "tenant", "payload": "bad", "query": "q"},
        db=AsyncMock(),
        ctx=_ctx(),
    )

    assert out == {"fired": 1}
    assert seen["payload"] == {"query": "q"}, "非 dict payload 归一化为空，再注入 query"


@pytest.mark.asyncio
async def test_list_attachments_delegates(monkeypatch) -> None:  # noqa: ANN001
    from miles_portal.tenant.tools.services import list_attachments as list_mod

    seen: dict = {}

    async def fake(db, ctx, params, *, agent_id=None):  # noqa: ANN001, ANN202
        seen.update(params=params, agent_id=agent_id)
        return {"items": []}

    monkeypatch.setattr(list_mod, "list_scoped_attachments", fake)
    agent_id = uuid4()

    out = await mod.handle_list_attachments({"size": 5}, db=AsyncMock(), ctx=_ctx(), agent_id=agent_id)

    assert out == {"items": []}
    assert seen == {"params": {"size": 5}, "agent_id": agent_id}


@pytest.mark.asyncio
async def test_skill_run_script_defaults_actor_to_ctx(monkeypatch) -> None:  # noqa: ANN001
    seen: dict = {}

    async def fake(db, ctx, params, *, bound_skill_ids=None, actor_user_id=None):  # noqa: ANN001, ANN202
        seen.update(bound=bound_skill_ids, actor=actor_user_id)
        return {"ok": True}

    monkeypatch.setattr(mod, "skill_run_script", fake)
    ctx = _ctx()

    out = await mod.handle_skill_run_script({"path": "s.py"}, db=AsyncMock(), ctx=ctx)

    assert out == {"ok": True}
    assert seen["actor"] == ctx.user_id, "未显式传 actor 时回落到 ctx.user_id"
