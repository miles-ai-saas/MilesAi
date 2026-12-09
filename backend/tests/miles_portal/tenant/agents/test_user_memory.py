"""跨会话用户记忆：配置解析、注入块拼接、相关性召回与 CRUD。

两处关键回归：
1. 中文查询的 ``_keyword_score`` 此前恒为 0（``isalnum`` 让整句中文变成单个 token），
   ``recall_mode=relevant`` 静默退化成原序。
2. ``content_embedding`` 是 JSONB，混入非数字元素时 ``float()`` 会在每轮对话抛 500。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import ForbiddenError, NotFoundError
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.services import user_memory as mod
from miles_portal.tenant.agents.services.user_memory import (
    UserMemoryService,
    cosine_similarity,
    format_long_term_block,
    rank_memories_for_query,
    user_memory_enabled,
    user_memory_max_inject_chars,
    user_memory_recall_mode,
    user_memory_scope,
)

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def mem(content: str, *, kind: str = "summary", agent_id=None, emb=None) -> SimpleNamespace:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    return SimpleNamespace(
        id=uuid4(),
        content=content,
        kind=kind,
        agent_id=agent_id or uuid4(),
        content_embedding=emb,
        source_trace_id=None,
        created_at=now,
        updated_at=now,
    )


def agent(config: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), tenant_id=TENANT, config=config or {})


# ── 配置解析 ─────────────────────────────────────────────────


@pytest.mark.parametrize("cfg", [None, [], "x", {"user_memory": "bad"}, {"user_memory": []}])
def test_config_helpers_tolerate_garbage(cfg) -> None:
    a = SimpleNamespace(config=cfg)

    assert user_memory_enabled(a) is False
    assert user_memory_max_inject_chars(a) == 2000
    assert user_memory_scope(a) == "per_agent"
    assert user_memory_recall_mode(a) == "all"


def test_enabled_flag() -> None:
    assert user_memory_enabled(agent({"user_memory": {"enabled": True}})) is True


@pytest.mark.parametrize(("raw", "expected"), [(0, 0), ("500", 500), (-5, 0), (True, 1)])
def test_max_inject_chars(raw, expected) -> None:
    assert user_memory_max_inject_chars(agent({"user_memory": {"max_inject_chars": raw}})) == expected


def test_max_inject_chars_invalid_falls_back() -> None:
    assert user_memory_max_inject_chars(agent({"user_memory": {"max_inject_chars": "lots"}})) == 2000


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("tenant_user", "tenant_user"), (" TENANT_USER ", "tenant_user"), ("bogus", "per_agent"), (None, "per_agent")],
)
def test_scope(raw, expected) -> None:
    assert user_memory_scope(agent({"user_memory": {"scope": raw}})) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("relevant", "relevant"), ("RELEVANT", "relevant"), ("bogus", "all"), (None, "all")],
)
def test_recall_mode(raw, expected) -> None:
    assert user_memory_recall_mode(agent({"user_memory": {"recall_mode": raw}})) == expected


# ── 注入块 ───────────────────────────────────────────────────


def test_block_empty_cases() -> None:
    assert format_long_term_block([]) == ""
    assert format_long_term_block([mem("x")], max_chars=0) == ""
    assert format_long_term_block([mem("   ")]) == ""


def test_block_formats_kinds() -> None:
    block = format_long_term_block([mem("喜欢简短", kind="preference"), mem("聊过报表", kind="summary")])

    assert block.startswith("\n\n【关于该用户的长期记忆】\n")
    assert "- 偏好：喜欢简短" in block
    assert "- 摘要：聊过报表" in block


def test_block_keeps_unknown_kind() -> None:
    assert "- other：内容" in format_long_term_block([mem("内容", kind="other")])


def test_block_appends_agent_label() -> None:
    row = mem("内容", agent_id=uuid4())

    block = format_long_term_block([row], agent_labels={str(row.agent_id): "客服助手"})

    assert "- 摘要（客服助手）：内容" in block


def test_block_ignores_unknown_agent_label() -> None:
    block = format_long_term_block([mem("内容")], agent_labels={"other": "X"})

    assert "- 摘要：内容" in block


def test_block_respects_budget() -> None:
    rows = [mem("a" * 100), mem("b" * 100)]

    block = format_long_term_block(rows, max_chars=60)

    assert "…" in block
    assert "b" * 100 not in block


def test_block_drops_line_when_remainder_too_small() -> None:
    # 剩余空间不足 20 字符时宁可整行丢弃，也不要产出「- 摘要：…」这种残句
    block = format_long_term_block([mem("x" * 50), mem("y" * 50)], max_chars=40)

    assert "y" not in block


# ── 分词与关键词打分 ─────────────────────────────────────────


def test_tokenize_latin() -> None:
    assert mod._tokenize("Hello, World! a") == {"hello", "world"}


def test_tokenize_cjk_bigrams() -> None:
    # 关键回归：整句中文此前是单个 token，导致任何查询交集为空
    assert mod._tokenize("我喜欢简洁") == {"我喜", "喜欢", "欢简", "简洁"}


def test_tokenize_single_cjk_char() -> None:
    assert mod._tokenize("猫") == {"猫"}


def test_tokenize_mixed() -> None:
    assert mod._tokenize("用 SQL 查数据") == {"sql", "用", "查数", "数据"}


def test_keyword_score_chinese_overlap() -> None:
    # 关键回归：中文查询必须能命中部分重叠的记忆内容
    assert mod._keyword_score("我喜欢简洁的回答", "用户喜欢简洁") > 0


def test_keyword_score_no_overlap() -> None:
    assert mod._keyword_score("报表", "喜欢简洁") == 0.0


def test_keyword_score_empty_query() -> None:
    assert mod._keyword_score("", "内容") == 0.0


def test_keyword_score_empty_content() -> None:
    assert mod._keyword_score("报表", "") == 0.0


# ── 余弦相似度 ───────────────────────────────────────────────


def test_cosine_identity() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


def test_cosine_orthogonal() -> None:
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0


@pytest.mark.parametrize(
    ("a", "b"),
    [([], [1.0]), ([1.0], []), ([1.0, 2.0], [1.0]), ([0.0, 0.0], [1.0, 1.0]), ([1.0, 1.0], [0.0, 0.0])],
)
def test_cosine_invalid_inputs(a, b) -> None:
    assert cosine_similarity(a, b) == 0.0


# ── 相关性排序 ───────────────────────────────────────────────


def test_rank_without_query_keeps_order() -> None:
    rows = [mem("a"), mem("b")]

    assert rank_memories_for_query(rows, query=None) == rows


def test_rank_without_rows() -> None:
    assert rank_memories_for_query([], query="x") == []


def test_rank_uses_embeddings() -> None:
    near = mem("无关内容", emb=[1.0, 0.0])
    far = mem("无关内容", emb=[0.0, 1.0])

    ranked = rank_memories_for_query([far, near], query="q", query_embedding=[1.0, 0.0])

    assert ranked[0] is near


def test_rank_falls_back_to_keywords_without_embeddings() -> None:
    hit = mem("用户喜欢简洁")
    miss = mem("聊过报表")

    ranked = rank_memories_for_query([miss, hit], query="喜欢什么")

    assert ranked[0] is hit


@pytest.mark.parametrize("bad", [["x", "y"], [None], {"a": 1}, "not-a-list", []])
def test_rank_tolerates_corrupt_embedding(bad) -> None:
    # 关键回归：混合脏数据的 JSONB 向量此前 float("x") 抛 ValueError → 每轮对话 500
    rows = [mem("用户喜欢简洁", emb=bad), mem("聊过报表", emb=[0.0, 1.0])]

    ranked = rank_memories_for_query(rows, query="喜欢", query_embedding=[1.0, 0.0])

    assert ranked[0].content == "用户喜欢简洁"


def test_rank_without_query_embedding_uses_keywords() -> None:
    rows = [mem("报表", emb=[1.0, 0.0]), mem("简洁", emb=[0.0, 1.0])]

    ranked = rank_memories_for_query(rows, query="简洁")

    assert ranked[0].content == "简洁"


# ── 服务：权限与守卫 ─────────────────────────────────────────


@pytest.fixture
def env():
    db = AsyncMock()
    db.add = MagicMock()
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env, ctx: TenantContext | None = None) -> UserMemoryService:
    return UserMemoryService(env.db, ctx or env.ctx)


@pytest.mark.asyncio
async def test_ensure_agent_missing(env) -> None:
    env.db.get = AsyncMock(return_value=None)
    svc = service(env)
    svc._repo.get_detail = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="智能体不存在"):
        await svc._ensure_agent(uuid4())


@pytest.mark.asyncio
async def test_ensure_agent_rejects_other_tenant(env, monkeypatch) -> None:
    other = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), config={})
    svc = service(env)
    svc._repo.get_detail = AsyncMock(return_value=other)

    with pytest.raises(ForbiddenError):
        await svc._ensure_agent(other.id)


@pytest.mark.asyncio
async def test_ensure_agent_allows_superuser(env) -> None:
    other = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), config={})
    svc = service(env, make_ctx(is_superuser=True))
    svc._repo.get_detail = AsyncMock(return_value=other)

    assert await svc._ensure_agent(other.id) is other


# ── 服务：注入 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_load_for_inject_without_user(env) -> None:
    svc = service(env)
    svc._list_rows = AsyncMock()

    assert await svc.load_for_inject(agent=agent(), user_id=None) == ([], "")
    svc._list_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_for_inject_when_disabled(env) -> None:
    svc = service(env)
    svc._list_rows = AsyncMock()

    assert await svc.load_for_inject(agent=agent(), user_id=uuid4()) == ([], "")
    svc._list_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_for_inject_budget_capped_by_agent(env) -> None:
    svc = service(env)
    a = agent({"user_memory": {"enabled": True, "max_inject_chars": 30}})
    svc._list_rows = AsyncMock(return_value=[mem("x" * 200)])

    _, block = await svc.load_for_inject(agent=a, user_id=uuid4(), max_chars=5000)

    assert len(block) < 200


@pytest.mark.asyncio
async def test_load_for_inject_all_mode_skips_embedding(env) -> None:
    svc = service(env)
    svc._list_rows = AsyncMock(return_value=[mem("喜欢简洁")])
    svc._embed_text = AsyncMock()

    rows, block = await svc.load_for_inject(agent=agent({"user_memory": {"enabled": True}}), user_id=uuid4())

    assert len(rows) == 1
    assert "喜欢简洁" in block
    svc._embed_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_for_inject_relevant_ranks(env) -> None:
    svc = service(env)
    a = agent({"user_memory": {"enabled": True, "recall_mode": "relevant"}})
    svc._list_rows = AsyncMock(return_value=[mem("聊过报表"), mem("喜欢简洁")])
    svc._embed_text = AsyncMock(return_value=None)

    rows, _ = await svc.load_for_inject(agent=a, user_id=uuid4(), query="简洁")

    assert rows[0].content == "喜欢简洁"


@pytest.mark.asyncio
async def test_load_for_inject_relevant_without_query_keeps_order(env) -> None:
    svc = service(env)
    a = agent({"user_memory": {"enabled": True, "recall_mode": "relevant"}})
    svc._list_rows = AsyncMock(return_value=[mem("聊过报表"), mem("喜欢简洁")])
    svc._embed_text = AsyncMock()

    rows, _ = await svc.load_for_inject(agent=a, user_id=uuid4(), query=None)

    assert [r.content for r in rows] == ["聊过报表", "喜欢简洁"]
    svc._embed_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_for_inject_tenant_user_scope(env) -> None:
    svc = service(env)
    a = agent({"user_memory": {"enabled": True, "scope": "tenant_user"}})
    svc._list_rows_for_inject = AsyncMock(return_value=([mem("内容")], {"x": "助手"}))

    rows, _block = await svc.load_for_inject(agent=a, user_id=uuid4())

    assert len(rows) == 1
    svc._list_rows_for_inject.assert_awaited_once()
    assert svc._list_rows_for_inject.await_args.kwargs["scope"] == "tenant_user"


# ── 服务：读取与清空 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_mine(env, monkeypatch) -> None:
    svc = service(env)
    svc._ensure_agent = AsyncMock()
    svc._list_rows = AsyncMock(return_value=[mem("内容")])

    out = await svc.list_mine(uuid4())

    assert len(out.items) == 1
    assert svc._list_rows.await_args.kwargs["user_id"] == env.ctx.user_id


@pytest.mark.asyncio
async def test_get_mine_rejects_unknown_kind(env) -> None:
    svc = service(env)
    svc._ensure_agent = AsyncMock()

    with pytest.raises(NotFoundError, match="记忆类型不存在"):
        await svc.get_mine(uuid4(), "bogus")


@pytest.mark.asyncio
async def test_get_mine_missing(env) -> None:
    svc = service(env)
    svc._ensure_agent = AsyncMock()
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))

    with pytest.raises(NotFoundError, match="暂无该类型记忆"):
        await svc.get_mine(uuid4(), "summary")


@pytest.mark.asyncio
async def test_get_mine_returns_row(env) -> None:
    svc = service(env)
    svc._ensure_agent = AsyncMock()
    row = mem("内容")
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: row))

    out = await svc.get_mine(uuid4(), "summary")

    assert out.content == "内容"


@pytest.mark.asyncio
async def test_clear_mine_returns_rowcount(env) -> None:
    svc = service(env)
    svc._ensure_agent = AsyncMock()
    env.db.execute = AsyncMock(return_value=SimpleNamespace(rowcount=3))

    assert await svc.clear_mine(uuid4()) == 3


@pytest.mark.asyncio
async def test_clear_mine_null_rowcount(env) -> None:
    svc = service(env)
    svc._ensure_agent = AsyncMock()
    env.db.execute = AsyncMock(return_value=SimpleNamespace(rowcount=None))

    assert await svc.clear_mine(uuid4()) == 0


# ── 服务：upsert ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upsert_rejects_unknown_kind(env) -> None:
    with pytest.raises(ValueError, match="unsupported kind"):
        await service(env).upsert(tenant_id=TENANT, user_id=uuid4(), agent_id=uuid4(), kind="bogus", content="x")


@pytest.mark.asyncio
async def test_upsert_inserts_with_embedding(env) -> None:
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
    svc._embed_text = AsyncMock(return_value=[0.1, 0.2])

    row = await svc.upsert(tenant_id=TENANT, user_id=uuid4(), agent_id=uuid4(), kind="summary", content=" 内容 ")

    assert row.content == "内容"
    assert row.content_embedding == [0.1, 0.2]
    env.db.add.assert_called_once()
    env.db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_upsert_empty_content_returns_transient(env) -> None:
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
    svc._embed_text = AsyncMock()

    row = await svc.upsert(tenant_id=TENANT, user_id=uuid4(), agent_id=uuid4(), kind="summary", content="   ")

    # 空内容且无历史行：不落库，返回空壳（调用方据此跳过）
    env.db.add.assert_not_called()
    svc._embed_text.assert_not_awaited()
    assert row.content == ""


@pytest.mark.asyncio
async def test_upsert_updates_existing(env) -> None:
    existing = mem("旧内容")
    existing.source_trace_id = "old"
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: existing))
    svc._embed_text = AsyncMock(return_value=None)

    row = await svc.upsert(
        tenant_id=TENANT,
        user_id=uuid4(),
        agent_id=uuid4(),
        kind="summary",
        content="新内容",
        source_trace_id="trace",
    )

    assert row.content == "新内容"
    assert row.source_trace_id == "trace"
    # 向量化失败不影响写入
    assert row.content_embedding is None
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_blank_content_deletes_existing(env) -> None:
    existing = mem("旧内容")
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: existing))

    row = await svc.upsert(tenant_id=TENANT, user_id=uuid4(), agent_id=uuid4(), kind="summary", content="  ")

    assert row is existing
    env.db.delete.assert_awaited_once_with(existing)


@pytest.mark.asyncio
async def test_upsert_skips_embed_when_disabled(env) -> None:
    svc = service(env)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None))
    svc._embed_text = AsyncMock()

    await svc.upsert(tenant_id=TENANT, user_id=uuid4(), agent_id=uuid4(), kind="summary", content="x", embed=False)

    svc._embed_text.assert_not_awaited()


# ── 向量化 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_embed_text_success(env, monkeypatch) -> None:
    import miles_integrations.embeddings.runtime as runtime
    import miles_portal.tenant.models.services.embedding_resolve as resolve_mod

    monkeypatch.setattr(runtime, "build_embeddings", lambda model: SimpleNamespace(embed_query=lambda t: [0.5, 0.5]))
    monkeypatch.setattr(resolve_mod, "get_default_embedding_model", AsyncMock(return_value=SimpleNamespace(id=1)))

    assert await service(env)._embed_text("x") == [0.5, 0.5]


@pytest.mark.asyncio
async def test_embed_text_empty_vector_falls_back(env, monkeypatch) -> None:
    import miles_integrations.embeddings.runtime as runtime
    import miles_portal.tenant.models.services.embedding_resolve as resolve_mod

    monkeypatch.setattr(runtime, "build_embeddings", lambda model: SimpleNamespace(embed_query=lambda t: []))
    monkeypatch.setattr(resolve_mod, "get_default_embedding_model", AsyncMock(return_value=SimpleNamespace(id=1)))

    assert await service(env)._embed_text("x") is None


@pytest.mark.asyncio
async def test_embed_text_swallows_errors(env, monkeypatch) -> None:
    import miles_portal.tenant.models.services.embedding_resolve as resolve_mod

    monkeypatch.setattr(resolve_mod, "get_default_embedding_model", AsyncMock(side_effect=RuntimeError("no model")))

    # 向量化是增强路径，失败不能影响记忆写入
    assert await service(env)._embed_text("x") is None


# ── 行查询（供注入与列表复用） ───────────────────────────────


def scalars(rows: list) -> SimpleNamespace:
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


@pytest.mark.asyncio
async def test_list_rows_filters_agent_and_user(env) -> None:
    rows = [mem("内容")]
    env.db.execute = AsyncMock(return_value=scalars(rows))
    agent_id, user_id = uuid4(), uuid4()

    assert await service(env)._list_rows(agent_id=agent_id, user_id=user_id) == rows

    params = env.db.execute.await_args.args[0].compile().params
    assert str(TENANT) in str(params.values())
    assert agent_id in params.values()
    assert user_id in params.values()


@pytest.mark.asyncio
async def test_list_rows_for_inject_per_agent_scope(env) -> None:
    svc = service(env)
    svc._list_rows = AsyncMock(return_value=[mem("内容")])

    rows, labels = await svc._list_rows_for_inject(agent_id=uuid4(), user_id=uuid4(), scope="per_agent")

    assert len(rows) == 1
    assert labels is None


@pytest.mark.asyncio
async def test_list_rows_for_inject_tenant_scope_empty(env) -> None:
    env.db.execute = AsyncMock(return_value=scalars([]))

    rows, labels = await service(env)._list_rows_for_inject(agent_id=uuid4(), user_id=uuid4(), scope="tenant_user")

    assert (rows, labels) == ([], None)


@pytest.mark.asyncio
async def test_list_rows_for_inject_tenant_scope_labels_and_order(env) -> None:
    current_agent, other_agent = uuid4(), uuid4()
    rows = [
        mem("别人的偏好", kind="preference", agent_id=other_agent),
        mem("当前摘要", kind="summary", agent_id=current_agent),
        mem("当前偏好", kind="preference", agent_id=current_agent),
    ]
    env.db.execute = AsyncMock(
        side_effect=[
            scalars(rows),
            SimpleNamespace(all=lambda: [(current_agent, "当前助手"), (other_agent, "其他助手")]),
        ]
    )

    out, labels = await service(env)._list_rows_for_inject(agent_id=current_agent, user_id=uuid4(), scope="tenant_user")

    # 当前智能体的条目优先，其次按 kind
    assert [r.content for r in out] == ["当前偏好", "当前摘要", "别人的偏好"]
    assert labels == {str(current_agent): "当前助手", str(other_agent): "其他助手"}
