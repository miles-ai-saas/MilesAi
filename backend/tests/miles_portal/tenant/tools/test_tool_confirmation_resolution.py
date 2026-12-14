"""``resolve_tool_meta`` / ``invoke_tool_by_name`` 的工具判定与租户边界。

判据单一入口是 ``resolve_tool_meta``（内置 → MCP 前缀 → 租户自定义），
``invoke_tool_by_name`` 按其给出的 ``source`` 执行。两条路径都接受显式 ``tool_id``，
而 ``tool_id`` 常来自可被用户编辑的 ``agent.config`` / Flow 节点 JSON —— 因此它必须
与「按 slug 查」分支受同一套约束：同租户、未软删、**且未被停用**。
"""

from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_portal.tenant.tools import confirmation as confirmation_mod
from miles_portal.tenant.tools.confirmation import resolve_tool_meta
from miles_portal.tenant.tools.invoke import context as context_mod
from miles_portal.tenant.tools.invoke.context import invoke_tool_by_name


class _Ctx:
    def __init__(self, tenant_id=None, user_id=None):
        self.tenant_id = tenant_id or uuid4()
        self.user_id = user_id


class _Tool:
    """Tool ORM 占位：只需被读取的字段。"""

    def __init__(
        self,
        *,
        tenant_id=None,
        slug="weather",
        name="天气",
        description="查天气",
        require_confirmation=False,
        is_active=True,
        deleted_at=None,
        tool_id=None,
        tool_type="http",
    ):
        self.id = tool_id or uuid4()
        self.tenant_id = tenant_id or uuid4()
        self.slug = slug
        self.name = name
        self.description = description
        self.require_confirmation = require_confirmation
        self.is_active = is_active
        self.deleted_at = deleted_at
        self.tool_type = tool_type


class _DB:
    """按 id / slug 返回预置行的最小 AsyncSession 替身。"""

    def __init__(self, *, by_id=None, by_slug=None):
        self._by_id = by_id
        self._by_slug = by_slug
        self.scalar_queries = 0

    async def get(self, _model, key):
        return self._by_id

    async def scalar(self, _stmt):
        self.scalar_queries += 1
        return self._by_slug


# ---------------------------------------------------------------- resolve_tool_meta


@pytest.mark.asyncio
async def test_tool_id_hit_returns_custom_meta():
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id, require_confirmation=True)
    meta = await resolve_tool_meta(_DB(by_id=tool), ctx, "ignored-slug", tool_id=tool.id)

    assert meta == {
        "slug": tool.slug,
        "name": tool.name,
        "description": tool.description,
        "require_confirmation": True,
        "source": "custom",
        "tool_id": tool.id,
    }


@pytest.mark.asyncio
async def test_tool_id_missing_raises():
    with pytest.raises(BadRequestError, match="工具不存在"):
        await resolve_tool_meta(_DB(by_id=None), _Ctx(), "weather", tool_id=uuid4())


@pytest.mark.asyncio
async def test_tool_id_soft_deleted_raises():
    tool = _Tool(deleted_at=object())
    with pytest.raises(BadRequestError, match="工具不存在"):
        await resolve_tool_meta(_DB(by_id=tool), _Ctx(tenant_id=tool.tenant_id), "weather", tool_id=tool.id)


@pytest.mark.asyncio
async def test_tool_id_of_other_tenant_raises():
    """跨租户 tool_id 必须拒绝（config 里可以塞任意 UUID）。"""
    tool = _Tool()
    with pytest.raises(BadRequestError, match="工具不存在"):
        await resolve_tool_meta(_DB(by_id=tool), _Ctx(), "weather", tool_id=tool.id)


@pytest.mark.asyncio
async def test_tool_id_disabled_must_not_resolve():
    """被停用的工具不能靠显式 tool_id 复活 —— 与按 slug 查的分支同判据。"""
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id, is_active=False)

    with pytest.raises(BadRequestError, match="工具不存在"):
        await resolve_tool_meta(_DB(by_id=tool), ctx, "weather", tool_id=tool.id)


@pytest.mark.asyncio
async def test_builtin_wins_before_slug_lookup():
    db = _DB(by_slug=_Tool())
    meta = await resolve_tool_meta(db, _Ctx(), "calculator")

    assert meta["source"] == "builtin"
    assert meta["tool_id"] is None
    assert meta["require_confirmation"] is False
    assert db.scalar_queries == 0, "内置命中后不应再查库"


@pytest.mark.asyncio
async def test_builtin_require_confirmation_is_coerced_to_bool(monkeypatch):
    monkeypatch.setattr(
        confirmation_mod,
        "get_builtin",
        lambda _slug: {"slug": "danger", "name": "危险", "description": None, "require_confirmation": "1"},
    )
    meta = await resolve_tool_meta(_DB(), _Ctx(), "danger")
    assert meta["require_confirmation"] is True


@pytest.mark.asyncio
async def test_mcp_slug_delegates_and_propagates_meta(monkeypatch):
    ctx = _Ctx()
    seen = {}

    async def _resolve_mcp(db, ctx_arg, slug):
        seen["args"] = (db, ctx_arg, slug)
        return {"slug": slug, "name": "mcp", "source": "mcp", "require_confirmation": False, "tool_id": None}

    monkeypatch.setattr("miles_portal.tenant.tools.services.mcp_tools.resolve_mcp_tool_meta", _resolve_mcp)
    db = _DB()
    meta = await resolve_tool_meta(db, ctx, "mcp__svc__tool")

    assert meta["source"] == "mcp"
    assert seen["args"] == (db, ctx, "mcp__svc__tool")


@pytest.mark.asyncio
async def test_mcp_slug_unknown_raises(monkeypatch):
    async def _resolve_mcp(*_a, **_k):
        return None

    monkeypatch.setattr("miles_portal.tenant.tools.services.mcp_tools.resolve_mcp_tool_meta", _resolve_mcp)

    with pytest.raises(BadRequestError, match="MCP 工具不存在"):
        await resolve_tool_meta(_DB(), _Ctx(), "mcp__svc__gone")


@pytest.mark.asyncio
async def test_slug_hit_returns_custom_meta():
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id)
    meta = await resolve_tool_meta(_DB(by_slug=tool), ctx, "weather")

    assert meta["source"] == "custom"
    assert meta["tool_id"] == tool.id
    assert meta["require_confirmation"] is False


@pytest.mark.asyncio
async def test_slug_miss_raises():
    with pytest.raises(BadRequestError, match="工具不存在"):
        await resolve_tool_meta(_DB(by_slug=None), _Ctx(), "nope")


@pytest.mark.asyncio
async def test_slug_soft_deleted_raises():
    tool = _Tool(deleted_at=object())
    with pytest.raises(BadRequestError, match="工具不存在"):
        await resolve_tool_meta(_DB(by_slug=tool), _Ctx(tenant_id=tool.tenant_id), "weather")


# ------------------------------------------------------------- invoke_tool_by_name


@pytest.mark.asyncio
async def test_invoke_unknown_source_rejected():
    """未知 source 直接报错，不得回落到自定义工具分支。"""
    with pytest.raises(BadRequestError, match="未知的工具种类"):
        await invoke_tool_by_name(_DB(), _Ctx(), "weather", {}, source="weird")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_invoke_by_tool_id_of_other_tenant_is_not_found(monkeypatch):
    seen = []

    async def _invoke_http(tool, params):
        seen.append(tool)
        return {"ok": True}

    monkeypatch.setattr(context_mod, "invoke_custom_http", _invoke_http)
    tool = _Tool()  # tenant 与调用方不同

    with pytest.raises(NotFoundError, match="工具不存在"):
        await invoke_tool_by_name(_DB(by_id=tool), _Ctx(), "weather", {}, source="custom", tool_id=tool.id)
    assert seen == [], "跨租户工具不得进入执行器"


@pytest.mark.asyncio
async def test_invoke_by_tool_id_disabled_is_not_found(monkeypatch):
    async def _invoke_http(tool, params):  # pragma: no cover - 不应被调用
        raise AssertionError("停用工具不得执行")

    monkeypatch.setattr(context_mod, "invoke_custom_http", _invoke_http)
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id, is_active=False)

    with pytest.raises(NotFoundError, match="工具不存在"):
        await invoke_tool_by_name(_DB(by_id=tool), ctx, "weather", {}, source="custom", tool_id=tool.id)


@pytest.mark.asyncio
async def test_invoke_by_tool_id_hosts_http_tool(monkeypatch):
    called = {}

    async def _invoke_http(tool, params):
        called["tool"] = tool
        called["params"] = params
        return {"echo": params}

    monkeypatch.setattr(context_mod, "invoke_custom_http", _invoke_http)
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id)

    out = await invoke_tool_by_name(_DB(by_id=tool), ctx, "weather", {"city": "bj"}, source="custom", tool_id=tool.id)

    assert out == {"echo": {"city": "bj"}}
    assert called["tool"] is tool


@pytest.mark.asyncio
async def test_invoke_by_slug_hosts_script_tool(monkeypatch):
    recorded = {}

    async def _invoke_script(db, tool, params, *, ctx, actor_user_id):
        recorded["args"] = (tool, params, ctx, actor_user_id)
        return {"ran": True}

    monkeypatch.setattr(context_mod, "invoke_custom_script", _invoke_script)
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id, tool_type="script")

    out = await invoke_tool_by_name(_DB(by_slug=tool), ctx, "weather", {"x": 1}, source="custom")

    assert out == {"ran": True}
    assert recorded["args"] == (tool, {"x": 1}, ctx, ctx.user_id)


@pytest.mark.asyncio
async def test_invoke_unsupported_tool_type_raises(monkeypatch):
    ctx = _Ctx()
    tool = _Tool(tenant_id=ctx.tenant_id, tool_type="workflow")

    with pytest.raises(BadRequestError, match="暂不支持执行工具类型"):
        await invoke_tool_by_name(_DB(by_id=tool), ctx, "weather", {}, source="custom", tool_id=tool.id)


@pytest.mark.asyncio
async def test_invoke_builtin_delegates(monkeypatch):
    recorded = {}

    async def _invoke_builtin(name, params, *, db, ctx, bound_skill_ids, actor_user_id, agent_id):
        recorded.update(name=name, params=params, db=db, ctx=ctx, bound=bound_skill_ids, actor=actor_user_id, agent=agent_id)
        return {"ok": True}

    monkeypatch.setattr(context_mod, "invoke_builtin", _invoke_builtin)
    db, ctx, agent_id = _DB(), _Ctx(), uuid4()

    out = await invoke_tool_by_name(
        db,
        ctx,
        "calculator",
        {"expression": "1+1"},
        source="builtin",
        bound_skill_ids=[],
        actor_user_id=None,
        agent_id=agent_id,
    )

    assert out == {"ok": True}
    assert recorded["agent"] == agent_id
    assert recorded["bound"] == []


@pytest.mark.asyncio
async def test_invoke_mcp_delegates(monkeypatch):
    recorded = {}

    async def _invoke_mcp(db, ctx, name, params):
        recorded.update(db=db, ctx=ctx, name=name, params=params)
        return {"ok": True}

    monkeypatch.setattr("miles_portal.tenant.tools.services.mcp_tools.invoke_mcp_tool_by_slug", _invoke_mcp)
    db, ctx = _DB(), _Ctx()

    out = await invoke_tool_by_name(db, ctx, "mcp__s__t", {"a": 1}, source="mcp")

    assert out == {"ok": True}
    assert recorded["name"] == "mcp__s__t"


# --------------------------------------------------- resolve_bound_skill_ids_from_agent


class _AgentDB:
    def __init__(self, agent):
        self.agent = agent

    async def get(self, _model, _key):
        return self.agent


@pytest.mark.asyncio
async def test_bound_skill_ids_without_agent_returns_empty():
    assert await context_mod.resolve_bound_skill_ids_from_agent(_AgentDB(None), None) == []
    assert await context_mod.resolve_bound_skill_ids_from_agent(_AgentDB(None), uuid4()) == []


@pytest.mark.asyncio
async def test_bound_skill_ids_parse_and_skip_dirty_values():
    """``agent.config`` 里非 UUID 的绑定项只跳过，不影响其余合法项。"""
    keep_a, keep_b = uuid4(), uuid4()
    agent = type("A", (), {"config": {"skill_ids": [str(keep_a), "not-a-uuid", 123, str(keep_b)]}})()

    out = await context_mod.resolve_bound_skill_ids_from_agent(_AgentDB(agent), uuid4())

    assert out == [keep_a, keep_b]
