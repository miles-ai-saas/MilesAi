"""``user_memory_extract`` 加固测试：模型输出不可信，且写错就是**静默丢/清记忆**。

锁定的行为：
- 厂商返回 ``None`` / 非字符串 / 截断 JSON 时不得抛异常（否则 Celery 反复重试，
  而重试窗口里的对话快照已不可复现）；
- 本轮对话为空时直接跳过：让模型「看着空白对话」输出空串会把已有记忆整条清掉；
- 模型没吐出任何可用字段时返回 ``no_content`` 并告警，不再伪报 ``ok``；
- 现有记忆拼进提示前截断，避免把本轮对话挤出上下文窗口。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from miles_portal.tenant.agents.services import user_memory_extract as mod

# --------------------------------------------------------------------------- #
# parse_memory_json
# --------------------------------------------------------------------------- #


def test_parse_plain_json_keeps_only_known_kinds():
    assert mod.parse_memory_json('{"summary": "喜欢猫", "preference": "简洁", "evil": "x"}') == {
        "summary": "喜欢猫",
        "preference": "简洁",
    }


def test_parse_fenced_json():
    raw = '好的：\n```json\n{"summary": "在做一个 RAG 项目"}\n```\n'
    assert mod.parse_memory_json(raw) == {"summary": "在做一个 RAG 项目"}


def test_parse_fenced_without_language_tag():
    assert mod.parse_memory_json('```\n{"preference": "中文"}\n```') == {"preference": "中文"}


def test_parse_result_with_no_newline_after_fence_info_string():
    """超长单行输出（无换行）也要能剥掉围栏。"""
    raw = '```json{"summary":"a"}```'
    assert mod.parse_memory_json(raw) == {"summary": "a"}


def test_parse_null_value_means_clear():
    assert mod.parse_memory_json('{"summary": null}') == {"summary": ""}


def test_parse_empty_string_means_clear():
    assert mod.parse_memory_json('{"summary": ""}') == {"summary": ""}


def test_parse_present_kind_absent_from_output_is_untouched():
    """只返回出现的 kind —— 未出现的字段不得被当成「清除」。"""
    assert mod.parse_memory_json('{"preference": "英文" }') == {"preference": "英文"}


@pytest.mark.parametrize("raw", ["", "   ", "\n\t "])
def test_parse_blank_returns_empty(raw):
    assert mod.parse_memory_json(raw) == {}


@pytest.mark.parametrize("raw", [None, 0, 12, b'{"summary":"x"}', [], {}])
def test_parse_non_string_returns_empty(raw):
    """厂商超时/被截断时会回 None 或非字符串；此前 ``raw.strip()`` 直接 AttributeError。"""
    assert mod.parse_memory_json(raw) == {}


@pytest.mark.parametrize("raw", ["not json", '{"summary":', "```json\n{oops}\n```", "[]", '"str"', "null", "123"])
def test_parse_malformed_returns_empty(raw):
    assert mod.parse_memory_json(raw) == {}


def test_parse_drops_non_string_values():
    """``{"summary": {"nested": 1}}`` 不能把 dict 写进记忆行。"""
    assert mod.parse_memory_json('{"summary": {"a": 1}, "preference": "简洁"}') == {"preference": "简洁"}


def test_parse_truncates_long_values():
    raw = '{"summary": "' + ("x" * 5000) + '"}'
    out = mod.parse_memory_json(raw)
    assert len(out["summary"]) == mod.MEMORY_VALUE_MAX_LEN


def test_parse_strips_surrounding_whitespace():
    assert mod.parse_memory_json('{"summary": "  喜欢猫  "}') == {"summary": "喜欢猫"}


# --------------------------------------------------------------------------- #
# _format_existing
# --------------------------------------------------------------------------- #


def test_format_existing_empty_rows():
    assert mod._format_existing([]) == "（无）"


def test_format_existing_skips_blank_content():
    rows = [SimpleNamespace(kind="summary", content="  "), SimpleNamespace(kind="preference", content="简洁")]
    assert mod._format_existing(rows) == "preference: 简洁"


def test_format_existing_truncates():
    rows = [SimpleNamespace(kind="summary", content="x" * 5000)]
    text = mod._format_existing(rows)
    assert len(text) == mod.EXISTING_MEMORY_MAX_CHARS + 1
    assert text.endswith("…")


# --------------------------------------------------------------------------- #
# extract_user_memory_async
# --------------------------------------------------------------------------- #


class _FakeSession:
    def __init__(self, agent) -> None:  # noqa: ANN001
        self._agent = agent
        self.commits = 0
        self.executed = 0

    async def execute(self, stmt):  # noqa: ANN001
        self.executed += 1
        return SimpleNamespace(scalar_one_or_none=lambda: self._agent)

    async def commit(self) -> None:
        self.commits += 1


class _FakeMemoryService:
    instances: list[_FakeMemoryService] = []

    def __init__(self, db, ctx) -> None:  # noqa: ANN001
        self.db = db
        self.ctx = ctx
        self.existing: list = []
        self.upserts: list[dict] = []
        _FakeMemoryService.instances.append(self)

    async def list_for_user(self, *, agent_id, user_id):  # noqa: ANN001
        self.listed = (agent_id, user_id)
        return self.existing

    async def upsert(self, **kwargs):  # noqa: ANN001
        self.upserts.append(kwargs)
        return SimpleNamespace(**kwargs)


@pytest.fixture
def env(monkeypatch):
    _FakeMemoryService.instances = []
    records = SimpleNamespace(
        agent=None,
        session=None,
        raw="{}",
        model=None,
        resolve_calls=[],
        invoke_calls=[],
        sink_calls=[],
        session_opened=0,
    )

    def _session_factory():
        records.session_opened += 1

        class _Ctx:
            async def __aenter__(self):
                records.session = _FakeSession(records.agent)
                return records.session

            async def __aexit__(self, *exc):  # noqa: ANN002
                return False

        return _Ctx()

    async def _resolve(db, model, tid):  # noqa: ANN001
        records.resolve_calls.append((db, model, tid))
        return records.model or SimpleNamespace(name="m")

    async def _invoke(model, messages, **kwargs):  # noqa: ANN001
        records.invoke_calls.append(SimpleNamespace(model=model, messages=messages, kwargs=kwargs))
        return records.raw

    def _sink(**kwargs):  # noqa: ANN001
        records.sink_calls.append(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(mod, "AsyncSessionLocal", _session_factory)
    monkeypatch.setattr(mod, "UserMemoryService", _FakeMemoryService)
    monkeypatch.setattr(mod, "resolve_model_for_invoke", _resolve)
    monkeypatch.setattr(mod, "ainvoke_chat", _invoke)
    monkeypatch.setattr(mod, "ChatUsageSink", _sink)
    env.records = records
    return records


def _agent(**overrides):  # noqa: ANN001
    base = dict(
        id=uuid4(),
        tenant_id=uuid4(),
        config={"user_memory": {"enabled": True}},
        model_config=SimpleNamespace(name="m"),
        deleted_at=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


async def _run(agent, *, user_text="你好", assistant_text="你好呀", trace_id=None):  # noqa: ANN001
    return await mod.extract_user_memory_async(
        tenant_id=str(agent.tenant_id),
        user_id=str(uuid4()),
        agent_id=str(agent.id),
        user_text=user_text,
        assistant_text=assistant_text,
        trace_id=trace_id,
    )


async def test_empty_conversation_skips_without_touching_db(env):
    agent = _agent()
    env.agent = agent

    assert await _run(agent, user_text="", assistant_text="  ") == "skipped"
    assert env.session_opened == 0


async def test_missing_agent_skips(env):
    env.agent = None

    assert await _run(_agent()) == "skipped"


async def test_soft_deleted_agent_skips(env):
    agent = _agent(deleted_at="2026-01-01")
    env.agent = agent

    assert await _run(agent) == "skipped"


@pytest.mark.parametrize("config", [{}, {"user_memory": {"enabled": False}}, {"user_memory": "yes"}, None])
async def test_memory_disabled_skips(env, config):
    agent = _agent(config=config)
    env.agent = agent

    assert await _run(agent) == "skipped"


async def test_agent_without_model_returns_no_model(env):
    agent = _agent(model_config=None)
    env.agent = agent

    assert await _run(agent) == "no_model"
    assert env.invoke_calls == []


async def test_happy_path_upserts_every_parsed_kind(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "在做一个 RAG 项目", "preference": "中文"}'

    assert await _run(agent, trace_id="trace-1") == "ok"

    svc = _FakeMemoryService.instances[-1]
    # MEMORY_KINDS 是 frozenset，遍历顺序不保证，按 kind 排序后比对
    assert sorted((u["kind"], u["content"]) for u in svc.upserts) == [
        ("preference", "中文"),
        ("summary", "在做一个 RAG 项目"),
    ]
    assert all(u["tenant_id"] == agent.tenant_id and u["agent_id"] == agent.id for u in svc.upserts)
    assert all(u["source_trace_id"] == "trace-1" for u in svc.upserts)


async def test_clear_instruction_is_passed_through_as_empty_string(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"preference": ""}'

    assert await _run(agent) == "ok"

    svc = _FakeMemoryService.instances[-1]
    assert svc.upserts == [
        {
            "tenant_id": agent.tenant_id,
            "user_id": svc.listed[1],
            "agent_id": agent.id,
            "kind": "preference",
            "content": "",
            "source_trace_id": None,
        }
    ]


async def test_worker_context_is_superuser_without_business_permissions(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'

    await _run(agent)

    ctx = _FakeMemoryService.instances[-1].ctx
    assert ctx.tenant_id == agent.tenant_id
    assert ctx.username == "memory-worker"
    assert ctx.is_superuser is True
    assert ctx.permissions == frozenset()


async def test_unparseable_model_output_returns_no_content_and_warns(env, caplog):
    agent = _agent()
    env.agent = agent
    env.raw = "抱歉，我无法完成。"

    with caplog.at_level("WARNING"):
        assert await _run(agent) == "no_content"

    assert "未解析出任何字段" in caplog.text
    svc = _FakeMemoryService.instances[-1]
    assert svc.upserts == []
    # 没有可写内容时不得多一次 commit（此前会照常 commit 并上报 ok）
    assert env.session.commits == 1


async def test_none_model_output_does_not_raise(env, caplog):
    agent = _agent()
    env.agent = agent
    env.raw = None

    with caplog.at_level("WARNING"):
        assert await _run(agent) == "no_content"

    assert "None" in caplog.text


async def test_llm_called_after_commit_releases_connection(env):
    """先 commit 再打厂商：避免一次 LLM 往返把数据库连接攥住。"""
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'

    await _run(agent)

    assert env.session.commits == 2  # 释放连接一次、落库一次
    assert len(env.invoke_calls) == 1


async def test_prompt_contains_existing_memory_and_bounded_conversation(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'
    existing_svc_rows = [SimpleNamespace(kind="preference", content="喜欢简短回答")]

    original_init = _FakeMemoryService.__init__

    def _init(self, db, ctx):  # noqa: ANN001
        original_init(self, db, ctx)
        self.existing = existing_svc_rows

    _FakeMemoryService.__init__ = _init
    try:
        await _run(agent, user_text="u" * 5000, assistant_text="a" * 5000)
    finally:
        _FakeMemoryService.__init__ = original_init

    prompt = env.invoke_calls[0].messages[0]["content"]
    assert "preference: 喜欢简短回答" in prompt
    assert "u" * 2001 not in prompt
    assert "a" * 2001 not in prompt


async def test_temperature_is_low_for_deterministic_extraction(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'

    await _run(agent)

    assert env.invoke_calls[0].kwargs["temperature"] == 0.1


async def test_usage_sink_is_scoped_to_tenant_and_agent(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'

    await _run(agent)

    sink = env.sink_calls[0]
    assert sink["tenant_id"] == agent.tenant_id
    assert sink["source_id"] == agent.id
    assert env.invoke_calls[0].kwargs["usage_sink"] is not None


async def test_resolve_receives_agent_model_config_and_tenant(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'

    await _run(agent)

    _, model, tid = env.resolve_calls[0]
    assert model is agent.model_config
    assert tid == agent.tenant_id == UUID(str(agent.tenant_id))


async def test_existing_memory_is_read_for_the_same_user(env):
    agent = _agent()
    env.agent = agent
    env.raw = '{"summary": "x"}'

    await _run(agent)

    svc = _FakeMemoryService.instances[-1]
    assert svc.listed[0] == agent.id
