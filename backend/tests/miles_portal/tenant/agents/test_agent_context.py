"""system prompt 增强块：技能包正文、MCP 工具目录与平台工具清单的拼装。

这些文本直接进模型上下文：条件过滤写错会让 LLM 去调用未开启/不存在的工具，
或把跨租户/已停用的技能正文喂给模型。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_core.models.agent import AgentType  # noqa: F401  (保持与 agent 域同导入面)
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.services import context as mod
from miles_portal.tenant.agents.services.context import (
    _append_platform_tools_block,
    _format_param_summary,
    _resolve_bound_skills,
    build_skill_mcp_prompt_block,
)

TENANT = uuid4()


class _Result:
    def __init__(self, rows: list) -> None:
        self._rows = list(rows)

    def scalars(self) -> _Result:
        return self

    def all(self) -> list:
        return list(self._rows)


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_skill(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "写手",
        "slug": "writer",
        "is_active": True,
        "deleted_at": None,
        "prompt_snippet": None,
        "tool_names": None,
        "config": {},
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_tool(**kw) -> SimpleNamespace:
    defaults = {
        "slug": "custom_tool",
        "name": "自定义工具",
        "description": "做点事",
        "parameters": None,
        "tenant_id": TENANT,
    }
    return SimpleNamespace(**{**defaults, **kw})


REGISTRY = [
    {
        "slug": "calculator",
        "name": "计算器",
        "description": "安全计算数学表达式",
        "parameters": [{"name": "expr", "required": True}, {"name": "precision", "required": False}],
    },
    {"slug": "skill_only", "description": "技能包专用工具", "skill_bound_only": True},
    {"slug": "generate_image", "description": "生成图片", "generative_only": True},
    {"slug": "opt_in_tool", "name": "可选工具", "description": "需显式勾选", "opt_in": True},
]


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.setattr(mod, "BUILTIN_REGISTRY", REGISTRY)
    monkeypatch.setattr(mod, "read_skill_md", lambda *a, **k: "")
    monkeypatch.setattr(mod, "format_layout_prompt_blocks", lambda layout: [])
    monkeypatch.setattr(mod, "compose_mcp_tool_name", lambda svc, tool: f"mcp__{svc}__{tool}")
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Result([]))
    db.get = AsyncMock(return_value=None)
    return SimpleNamespace(db=db, ctx=make_ctx())


# ── 参数摘要 ───────────────────────────────────────────────────


@pytest.mark.parametrize("parameters", [None, [], "not-a-list"])
def test_format_param_summary_empty(parameters) -> None:
    assert _format_param_summary(parameters) == ""


def test_format_param_summary_marks_required_and_optional() -> None:
    params = [{"name": "a", "required": True}, {"name": "b", "required": False}]

    assert _format_param_summary(params) == "a(必填), b(可选)"


def test_format_param_summary_caps_at_eight_and_skips_non_dict() -> None:
    params = [{"name": f"p{i}"} for i in range(10)] + ["junk"] + [{"required": True}]

    out = _format_param_summary(params)

    assert out.count("(") == 8
    assert "p7(可选)" in out
    assert "p8" not in out


# ── 平台工具块 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_platform_block_skipped_without_tool_calling(harness) -> None:
    parts: list[str] = []

    await _append_platform_tools_block(harness.db, harness.ctx, {}, parts)
    await _append_platform_tools_block(harness.db, harness.ctx, {"enable_tool_calling": False}, parts)

    assert parts == []
    harness.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_block_filters_registry_by_switch(harness) -> None:
    parts: list[str] = []

    await _append_platform_tools_block(harness.db, harness.ctx, {"enable_tool_calling": True}, parts)

    text = parts[0]
    assert text.startswith("【平台工具 · 可 function calling 执行】")
    assert "- calculator: 安全计算数学表达式 参数: expr(必填), precision(可选)" in text
    # 技能包专用 / 仅生成 / 需显式勾选 的内置工具默认都不宣传
    assert "skill_only" not in text
    assert "generate_image" not in text
    assert "opt_in_tool" not in text


@pytest.mark.asyncio
async def test_platform_block_lists_skill_bound_and_generative_when_enabled(harness) -> None:
    parts: list[str] = []

    await _append_platform_tools_block(
        harness.db,
        harness.ctx,
        {"enable_tool_calling": True, "enable_generative_tools": True, "skill_ids": [str(uuid4())]},
        parts,
    )

    assert "skill_only" in parts[0]
    assert "generate_image" in parts[0]


@pytest.mark.asyncio
async def test_platform_block_slug_filter_restricts_and_queries_custom_tools(harness) -> None:
    harness.db.execute = AsyncMock(return_value=_Result([make_tool(slug="opt_in_tool")]))
    parts: list[str] = []

    await _append_platform_tools_block(
        harness.db,
        harness.ctx,
        {"enable_tool_calling": True, "tool_slugs": ["opt_in_tool", ""]},
        parts,
    )

    text = parts[0]
    assert "opt_in_tool" in text
    assert "calculator" not in text  # 显式勾选后只宣传勾选项
    stmt = harness.db.execute.await_args.args[0]
    assert "tool_tools.slug IN " in str(stmt)
    assert "LIMIT" not in str(stmt)  # 指定 slug 时不再截断


@pytest.mark.asyncio
async def test_platform_block_accepts_single_string_slug(harness) -> None:
    harness.db.execute = AsyncMock(return_value=_Result([]))
    parts: list[str] = []

    await _append_platform_tools_block(harness.db, harness.ctx, {"enable_tool_calling": True, "tool_slugs": "calculator"}, parts)

    assert "- calculator" in parts[0]


@pytest.mark.asyncio
async def test_platform_block_without_filter_limits_custom_tools(harness) -> None:
    harness.db.execute = AsyncMock(return_value=_Result([make_tool(description=None, name="兜底名", parameters=[{"name": "x", "required": True}])]))
    parts: list[str] = []

    await _append_platform_tools_block(harness.db, harness.ctx, {"enable_tool_calling": True}, parts)

    stmt = str(harness.db.execute.await_args.args[0])
    assert "LIMIT" in stmt
    assert "tool_tools.is_active IS true" in stmt
    assert "- custom_tool: 兜底名 参数: x(必填)" in parts[0]


@pytest.mark.asyncio
async def test_platform_block_caps_lines_at_24(harness, monkeypatch) -> None:
    big = [{"slug": f"t{i}", "description": "d"} for i in range(30)]
    monkeypatch.setattr(mod, "BUILTIN_REGISTRY", big)
    parts: list[str] = []

    await _append_platform_tools_block(harness.db, harness.ctx, {"enable_tool_calling": True}, parts)

    body = parts[0].split("\n")[1:]
    assert len(body) == 24
    assert body[0].startswith("- t0:")
    assert body[-1].startswith("- t23:")


# ── 技能包解析 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_bound_skills_skips_dirty_entries(harness) -> None:
    ok = make_skill()
    foreign = make_skill(tenant_id=uuid4())
    inactive = make_skill(is_active=False)
    deleted = make_skill(deleted_at=object())
    by_id = {s.id: s for s in (ok, foreign, inactive, deleted)}
    harness.db.get = AsyncMock(side_effect=lambda _m, sid: by_id.get(sid))

    config = {"skill_ids": ["not-a-uuid", str(ok.id), str(foreign.id), str(inactive.id), str(deleted.id)]}

    assert [s.id for s in await _resolve_bound_skills(harness.db, harness.ctx, config)] == [ok.id]


@pytest.mark.asyncio
async def test_resolve_bound_skills_ignores_legacy_key(harness) -> None:
    skill = make_skill()
    harness.db.get = AsyncMock(return_value=skill)

    # 旧键 skill_package_id 已在迁移 008 合并进 skill_ids，不再回读
    assert await _resolve_bound_skills(harness.db, harness.ctx, {"skill_package_id": str(skill.id)}) == []
    harness.db.get.assert_not_awaited()


# ── 完整增强块 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_build_block_empty_config_returns_empty(harness) -> None:
    assert await build_skill_mcp_prompt_block(harness.db, harness.ctx, {}) == ""
    harness.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_block_skill_prefers_skill_md_over_snippet(harness, monkeypatch) -> None:
    skill = make_skill(prompt_snippet="DB 片段", tool_names=["write", "polish"], config={"layout": {"a": 1}})
    harness.db.get = AsyncMock(return_value=skill)
    monkeypatch.setattr(mod, "read_skill_md", lambda tenant_id, slug: f"{slug} 正文")
    monkeypatch.setattr(mod, "format_layout_prompt_blocks", lambda layout: ["版面说明"] if layout else [])

    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"skill_ids": [str(skill.id)]})

    assert block == ("【技能包 · 写手】\n技能包 slug: writer\nwriter 正文\n可用工具: write, polish\n版面说明")


@pytest.mark.asyncio
async def test_build_block_skill_falls_back_to_snippet(harness) -> None:
    skill = make_skill(prompt_snippet="  片段正文  ")
    harness.db.get = AsyncMock(return_value=skill)

    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"skill_ids": [str(skill.id)]})

    assert block == "【技能包 · 写手】\n技能包 slug: writer\n片段正文"


@pytest.mark.asyncio
async def test_build_block_skill_without_slug_skips_file_read(harness, monkeypatch) -> None:
    skill = make_skill(slug="")
    harness.db.get = AsyncMock(return_value=skill)
    read = AsyncMock(return_value="不应读取")
    monkeypatch.setattr(mod, "read_skill_md", read)

    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"skill_ids": [str(skill.id)]})

    assert block == "【技能包 · 写手】"
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_block_mcp_filters_tools_and_hints_callable(harness) -> None:
    svc = SimpleNamespace(
        id=uuid4(),
        name="搜索",
        tools_cache=[
            {"name": "search", "description": "网页搜索"},
            {"name": "  "},
            "junk",
            {"name": "search_placeholder"},
        ],
    )
    harness.db.execute = AsyncMock(side_effect=[_Result([svc]), _Result([make_tool()])])

    block = await build_skill_mcp_prompt_block(
        harness.db,
        harness.ctx,
        {"mcp_service_ids": [str(svc.id), "bad-uuid"], "enable_tool_calling": True},
    )

    assert "【MCP · 搜索】（可 function calling 自动调用）\n- mcp__搜索__search: 网页搜索" in block
    assert "placeholder" not in block
    # 同一开关也会带出平台工具块
    assert "【平台工具 · 可 function calling 执行】" in block


@pytest.mark.asyncio
async def test_build_block_mcp_hint_without_tool_calling(harness) -> None:
    svc = SimpleNamespace(id=uuid4(), name="搜索", tools_cache=[{"name": "search", "description": ""}])
    harness.db.execute = AsyncMock(return_value=_Result([svc]))

    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"mcp_service_ids": str(svc.id)})

    assert "（启用工具调用后可自动调用）" in block


@pytest.mark.asyncio
async def test_build_block_mcp_warns_when_tools_not_synced(harness) -> None:
    svc = SimpleNamespace(id=uuid4(), name="空的", tools_cache=[])
    harness.db.execute = AsyncMock(return_value=_Result([svc]))

    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"mcp_service_ids": [str(svc.id)]})

    assert block == "【MCP · 空的】尚未同步工具，请先在市场/MCP 页同步。"


@pytest.mark.asyncio
async def test_build_block_mcp_caps_tools_at_12(harness) -> None:
    svc = SimpleNamespace(
        id=uuid4(),
        name="多工具",
        tools_cache=[{"name": f"t{i}"} for i in range(20)],
    )
    harness.db.execute = AsyncMock(return_value=_Result([svc]))

    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"mcp_service_ids": [str(svc.id)]})

    assert block.count("\n- ") == 12


@pytest.mark.asyncio
async def test_build_block_mcp_skips_query_when_all_ids_invalid(harness) -> None:
    block = await build_skill_mcp_prompt_block(harness.db, harness.ctx, {"mcp_service_ids": ["x", "y"]})

    assert block == ""
    harness.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_block_joins_skill_mcp_and_platform_blocks(harness, monkeypatch) -> None:
    skill = make_skill(prompt_snippet="技能正文")
    svc = SimpleNamespace(id=uuid4(), name="搜索", tools_cache=[])
    harness.db.get = AsyncMock(return_value=skill)
    harness.db.execute = AsyncMock(side_effect=[_Result([svc]), _Result([])])  # 先 MCP 服务，再平台自定义工具

    block = await build_skill_mcp_prompt_block(
        harness.db,
        harness.ctx,
        {
            "skill_ids": [str(skill.id)],
            "mcp_service_ids": [str(svc.id)],
            "enable_tool_calling": True,
        },
    )

    parts = block.split("\n\n")
    assert parts[0].startswith("【技能包 · 写手】")
    assert parts[1].startswith("【MCP · 搜索】")
    assert parts[2].startswith("【平台工具 · 可 function calling 执行】")
