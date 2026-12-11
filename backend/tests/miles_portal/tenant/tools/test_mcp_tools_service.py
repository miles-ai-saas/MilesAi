"""MCP 工具装配与分发（``services/mcp_tools.py``）。

覆盖：``mcp_service_ids`` 脏绑定、``tools_cache`` 脏条目、参数名还原、
确认策略，以及「服务未同步」的分发失败——这些都是 MCP 侧最常见的线上形态。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import NotFoundError
from miles_portal.tenant.tools.services import mcp_tools as mod


def _service(*, name: str = "svc", tools: list | None = None, sid=None) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(id=sid or uuid4(), name=name, tools_cache=tools if tools is not None else [])


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(tenant_id=uuid4(), user_id=uuid4(), is_superuser=False)


def _db_returning(rows: list) -> AsyncMock:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: list(rows))))
    return db


# --------------------------------------------------------------------------- #
# _bound_service_ids
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("cfg", [None, {}, {"mcp_service_ids": None}, {"mcp_service_ids": []}])
def test_bound_ids_empty_for_missing_config(cfg: object) -> None:
    assert mod._bound_service_ids(cfg) == []  # type: ignore[arg-type]


def test_bound_ids_accepts_single_string_and_skips_invalid_entries() -> None:
    sid = uuid4()
    ids = mod._bound_service_ids({"mcp_service_ids": [str(sid), "not-a-uuid", None, 42]})

    assert ids == [sid]


def test_bound_ids_accepts_bare_string() -> None:
    sid = uuid4()
    assert mod._bound_service_ids({"mcp_service_ids": str(sid)}) == [sid]


def test_bound_ids_tolerates_non_dict_config() -> None:
    assert mod._bound_service_ids(["x"]) == []  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# _cached_tools
# --------------------------------------------------------------------------- #


def test_cached_tools_filters_bad_entries() -> None:
    service = _service(
        tools=[
            {"name": "ok"},
            {"name": "idle_placeholder"},
            {"name": "   "},
            {},
            "not-a-dict",
        ]
    )

    assert mod._cached_tools(service) == [{"name": "ok"}]


def test_cached_tools_handles_missing_cache() -> None:
    assert mod._cached_tools(SimpleNamespace(tools_cache=None)) == []


# --------------------------------------------------------------------------- #
# load_mcp_tool_specs
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_load_specs_returns_empty_without_bindings() -> None:
    db = AsyncMock()

    assert await mod.load_mcp_tool_specs(db, _ctx(), {}) == []
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_specs_builds_neutral_specs() -> None:
    service = _service(
        name="docs",
        tools=[{"name": "search", "description": "d", "inputSchema": {"type": "object"}}, {"name": "noop"}],
    )
    db = _db_returning([service])

    specs = await mod.load_mcp_tool_specs(db, _ctx(), {"mcp_service_ids": [str(service.id)]})

    assert [s.tool_name for s in specs] == ["search", "noop"]
    assert specs[0].input_schema == {"type": "object"}
    assert specs[1].input_schema is None, "脏 inputSchema 降级为 None"
    assert specs[0].service_id == str(service.id)


@pytest.mark.asyncio
async def test_load_specs_drops_non_dict_schema() -> None:
    service = _service(tools=[{"name": "t", "inputSchema": ["bad"]}])
    db = _db_returning([service])

    specs = await mod.load_mcp_tool_specs(db, _ctx(), {"mcp_service_ids": [str(service.id)]})

    assert specs[0].input_schema is None


# --------------------------------------------------------------------------- #
# find_mcp_tool / require_confirmation / meta
# --------------------------------------------------------------------------- #


def test_find_tool_rejects_non_mcp_name() -> None:
    assert mod.find_mcp_tool([_service(tools=[{"name": "t"}])], "plain_tool") is None


def test_find_tool_returns_none_when_not_cached() -> None:
    assert mod.find_mcp_tool([_service(tools=[{"name": "t"}])], "mcp__svc__other") is None


def test_find_tool_matches_composed_name() -> None:
    service = _service(tools=[{"name": "search"}])

    found = mod.find_mcp_tool([service], "mcp__svc__search")

    assert found is not None
    assert found[0] is service
    assert found[1]["name"] == "search"


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"require_confirmation": False}, False),
        ({"require_confirmation": True}, True),
        ({"require_confirmation": "true"}, True),
        ({"annotations": {"readOnlyHint": True}}, False),
        ({"annotations": {"readOnlyHint": "yes"}}, True),
        ({"annotations": "bad"}, True),
        ({}, True),
    ],
)
def test_require_confirmation_policy(entry: dict, expected: bool) -> None:
    assert mod.mcp_tool_require_confirmation(entry) is expected


@pytest.mark.asyncio
async def test_resolve_meta_rejects_non_mcp_name() -> None:
    assert await mod.resolve_mcp_tool_meta(AsyncMock(), _ctx(), "calculator") is None


@pytest.mark.asyncio
async def test_resolve_meta_returns_none_when_missing(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mod, "load_tenant_mcp_services", AsyncMock(return_value=[_service(tools=[{"name": "t"}])]))

    assert await mod.resolve_mcp_tool_meta(AsyncMock(), _ctx(), "mcp__svc__other") is None


@pytest.mark.asyncio
async def test_resolve_meta_maps_service_and_entry(monkeypatch) -> None:  # noqa: ANN001
    service = _service(tools=[{"name": "search", "description": "d", "annotations": {"readOnlyHint": True}}])
    monkeypatch.setattr(mod, "load_tenant_mcp_services", AsyncMock(return_value=[service]))

    meta = await mod.resolve_mcp_tool_meta(AsyncMock(), _ctx(), "mcp__svc__search")

    assert meta is not None
    assert meta["source"] == "mcp"
    assert meta["require_confirmation"] is False
    assert meta["mcp_service_id"] == service.id
    assert meta["mcp_tool_name"] == "search"
    assert meta["name"] == "svc · search"


# --------------------------------------------------------------------------- #
# invoke_mcp_tool_by_slug
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_invoke_missing_tool_is_404(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mod, "load_tenant_mcp_services", AsyncMock(return_value=[]))

    with pytest.raises(NotFoundError, match="未同步"):
        await mod.invoke_mcp_tool_by_slug(AsyncMock(), _ctx(), "mcp__svc__search", {})


@pytest.mark.asyncio
async def test_invoke_restores_wire_param_names(monkeypatch) -> None:  # noqa: ANN001
    entry = {
        "name": "search",
        "inputSchema": {"properties": {"user-id": {"type": "string"}, "q": {"type": "string"}}},
    }
    service = _service(tools=[entry])
    monkeypatch.setattr(mod, "load_tenant_mcp_services", AsyncMock(return_value=[service]))

    manager = MagicMock()
    manager.invoke_tool = AsyncMock(return_value=SimpleNamespace(output={"hits": 1}))
    monkeypatch.setattr(
        "miles_portal.tenant.mcp.services.mcp.McpServiceManager",
        lambda db, ctx: manager,
    )

    out = await mod.invoke_mcp_tool_by_slug(AsyncMock(), _ctx(), "mcp__svc__search", {"user_id": "u1", "q": "x"})

    assert out == {"hits": 1}
    (_sid, tool_name, request), _kwargs = manager.invoke_tool.await_args
    assert tool_name == "search"
    assert request.params == {"user-id": "u1", "q": "x"}


@pytest.mark.asyncio
async def test_load_tenant_services_returns_rows() -> None:
    services = [_service(), _service()]
    db = _db_returning(services)

    out = await mod.load_tenant_mcp_services(db, _ctx())

    assert out == services
