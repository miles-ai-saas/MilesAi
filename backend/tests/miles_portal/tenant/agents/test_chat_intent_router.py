"""对话主路径独立意图识别层。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_portal.tenant.agents.services.intent_router import (
    build_capability_catalog,
    chat_intent_router_enabled,
    parse_chat_intent,
    pick_top_level_route,
    recognize_chat_intent,
    should_skip_published_flow,
)

TENANT = uuid4()


def test_parse_chat_intent_from_json():
    intent, reason = parse_chat_intent('{"intent":"rag","reason":"查库"}')
    assert intent == "rag"
    assert reason == "查库"


def test_parse_chat_intent_fenced_and_invalid():
    intent, _ = parse_chat_intent('```json\n{"intent":"tools"}\n```')
    assert intent == "tools"
    assert parse_chat_intent("not-json")[0] == "auto"
    assert parse_chat_intent('{"intent":"evil"}')[0] == "auto"


def test_chat_intent_router_enabled():
    assert chat_intent_router_enabled(SimpleNamespace(config={})) is False
    assert chat_intent_router_enabled(SimpleNamespace(config={"chat_intent_router": {"enabled": True}})) is True


def test_build_capability_catalog_and_pick_route():
    catalog = build_capability_catalog(
        has_model=True,
        has_kb=True,
        tools_enabled=True,
        has_flow=True,
        has_subagents=True,
        has_a2a_peers=True,
    )
    intents = {c["intent"] for c in catalog}
    assert intents >= {"direct", "rag", "tools", "flow", "subagent", "a2a", "auto"}

    assert pick_top_level_route(preferred="rag", has_bindings=True, has_peer_refs=True) == "local"
    assert pick_top_level_route(preferred="subagent", has_bindings=True, has_peer_refs=False) == "subagent"
    assert pick_top_level_route(preferred="a2a", has_bindings=True, has_peer_refs=True) == "a2a_augmented"
    assert pick_top_level_route(preferred="auto", has_bindings=True, has_peer_refs=False) == "subagent"
    assert pick_top_level_route(preferred="auto", has_bindings=False, has_peer_refs=True) == "a2a_augmented"
    assert should_skip_published_flow("tools") is True
    assert should_skip_published_flow("flow") is False


@pytest.mark.asyncio
async def test_recognize_chat_intent_calls_llm():
    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    catalog = build_capability_catalog(
        has_model=True,
        has_kb=True,
        tools_enabled=False,
        has_flow=False,
        has_subagents=False,
        has_a2a_peers=False,
    )
    db = AsyncMock()
    model = MagicMock()

    with (
        patch(
            "miles_portal.tenant.agents.services.intent_router.resolve_model_for_invoke",
            new=AsyncMock(return_value=model),
        ),
        patch(
            "miles_portal.tenant.agents.services.intent_router.ainvoke_chat",
            new=AsyncMock(return_value='{"intent":"rag","reason":"kb"}'),
        ),
    ):
        intent, meta = await recognize_chat_intent(
            agent,
            "公司制度是什么",
            catalog=catalog,
            db=db,
            tenant_id=uuid4(),
            model_override=agent.model_config,
        )
    assert intent == "rag"
    assert meta["intent"] == "rag"
    assert meta["engine"] == "intent_llm"


# ── 解析容错 ──────────────────────────────────────────────────


def test_chat_intent_router_config_normalizes():
    from miles_portal.tenant.agents.services.intent_router import chat_intent_router_config

    assert chat_intent_router_config(SimpleNamespace(config={})) == {"enabled": False, "model_config_id": None}
    assert chat_intent_router_config(SimpleNamespace(config={"chat_intent_router": "on"})) == {
        "enabled": False,
        "model_config_id": None,
    }
    cfg = chat_intent_router_config(SimpleNamespace(config={"chat_intent_router": {"enabled": 1, "model_config_id": "  abc  "}}))
    assert cfg == {"enabled": True, "model_config_id": "abc"}


def test_parse_chat_intent_skips_echoed_catalog():
    """模型先复述目录、再给结论时，早先的贪婪正则会截出非法片段。"""
    raw = '可用：{"intent":"direct"} {"intent":"tools"} {"intent":"rag","reason":"要查库"}'
    intent, reason = parse_chat_intent(raw)
    # 复述目录的对象只有 intent；带 reason 的才是结论
    assert intent == "rag"
    assert reason == "要查库"


def test_parse_chat_intent_handles_braces_in_reason():
    intent, reason = parse_chat_intent('{"intent":"rag","reason":"用户问 {制度} 相关内容"}')
    assert intent == "rag"
    assert "{制度}" in (reason or "")


def test_parse_chat_intent_ignores_objects_without_intent():
    from miles_portal.tenant.agents.services.intent_router import _pick_intent_object

    assert _pick_intent_object('{"foo":1} trailing') is None
    assert _pick_intent_object('前言 {"foo":1} 中间 {"intent":"flow"}') == {"intent": "flow"}
    assert _pick_intent_object("") is None
    assert _pick_intent_object('{"intent":"a"} {"intent":"b","reason":"r"}') == {"intent": "b", "reason": "r"}


def test_parse_chat_intent_trims_reason_and_normalizes_intent():
    assert parse_chat_intent('{"intent":"  RAG  ","reason":"  查库  "}') == ("rag", "查库")
    assert parse_chat_intent('{"intent":"rag","reason":null}') == ("rag", None)
    assert parse_chat_intent('{"intent":null}') == ("auto", None)


# ── 模型解析 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_intent_model_prefers_configured_row():
    from miles_portal.tenant.agents.services.intent_router import resolve_intent_model

    mid = uuid4()
    row = SimpleNamespace(id=mid, tenant_id=TENANT)
    db = AsyncMock()
    db.get = AsyncMock(return_value=row)
    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={"chat_intent_router": {"model_config_id": str(mid)}})

    assert await resolve_intent_model(db, agent, tenant_id=TENANT) is row


@pytest.mark.asyncio
async def test_resolve_intent_model_accepts_builtin_row():
    from miles_portal.tenant.agents.services.intent_router import resolve_intent_model

    mid = uuid4()
    row = SimpleNamespace(id=mid, tenant_id=None)
    db = AsyncMock()
    db.get = AsyncMock(return_value=row)
    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={"chat_intent_router": {"model_config_id": str(mid)}})

    assert await resolve_intent_model(db, agent, tenant_id=TENANT) is row


@pytest.mark.asyncio
async def test_resolve_intent_model_rejects_foreign_tenant_and_soft_deleted():
    """回归：``db.get`` 按主键直取，曾把别家租户的模型（含加密 Key）读进内存。"""
    from miles_portal.tenant.agents.services.intent_router import resolve_intent_model

    fallback = object()
    for row in (
        SimpleNamespace(id=uuid4(), tenant_id=uuid4(), deleted_at=None),
        SimpleNamespace(id=uuid4(), tenant_id=TENANT, deleted_at=object()),
    ):
        db = AsyncMock()
        db.get = AsyncMock(return_value=row)
        agent = SimpleNamespace(
            id=uuid4(),
            model_config=fallback,
            config={"chat_intent_router": {"model_config_id": str(row.id)}},
        )
        assert await resolve_intent_model(db, agent, tenant_id=TENANT) is fallback


@pytest.mark.asyncio
async def test_resolve_intent_model_falls_back_on_bad_or_missing_id():
    from miles_portal.tenant.agents.services.intent_router import resolve_intent_model

    fallback = object()
    for mid in ("not-a-uuid", None, {"nested": 1}):
        db = AsyncMock()
        agent = SimpleNamespace(id=uuid4(), model_config=fallback, config={"chat_intent_router": {"model_config_id": mid}})
        assert await resolve_intent_model(db, agent, tenant_id=TENANT) is fallback

    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    agent = SimpleNamespace(
        id=uuid4(),
        model_config=fallback,
        config={"chat_intent_router": {"model_config_id": str(uuid4())}},
    )
    assert await resolve_intent_model(db, agent, tenant_id=TENANT) is fallback


# ── 识别主流程 ────────────────────────────────────────────────


def _catalog(**kw):
    defaults = {
        "has_model": True,
        "has_kb": True,
        "tools_enabled": False,
        "has_flow": False,
        "has_subagents": False,
        "has_a2a_peers": False,
    }
    return build_capability_catalog(**{**defaults, **kw})


@pytest.mark.asyncio
async def test_recognize_returns_auto_without_db():
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    intent, meta = await recognize_chat_intent(agent, "问", catalog=_catalog(), db=None, tenant_id=uuid4())
    assert intent == "auto"
    assert meta["empty_reason"] == "no_db"


@pytest.mark.asyncio
async def test_recognize_returns_auto_without_model():
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=None, config={})
    intent, meta = await recognize_chat_intent(agent, "问", catalog=_catalog(), db=AsyncMock(), tenant_id=uuid4())
    assert intent == "auto"
    assert meta["empty_reason"] == "no_model"


@pytest.mark.asyncio
async def test_recognize_returns_auto_when_only_auto_in_catalog():
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    intent, meta = await recognize_chat_intent(
        agent,
        "问",
        catalog=[{"intent": "auto", "desc": "x"}],
        db=AsyncMock(),
        tenant_id=uuid4(),
    )
    assert intent == "auto"
    assert meta["empty_reason"] == "no_capabilities"


@pytest.mark.asyncio
async def test_recognize_ignores_dirty_catalog_entries():
    """目录项非 dict / 缺 intent 时不能 KeyError。"""
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    catalog = [
        {"intent": "direct", "desc": "直连"},
        {"intent": "rag", "desc": "查库"},
        "not-a-dict",
        {"desc": "缺 intent"},
        {"intent": "auto", "desc": "兜底"},
    ]
    db = AsyncMock()

    with (
        patch(
            "miles_portal.tenant.agents.services.intent_router.resolve_model_for_invoke",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch(
            "miles_portal.tenant.agents.services.intent_router.ainvoke_chat",
            new=AsyncMock(return_value='{"intent":"rag","reason":"查库"}'),
        ),
    ):
        intent, meta = await recognize_chat_intent(agent, "问", catalog=catalog, db=db, tenant_id=uuid4())

    assert intent == "rag"
    assert meta["available"] == ["direct", "rag"]


@pytest.mark.asyncio
async def test_recognize_downgrades_intent_outside_catalog():
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    with (
        patch(
            "miles_portal.tenant.agents.services.intent_router.resolve_model_for_invoke",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch(
            "miles_portal.tenant.agents.services.intent_router.ainvoke_chat",
            new=AsyncMock(return_value='{"intent":"a2a"}'),
        ),
    ):
        intent, meta = await recognize_chat_intent(
            agent,
            "问",
            catalog=_catalog(),
            db=AsyncMock(),
            tenant_id=uuid4(),
        )
    # 目录里没有 a2a 能力，模型却选了 a2a → 回落 auto 并标注原因
    assert intent == "auto"
    assert meta["empty_reason"] == "invalid_intent"


@pytest.mark.asyncio
async def test_recognize_marks_model_unavailable_separately_from_llm_error():
    """模型停用/未发布是配置问题，不该和 LLM 故障混成同一个 empty_reason。"""
    from miles_common.exceptions import BadRequestError
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    with patch(
        "miles_portal.tenant.agents.services.intent_router.resolve_model_for_invoke",
        new=AsyncMock(side_effect=BadRequestError("模型已停用")),
    ):
        intent, meta = await recognize_chat_intent(
            agent,
            "问",
            catalog=_catalog(),
            db=AsyncMock(),
            tenant_id=uuid4(),
        )
    assert intent == "auto"
    assert meta["empty_reason"] == "model_unavailable"

    with patch(
        "miles_portal.tenant.agents.services.intent_router.resolve_model_for_invoke",
        new=AsyncMock(side_effect=RuntimeError("网关超时")),
    ):
        intent, meta = await recognize_chat_intent(
            agent,
            "问",
            catalog=_catalog(),
            db=AsyncMock(),
            tenant_id=uuid4(),
        )
    assert intent == "auto"
    assert meta["empty_reason"] == "llm_error"


@pytest.mark.asyncio
async def test_recognize_commits_before_calling_llm():
    """慢 LLM 调用前先释放请求事务，避免长时间占用连接。"""
    from miles_portal.tenant.agents.services.intent_router import recognize_chat_intent

    agent = SimpleNamespace(id=uuid4(), model_config=object(), config={})
    db = AsyncMock()
    order: list[str] = []
    db.commit = AsyncMock(side_effect=lambda: order.append("commit"))

    async def _invoke(*_a, **_kw):
        order.append("llm")
        return '{"intent":"direct"}'

    with (
        patch(
            "miles_portal.tenant.agents.services.intent_router.resolve_model_for_invoke",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("miles_portal.tenant.agents.services.intent_router.ainvoke_chat", new=_invoke),
    ):
        await recognize_chat_intent(agent, "问", catalog=_catalog(), db=db, tenant_id=uuid4())

    assert order == ["commit", "llm"]


def test_parse_chat_intent_blank_input_and_route_fallback():
    """空输出直接回落 auto；无子智能体/无 A2A 时顶层路由落到 local。"""
    assert parse_chat_intent("") == ("auto", None)
    assert parse_chat_intent("   ") == ("auto", None)
    assert pick_top_level_route(preferred="auto", has_bindings=False, has_peer_refs=False) == "local"
    assert pick_top_level_route(preferred=None, has_bindings=False, has_peer_refs=False) == "local"
