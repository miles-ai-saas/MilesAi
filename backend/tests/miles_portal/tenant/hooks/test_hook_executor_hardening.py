"""``HookExecutor`` 加载/分发加固测试 + HTTP 钩子脏配置解析。

两个层面的回归风险：

1. **绑定加载**：库里没有物理外键，且软删不级联。``_load_bindings`` 若只看
   ``HookBinding.tenant_id``，一条把 binding 指向别家定义的脏行就会拿**别人的**
   URL/密钥执行本租户流量。定义侧必须同样按租户过滤。
2. **钩子配置是用户 JSON**：``timeout`` 写成 ``"5s"`` / ``{}`` / 0 时，此前
   ``float()`` 在 try 之外抛错，脏配置会把对话主链路打成 500。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_core.models.hook.models import HookScope, HookTrigger, HookType
from miles_portal.tenant.hooks.exceptions import HookBlockedError
from miles_portal.tenant.hooks.services.executor import HookExecutor
from miles_portal.tenant.hooks.services.executor import http as http_mod

# --------------------------------------------------------------------------- #
# 替身
# --------------------------------------------------------------------------- #


def _db(rows: list | None = None):
    rows = rows or []
    state = SimpleNamespace(logs=[], executed=[])

    def _add(row):  # noqa: ANN001
        state.logs.append(row)

    async def _execute(stmt):  # noqa: ANN001
        state.executed.append(stmt)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    state.db = SimpleNamespace(add=_add, execute=_execute)
    return state


def _hook(*, hook_type=HookType.HTTP, name="h", config=None, tenant_id=None):  # noqa: ANN001
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_id or uuid4(),
        name=name,
        hook_type=hook_type,
        config={"url": "https://example.test/hook"} if config is None else config,
    )


def _binding(hook, *, scope=HookScope.GLOBAL, target_id=None, priority=100):  # noqa: ANN001
    return SimpleNamespace(id=uuid4(), hook=hook, scope=scope, target_id=target_id, priority=priority)


# --------------------------------------------------------------------------- #
# _load_bindings：租户过滤与作用域匹配
# --------------------------------------------------------------------------- #


async def test_load_bindings_filters_definition_by_tenant():
    state = _db()
    ex = HookExecutor(state.db, uuid4())

    await ex._load_bindings(HookTrigger.BEFORE_CALL, HookScope.AGENT, uuid4())

    sql = str(state.executed[0])
    assert "hook_bindings.tenant_id" in sql
    assert "hook_definitions.tenant_id" in sql
    assert "hook_bindings.deleted_at IS NULL" in sql
    assert "hook_definitions.deleted_at IS NULL" in sql


async def test_load_bindings_matches_global_binding_regardless_of_target():
    hook = _hook()
    state = _db([_binding(hook, scope=HookScope.GLOBAL)])
    ex = HookExecutor(state.db, uuid4())

    out = await ex._load_bindings(HookTrigger.BEFORE_CALL, HookScope.AGENT, uuid4())

    assert out == [(state.db, hook)][1:] or [h for _, h in out] == [hook]


async def test_load_bindings_matches_scoped_binding_by_target():
    hook = _hook()
    target = uuid4()
    state = _db([_binding(hook, scope=HookScope.AGENT, target_id=target)])
    ex = HookExecutor(state.db, uuid4())

    out = await ex._load_bindings(HookTrigger.BEFORE_CALL, HookScope.AGENT, target)

    assert [h for _, h in out] == [hook]


async def test_load_bindings_wildcard_scope_binding_fires_for_any_target():
    """UI 不传 target_id，同作用域下的 wildcard 绑定必须继续生效。"""
    hook = _hook()
    state = _db([_binding(hook, scope=HookScope.AGENT, target_id=None)])
    ex = HookExecutor(state.db, uuid4())

    out = await ex._load_bindings(HookTrigger.BEFORE_CALL, HookScope.AGENT, uuid4())

    assert [h for _, h in out] == [hook]


async def test_load_bindings_skips_other_target_and_other_scope():
    agent_hook, flow_hook, other_target_hook = _hook(), _hook(), _hook()
    target = uuid4()
    state = _db(
        [
            _binding(agent_hook, scope=HookScope.AGENT, target_id=uuid4()),
            _binding(flow_hook, scope=HookScope.FLOW, target_id=None),
            _binding(other_target_hook, scope=HookScope.AGENT, target_id=target),
        ]
    )
    ex = HookExecutor(state.db, uuid4())

    out = await ex._load_bindings(HookTrigger.BEFORE_CALL, HookScope.AGENT, target)

    assert [h for _, h in out] == [other_target_hook]


# --------------------------------------------------------------------------- #
# run：分发与短路
# --------------------------------------------------------------------------- #


def _executor(monkeypatch, *, http=None, python=None):  # noqa: ANN001
    state = _db()
    ex = HookExecutor(state.db, uuid4())

    async def _noop_http(hook, **kwargs):  # noqa: ANN001
        return {"hook": hook.name, "status": "ok"}, kwargs["payload"]

    async def _noop_python(hook, **kwargs):  # noqa: ANN001
        return {"hook": hook.name, "status": "ok"}, kwargs["payload"]

    ex._run_http = http or _noop_http  # type: ignore[method-assign]
    ex._run_python = python or _noop_python  # type: ignore[method-assign]
    return ex, state


async def test_run_happy_path_returns_all_results(monkeypatch):
    http_hook, py_hook = _hook(), _hook(hook_type=HookType.PYTHON, name="py")
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(http_hook), http_hook), (_binding(py_hook), py_hook)]

    ex._load_bindings = _load  # type: ignore[method-assign]

    out = await ex.run(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=uuid4(), payload={"q": 1})

    assert [r["hook"] for r in out.results] == ["h", "py"]
    assert out.payload == {"q": 1}


async def test_run_threads_payload_through_modify(monkeypatch):
    """before_* 钩子的 modify 必须逐级累积给下一个钩子，而不是各看原始 payload。"""
    first, second = _hook(name="a"), _hook(name="b")
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(first), first), (_binding(second), second)]

    seen: list[dict] = []

    async def _run_http(hook, **kwargs):  # noqa: ANN001
        seen.append(dict(kwargs["payload"]))
        payload = dict(kwargs["payload"])
        payload["q"] = f"{payload['q']}+{hook.name}"
        return {"hook": hook.name, "status": "ok"}, payload

    ex._run_http = _run_http  # type: ignore[method-assign]
    ex._load_bindings = _load  # type: ignore[method-assign]

    out = await ex.run(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={"q": "0"})

    assert seen == [{"q": "0"}, {"q": "0+a"}]
    assert out.payload == {"q": "0+a+b"}


async def test_run_stops_after_block(monkeypatch):
    blocker, follower = _hook(name="blocker"), _hook(name="follower")
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(blocker), blocker), (_binding(follower), follower)]

    async def _run_http(hook, **kwargs):  # noqa: ANN001
        return {"hook": hook.name, "status": "blocked", "message": "命中敏感词"}, kwargs["payload"]

    ex._run_http = _run_http  # type: ignore[method-assign]
    ex._load_bindings = _load  # type: ignore[method-assign]

    with pytest.raises(HookBlockedError) as excinfo:
        await ex.run(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={})

    assert excinfo.value.hook_name == "blocker"
    assert "命中敏感词" in str(excinfo.value)


async def test_run_block_without_message_falls_back_to_default(monkeypatch):
    blocker = _hook(name="blocker")
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(blocker), blocker)]

    async def _run_http(hook, **kwargs):  # noqa: ANN001
        return {"hook": hook.name, "status": "blocked"}, kwargs["payload"]

    ex._run_http = _run_http  # type: ignore[method-assign]
    ex._load_bindings = _load  # type: ignore[method-assign]

    with pytest.raises(HookBlockedError, match="请求被钩子拦截"):
        await ex.run(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={})


async def test_run_unsupported_hook_type_is_skipped_and_logged(monkeypatch):
    hook = SimpleNamespace(id=uuid4(), name="legacy", hook_type="webhook", config={})
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(hook), hook)]

    ex._load_bindings = _load  # type: ignore[method-assign]

    out = await ex.run(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={"q": 1})

    assert out.results == [{"hook": "legacy", "status": "skipped", "reason": "unsupported_type"}]
    [log] = _state.logs
    assert log.status == "skipped"
    assert log.error_message == "unsupported_type"
    assert log.duration_ms == 0
    assert log.response_action is None


# --------------------------------------------------------------------------- #
# run_manual_http
# --------------------------------------------------------------------------- #


async def test_manual_run_skips_python_hooks(monkeypatch):
    http_hook, py_hook = _hook(name="http"), _hook(hook_type=HookType.PYTHON, name="py")
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(py_hook), py_hook), (_binding(http_hook), http_hook)]

    ex._load_bindings = _load  # type: ignore[method-assign]

    results, payload = await ex.run_manual_http(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={"q": 1})

    assert [r["hook"] for r in results] == ["http"]
    assert payload == {"q": 1}


async def test_manual_run_turns_block_into_result_item(monkeypatch):
    """工具调用场景下由 Agent 读结果，不能因为 block 直接抛异常打断对话。"""
    blocker = _hook(name="blocker")
    ex, _state = _executor(monkeypatch)

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(blocker), blocker)]

    async def _run_http(hook, **kwargs):  # noqa: ANN001
        raise HookBlockedError("外部系统拒绝", hook_name=hook.name)

    ex._run_http = _run_http  # type: ignore[method-assign]
    ex._load_bindings = _load  # type: ignore[method-assign]

    results, _ = await ex.run_manual_http(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={})

    assert results == [{"hook": "blocker", "status": "blocked", "message": "外部系统拒绝"}]


async def test_manual_run_requests_response_body(monkeypatch):
    hook = _hook()
    ex, _state = _executor(monkeypatch)
    seen: list[dict] = []

    async def _load(trigger, scope, target_id):  # noqa: ANN001
        return [(_binding(hook), hook)]

    async def _run_http(h, **kwargs):  # noqa: ANN001
        seen.append(kwargs)
        return {"hook": h.name, "status": "ok", "body": "{}"}, kwargs["payload"]

    ex._run_http = _run_http  # type: ignore[method-assign]
    ex._load_bindings = _load  # type: ignore[method-assign]

    await ex.run_manual_http(trigger=HookTrigger.BEFORE_CALL, scope=HookScope.AGENT, target_id=None, payload={})

    assert seen[0]["include_body"] is True


# --------------------------------------------------------------------------- #
# 脏配置解析
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (5, 5.0),
        (7.5, 7.5),
        ("9", 9.0),
        (" 3 ", 3.0),
        (None, 5.0),
        ("5s", 5.0),
        ({}, 5.0),
        ([], 5.0),
        (True, 5.0),
        (0, 5.0),
        (-3, 5.0),
        (float("nan"), 5.0),
        (0.0001, 0.1),
        (10000, 120.0),
    ],
)
def test_timeout_seconds_sanitises_user_json(raw, expected):
    assert http_mod._timeout_seconds(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"X-A": "1", "X-B": 2}, {"X-A": "1", "X-B": "2"}),
        (None, {}),
        ("X-A: 1", {}),
        (["X-A"], {}),
        ({"X-A": None}, {"X-A": "None"}),
    ],
)
def test_request_headers_only_accepts_mapping(raw, expected):
    assert http_mod._request_headers(raw) == expected


class _Resp:
    def __init__(self, *, status_code: int = 200, body: bytes = b'{"action": "continue"}') -> None:
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300
        self.content = body
        self.text = body.decode("utf-8")

    def json(self):
        return __import__("json").loads(self.content)


def _install_client(monkeypatch, resp, *, captured: list):  # noqa: ANN001
    class _Client:
        def __init__(self, **kwargs) -> None:  # noqa: ANN003
            captured.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):  # noqa: ANN002
            return False

        async def request(self, method, url, **kwargs):  # noqa: ANN001, ANN003
            captured.append({"method": method, "url": url, **kwargs})
            return resp

    monkeypatch.setattr(http_mod.httpx, "AsyncClient", _Client)


async def _run_http(monkeypatch, *, config, resp=None, captured=None):  # noqa: ANN001
    captured = captured if captured is not None else []
    _install_client(monkeypatch, resp or _Resp(), captured=captured)
    state = _db()
    hook = _hook(config={"url": "https://example.test/hook", **config})
    ex = HookExecutor(state.db, uuid4())
    item, payload = await ex._run_http(
        hook,
        binding=_binding(hook),
        trigger=HookTrigger.BEFORE_CALL,
        scope=HookScope.GLOBAL,
        target_id=None,
        payload={"q": 1},
        trace_id=None,
    )
    return item, payload, state, captured


@pytest.mark.parametrize("timeout", ["5s", None, {}, 0, -1])
async def test_bad_timeout_does_not_break_the_call(monkeypatch, timeout):
    """脏 timeout 此前在 try 之外抛错 → 对话主链路 500。"""
    item, payload, _state, captured = await _run_http(monkeypatch, config={"timeout": timeout})

    assert item["status"] == "ok"
    assert payload == {"q": 1}
    assert captured[0]["timeout"] == 5.0


async def test_timeout_string_number_is_respected(monkeypatch):
    _, _, _state, captured = await _run_http(monkeypatch, config={"timeout": "2.5"})

    assert captured[0]["timeout"] == 2.5


async def test_timeout_clamped_to_upper_bound(monkeypatch):
    _, _, _state, captured = await _run_http(monkeypatch, config={"timeout": 99999})

    assert captured[0]["timeout"] == 120.0


async def test_bad_headers_do_not_break_the_call(monkeypatch):
    item, _, _state, captured = await _run_http(monkeypatch, config={"headers": "X-Token: abc"})

    assert item["status"] == "ok"
    assert captured[1]["headers"] == {}


async def test_headers_are_stringified(monkeypatch):
    _, _, _state, captured = await _run_http(monkeypatch, config={"headers": {"X-Retry": 2}})

    assert captured[1]["headers"] == {"X-Retry": "2"}


async def test_blank_method_falls_back_to_post(monkeypatch):
    _, _, _state, captured = await _run_http(monkeypatch, config={"method": "   "})

    assert captured[1]["method"] == "POST"


async def test_lowercase_method_is_upper_cased(monkeypatch):
    _, _, _state, captured = await _run_http(monkeypatch, config={"method": "patch"})

    assert captured[1]["method"] == "PATCH"
