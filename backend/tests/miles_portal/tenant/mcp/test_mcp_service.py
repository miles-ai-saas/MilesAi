"""MCP 服务管理：CRUD、名称冲突、STDIO 校验、同步与试调用。

重点覆盖三类容易静默出错的边界：

- 工具标识（``mcp__{service}__{tool}``）在运行期现算，重名会让调用落到另一个
  服务上，故写侧必须拦住 ident 冲突；
- ``connection_config`` 是自由 JSON，``timeout_sec`` 直接 ``int()`` 会把用户
  输入错误变成 500；
- STDIO 与 HTTP 的 endpoint 形态不同（``stdio://`` 占位符），切换 transport
  时若不清理占位符，同步只会返回"端点未返回工具列表"这类与真实原因无关的报错。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.mcp.models import McpService, McpStatus
from miles_core.tenant import TenantContext
from miles_exec.mcp.constants import McpTransport
from miles_exec.mcp.spec import RunSpec
from miles_integrations.langchain.toolkit.naming import service_ident
from miles_portal.tenant.mcp.schemas.mcp import (
    McpServiceCreate,
    McpServiceUpdate,
    McpToolInvokeRequest,
)
from miles_portal.tenant.mcp.services import mcp as mod
from miles_portal.tenant.mcp.services.mcp import McpServiceManager

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)

HTTP_CFG = {"endpoint_url": "https://mcp.example.com/rpc"}
STDIO_CFG = {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]}


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = list(rows)

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Rows:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_row(**kw) -> McpService:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "weather",
        "endpoint_url": "https://mcp.example.com/rpc",
        "transport": McpTransport.HTTP.value,
        "description": None,
        "connection_config": dict(HTTP_CFG),
        "sync_error": None,
        "tools_cache": [],
        "last_sync_at": None,
        "status": McpStatus.INACTIVE,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return McpService(**{**defaults, **kw})


def make_settings(**kw) -> SimpleNamespace:
    defaults = {
        "mcp_runner_enabled": True,
        "mcp_runner_command_whitelist_set": frozenset({"npx", "node", "python", "python3"}),
        "mcp_runner_npx_package_whitelist_set": frozenset({"@modelcontextprotocol/server-filesystem"}),
    }
    return SimpleNamespace(**{**defaults, **kw})


@pytest.fixture
def svc(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(return_value=None)
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=_Rows([]))

    async def _flush() -> None:
        for call in db.add.call_args_list:
            row = call.args[0]
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if getattr(row, "tools_cache", None) is None:
                row.tools_cache = []
            if getattr(row, "connection_config", None) is None:
                row.connection_config = {}
            if getattr(row, "status", None) is None:
                row.status = McpStatus.INACTIVE
            row.created_at = row.created_at or NOW
            row.updated_at = NOW

    db.flush = AsyncMock(side_effect=_flush)

    async def _refresh(row, *attrs):  # noqa: ANN001, ANN202
        row.created_at = row.created_at or NOW
        row.updated_at = NOW

    db.refresh = AsyncMock(side_effect=_refresh)

    settings = make_settings()
    monkeypatch.setattr(mod, "get_settings", lambda: settings)
    monkeypatch.setattr(mod, "mark_deleted", AsyncMock())

    manager = McpServiceManager(db, make_ctx())
    return SimpleNamespace(service=manager, db=db, settings=settings, ctx=manager.ctx)


# ── 元信息 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_does_not_touch_db(svc) -> None:
    meta = await svc.service.get_meta()
    assert meta is not None
    svc.db.execute.assert_not_awaited()
    svc.db.get.assert_not_awaited()


# ── STDIO 配置校验 ─────────────────────────────────────────────


@pytest.mark.parametrize("cfg", [{}, {"command": "  "}, {"command": None}])
def test_stdio_cfg_requires_command(svc, cfg) -> None:
    with pytest.raises(BadRequestError, match="启动命令"):
        svc.service._validate_stdio_cfg(cfg)


def test_stdio_cfg_rejects_non_list_args(svc) -> None:
    with pytest.raises(BadRequestError, match="args"):
        svc.service._validate_stdio_cfg({"command": "node", "args": 3})


def test_stdio_cfg_rejects_non_dict_env(svc) -> None:
    with pytest.raises(BadRequestError, match="env"):
        svc.service._validate_stdio_cfg({"command": "node", "env": ["A=1"]})


def test_stdio_cfg_accepts_newline_separated_args(svc, monkeypatch) -> None:
    captured: list[RunSpec] = []
    monkeypatch.setattr(mod, "validate_run_spec", lambda spec, **kw: captured.append(spec))

    svc.service._validate_stdio_cfg({"command": "node", "args": "a.js\n\nb.js\n"})

    assert captured[0].args == ["a.js", "b.js"]


def test_stdio_cfg_clamps_timeout_and_normalizes_env(svc, monkeypatch) -> None:
    captured: list[RunSpec] = []
    monkeypatch.setattr(mod, "validate_run_spec", lambda spec, **kw: captured.append(spec))

    svc.service._validate_stdio_cfg({"command": "node", "timeout_sec": 999, "env": {"PORT": 1}})
    svc.service._validate_stdio_cfg({"command": "node", "timeout_sec": 0})

    assert captured[0].max_runtime_sec == 120
    assert captured[0].env == {"PORT": "1"}
    assert captured[1].max_runtime_sec == 1


def test_stdio_cfg_maps_bad_timeout_to_400(svc) -> None:
    # 用户填 "abc" 时 int() 会抛 ValueError 冒成 500
    with pytest.raises(BadRequestError, match="timeout_sec"):
        svc.service._validate_stdio_cfg({"command": "node", "timeout_sec": "abc"})
    with pytest.raises(BadRequestError, match="timeout_sec"):
        svc.service._validate_stdio_cfg({"command": "node", "timeout_sec": [1]})


def test_stdio_cfg_network_mode_allow(svc, monkeypatch) -> None:
    captured: list[RunSpec] = []
    monkeypatch.setattr(mod, "validate_run_spec", lambda spec, **kw: captured.append(spec))

    svc.service._validate_stdio_cfg({"command": "node", "network_mode": "ALLOW"})

    assert captured[0].network_mode.value == "allow"


def test_stdio_cfg_rejects_unlisted_command(svc) -> None:
    with pytest.raises(BadRequestError, match="白名单"):
        svc.service._validate_stdio_cfg({"command": "bash"})


def test_stdio_cfg_rejects_unlisted_npx_package(svc) -> None:
    with pytest.raises(BadRequestError, match="npx 包不在白名单"):
        svc.service._validate_stdio_cfg({"command": "npx", "args": ["-y", "evil-pkg"]})


def test_stdio_cfg_rejects_npx_without_package(svc) -> None:
    with pytest.raises(BadRequestError, match="npm 包名"):
        svc.service._validate_stdio_cfg({"command": "npx", "args": ["-y"]})


# ── endpoint 归一化 ────────────────────────────────────────────


def test_resolve_endpoint_fills_stdio_placeholder(svc) -> None:
    body = McpServiceCreate(name=" fs ", transport="stdio", connection_config=dict(STDIO_CFG))
    endpoint, transport, cfg = svc.service._resolve_endpoint(body)

    assert endpoint == "stdio://fs"
    assert transport == McpTransport.STDIO.value
    assert cfg["command"] == "npx"


def test_resolve_endpoint_requires_url_for_http(svc) -> None:
    with pytest.raises(BadRequestError, match="端点 URL"):
        svc.service._resolve_endpoint(McpServiceCreate(name="x", transport="http"))


def test_resolve_endpoint_stores_endpoint_in_config(svc) -> None:
    body = McpServiceCreate(name="x", transport="sse", endpoint_url=" https://a.example/mcp ")
    endpoint, transport, cfg = svc.service._resolve_endpoint(body)

    assert endpoint == "https://a.example/mcp"
    assert transport == McpTransport.SSE.value
    assert cfg["endpoint_url"] == "https://a.example/mcp"


def test_resolve_endpoint_unknown_transport_defaults_to_sse(svc) -> None:
    body = McpServiceCreate(name="x", transport="carrier-pigeon", endpoint_url="https://a.example/mcp")
    _, transport, _ = svc.service._resolve_endpoint(body)
    assert transport == McpTransport.SSE.value


# ── 读取 / 删除 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_service_returns_row(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.service.get_service(row.id)

    assert out.id == row.id
    assert out.transport == McpTransport.HTTP.value


@pytest.mark.asyncio
async def test_get_service_missing_raises(svc) -> None:
    svc.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.service.get_service(uuid4())


@pytest.mark.asyncio
async def test_get_service_soft_deleted_raises(svc) -> None:
    row = make_row(description=None)
    row.deleted_at = NOW
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(NotFoundError):
        await svc.service.get_service(row.id)


@pytest.mark.asyncio
async def test_get_service_blocks_cross_tenant(svc) -> None:
    row = make_row(tenant_id=uuid4())
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(ForbiddenError):
        await svc.service.get_service(row.id)


@pytest.mark.asyncio
async def test_delete_service_soft_deletes(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.service.delete_service(row.id)

    mod.mark_deleted.assert_awaited_once_with(svc.db, row)


@pytest.mark.asyncio
async def test_delete_service_missing_raises(svc) -> None:
    svc.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.service.delete_service(uuid4())


@pytest.mark.asyncio
async def test_delete_service_blocks_cross_tenant(svc) -> None:
    row = make_row(tenant_id=uuid4())
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(ForbiddenError):
        await svc.service.delete_service(row.id)
    mod.mark_deleted.assert_not_awaited()


# ── 列表 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_services_paginates(svc) -> None:
    rows = [make_row(), make_row(name="other")]
    svc.db.scalar = AsyncMock(return_value=2)
    svc.db.execute = AsyncMock(return_value=_Rows(rows))

    page = await svc.service.list_services(PageParams(page=2, size=5))

    assert page.total == 2
    assert [item.name for item in page.items] == ["weather", "other"]
    assert page.page == 2
    assert page.size == 5


@pytest.mark.asyncio
async def test_list_services_total_none_defaults_to_zero(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=None)
    svc.db.execute = AsyncMock(return_value=_Rows([]))

    page = await svc.service.list_services(PageParams(page=1, size=10))

    assert page.total == 0


@pytest.mark.asyncio
async def test_list_services_all_tab_has_no_transport_filter(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))
    svc.db.scalar = AsyncMock(return_value=0)

    await svc.service.list_services(PageParams(page=1, size=10), transport_tab="all")

    sql = str(svc.db.execute.await_args.args[0])
    assert "transport IN" not in sql


@pytest.mark.asyncio
async def test_list_services_transport_tab_filters(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))
    svc.db.scalar = AsyncMock(return_value=0)

    await svc.service.list_services(PageParams(page=1, size=10), transport_tab="stdio")

    assert "transport IN" in str(svc.db.execute.await_args.args[0])


# ── 名称 / ident 冲突 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_assert_name_available_reports_clash(svc) -> None:
    # 中文名清洗后塌缩成 svc_<hash>；把服务名起成对手的 ident 即可确定性撞车
    other = "天气"
    svc.db.execute = AsyncMock(return_value=_Rows([other]))

    with pytest.raises(BadRequestError, match=other):
        await svc.service._assert_name_available(service_ident(other))


@pytest.mark.asyncio
async def test_assert_name_available_allows_distinct_names(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows(["alpha", "beta"]))
    await svc.service._assert_name_available("gamma")


@pytest.mark.asyncio
async def test_assert_name_available_excludes_self(svc) -> None:
    service_id = uuid4()
    svc.db.execute = AsyncMock(return_value=_Rows(["my_service"]))

    await svc.service._assert_name_available("my_service", exclude_id=service_id)

    sql = str(svc.db.execute.await_args.args[0])
    assert "!=" in sql


# ── 创建 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_service_normalizes_and_persists(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))

    out = await svc.service.create_service(McpServiceCreate(name="  weather  ", transport="http", description="  ", endpoint_url="https://m.example/rpc"))

    assert out.name == "weather"
    assert out.description is None
    assert out.endpoint_url == "https://m.example/rpc"
    assert out.transport == McpTransport.HTTP.value
    assert out.connection_config["endpoint_url"] == "https://m.example/rpc"
    svc.db.add.assert_called_once()


@pytest.mark.asyncio
async def test_create_service_rejects_ident_collision(svc) -> None:
    other = "天气"
    svc.db.execute = AsyncMock(return_value=_Rows([other]))

    with pytest.raises(BadRequestError, match="工具标识"):
        await svc.service.create_service(McpServiceCreate(name=service_ident(other), transport="http", endpoint_url="https://m.example/rpc"))
    svc.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_stdio_service_validates_config(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))

    with pytest.raises(BadRequestError, match="启动命令"):
        await svc.service.create_service(McpServiceCreate(name="fs", transport="stdio"))


@pytest.mark.asyncio
async def test_create_stdio_service_sets_placeholder_endpoint(svc) -> None:
    svc.db.execute = AsyncMock(return_value=_Rows([]))

    out = await svc.service.create_service(McpServiceCreate(name="fs", transport="stdio", connection_config=dict(STDIO_CFG)))

    assert out.endpoint_url == "stdio://fs"


# ── 更新 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_service_renames_with_collision_guard(svc) -> None:
    row = make_row(name="weather")
    svc.db.get = AsyncMock(return_value=row)
    svc.db.execute = AsyncMock(return_value=_Rows(["weather"]))

    out = await svc.service.update_service(row.id, McpServiceUpdate(name=" forecast "))

    assert out.name == "forecast"
    svc.db.execute.assert_awaited()


@pytest.mark.asyncio
async def test_update_service_keeps_name_when_unchanged(svc) -> None:
    row = make_row(name="weather")
    svc.db.get = AsyncMock(return_value=row)

    await svc.service.update_service(row.id, McpServiceUpdate(name="weather"))

    # 名称没变就不必再做全租户 ident 比对
    svc.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_service_rejects_taken_name(svc) -> None:
    row = make_row(name="weather")
    svc.db.get = AsyncMock(return_value=row)
    other = "天气"
    svc.db.execute = AsyncMock(return_value=_Rows([other]))

    with pytest.raises(BadRequestError, match="工具标识"):
        await svc.service.update_service(row.id, McpServiceUpdate(name=service_ident(other)))


@pytest.mark.asyncio
async def test_update_service_clears_description(svc) -> None:
    row = make_row(description="旧描述")
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.service.update_service(row.id, McpServiceUpdate(description="   "))

    assert out.description is None


@pytest.mark.asyncio
async def test_update_service_replaces_connection_config(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.service.update_service(row.id, McpServiceUpdate(connection_config={"headers": {"X-Token": "t"}}))

    assert out.connection_config == {"headers": {"X-Token": "t"}}


@pytest.mark.asyncio
async def test_update_service_switch_to_stdio_backfills_endpoint(svc) -> None:
    row = make_row(transport=McpTransport.HTTP.value)
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.service.update_service(
        row.id,
        McpServiceUpdate(transport="stdio", connection_config=dict(STDIO_CFG)),
    )

    assert out.transport == McpTransport.STDIO.value
    assert out.endpoint_url == "stdio://weather"


@pytest.mark.asyncio
async def test_update_service_switch_to_stdio_without_command_raises(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="启动命令"):
        await svc.service.update_service(row.id, McpServiceUpdate(transport="stdio"))


@pytest.mark.asyncio
async def test_update_service_switch_to_http_requires_real_endpoint(svc) -> None:
    row = make_row(transport=McpTransport.STDIO.value, endpoint_url="stdio://weather", connection_config=dict(STDIO_CFG))
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="端点 URL"):
        await svc.service.update_service(row.id, McpServiceUpdate(transport="http"))


@pytest.mark.asyncio
async def test_update_service_switch_to_http_with_endpoint(svc) -> None:
    row = make_row(transport=McpTransport.STDIO.value, endpoint_url="stdio://weather", connection_config=dict(STDIO_CFG))
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.service.update_service(
        row.id,
        McpServiceUpdate(transport="http", endpoint_url="https://m.example/rpc"),
    )

    assert out.transport == McpTransport.HTTP.value
    assert out.endpoint_url == "https://m.example/rpc"


@pytest.mark.asyncio
async def test_update_service_rejects_blank_endpoint_for_http(svc) -> None:
    row = make_row(endpoint_url="")
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="端点 URL"):
        await svc.service.update_service(row.id, McpServiceUpdate(description="x"))


@pytest.mark.asyncio
async def test_update_service_missing_raises(svc) -> None:
    svc.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.service.update_service(uuid4(), McpServiceUpdate(name="x"))


@pytest.mark.asyncio
async def test_update_service_blocks_cross_tenant(svc) -> None:
    row = make_row(tenant_id=uuid4())
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(ForbiddenError):
        await svc.service.update_service(row.id, McpServiceUpdate(name="x"))


# ── 远端同步 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sync_service_missing_raises(svc) -> None:
    svc.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.service.sync_service(uuid4())


@pytest.mark.asyncio
async def test_sync_service_blocks_cross_tenant(svc) -> None:
    row = make_row(tenant_id=uuid4())
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(ForbiddenError):
        await svc.service.sync_service(row.id)


@pytest.mark.asyncio
async def test_sync_service_stores_tools_and_marks_active(svc, monkeypatch) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    tools = [{"name": "get_weather", "description": "查天气"}]
    monkeypatch.setattr(mod, "fetch_mcp_tools", AsyncMock(return_value=tools))

    result = await svc.service.sync_service(row.id)

    assert result.tools == tools
    assert row.status is McpStatus.ACTIVE
    assert row.sync_error is None
    assert row.last_sync_at == result.synced_at
    assert row.tools_cache == tools


@pytest.mark.asyncio
async def test_sync_service_records_error_and_reraises(svc, monkeypatch) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    monkeypatch.setattr(mod, "fetch_mcp_tools", AsyncMock(side_effect=BadRequestError("MCP HTTP 401: 无权限")))

    with pytest.raises(BadRequestError, match="401"):
        await svc.service.sync_service(row.id)

    assert row.status is McpStatus.ERROR
    assert row.sync_error == "MCP HTTP 401: 无权限"
    svc.db.flush.assert_awaited()


@pytest.mark.asyncio
async def test_sync_service_empty_tools_writes_placeholder(svc, monkeypatch) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    monkeypatch.setattr(mod, "fetch_mcp_tools", AsyncMock(return_value=[]))

    result = await svc.service.sync_service(row.id)

    # 占位工具让 UI 能显示失败原因，而不是空白列表
    assert row.status is McpStatus.ERROR
    assert result.tools == [{"name": "weather_placeholder", "description": row.sync_error}]
    assert row.sync_error


# ── STDIO 同步 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sync_stdio_disabled_marks_error(svc) -> None:
    row = make_row(transport=McpTransport.STDIO.value, endpoint_url="stdio://fs", connection_config=dict(STDIO_CFG))
    svc.db.get = AsyncMock(return_value=row)
    svc.settings.mcp_runner_enabled = False

    with pytest.raises(BadRequestError, match="MCP Runner"):
        await svc.service.sync_service(row.id)

    assert row.status is McpStatus.ERROR
    assert "MCP_RUNNER_ENABLED" in (row.sync_error or "")


@pytest.mark.asyncio
async def test_sync_stdio_success_uses_runner(svc, monkeypatch) -> None:
    row = make_row(transport=McpTransport.STDIO.value, endpoint_url="stdio://fs", connection_config=dict(STDIO_CFG))
    svc.db.get = AsyncMock(return_value=row)
    tools = [{"name": "read_file", "description": "读文件"}]
    list_tools = AsyncMock(return_value=tools)

    audit = MagicMock()

    class _AuditCtx:
        async def __aenter__(self):
            audit.enter()

        async def __aexit__(self, *exc):
            audit.exit()
            return False

    monkeypatch.setattr(mod, "RunnerClient", lambda: SimpleNamespace(list_tools=list_tools))
    monkeypatch.setattr(mod, "build_run_spec", MagicMock(return_value="spec"))
    monkeypatch.setattr(mod, "record_runner_session", MagicMock(return_value=_AuditCtx()))

    result = await svc.service.sync_service(row.id)

    assert result.tools == tools
    assert row.status is McpStatus.ACTIVE
    list_tools.assert_awaited_once_with("spec", row.connection_config)
    audit.enter.assert_called_once()
    audit.exit.assert_called_once()


@pytest.mark.asyncio
async def test_sync_stdio_empty_writes_placeholder(svc, monkeypatch) -> None:
    row = make_row(transport=McpTransport.STDIO.value, endpoint_url="stdio://fs", connection_config=dict(STDIO_CFG))
    svc.db.get = AsyncMock(return_value=row)

    class _AuditCtx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(mod, "RunnerClient", lambda: SimpleNamespace(list_tools=AsyncMock(return_value=[])))
    monkeypatch.setattr(mod, "build_run_spec", MagicMock(return_value="spec"))
    monkeypatch.setattr(mod, "record_runner_session", MagicMock(return_value=_AuditCtx()))

    result = await svc.service.sync_service(row.id)

    assert row.status is McpStatus.ERROR
    assert result.tools == [{"name": "weather_placeholder", "description": row.sync_error}]


@pytest.mark.asyncio
async def test_sync_stdio_runner_error_marks_error_and_reraises(svc, monkeypatch) -> None:
    row = make_row(transport=McpTransport.STDIO.value, endpoint_url="stdio://fs", connection_config=dict(STDIO_CFG))
    svc.db.get = AsyncMock(return_value=row)

    class _AuditCtx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(
        mod,
        "RunnerClient",
        lambda: SimpleNamespace(list_tools=AsyncMock(side_effect=BadRequestError("Runner 启动失败"))),
    )
    monkeypatch.setattr(mod, "build_run_spec", MagicMock(return_value="spec"))
    monkeypatch.setattr(mod, "record_runner_session", MagicMock(return_value=_AuditCtx()))

    with pytest.raises(BadRequestError, match="Runner 启动失败"):
        await svc.service.sync_service(row.id)

    assert row.status is McpStatus.ERROR
    assert row.sync_error == "Runner 启动失败"


# ── 试调用 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invoke_tool_missing_service_raises(svc) -> None:
    svc.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await svc.service.invoke_tool(uuid4(), "get_weather", McpToolInvokeRequest())


@pytest.mark.asyncio
async def test_invoke_tool_blocks_cross_tenant(svc) -> None:
    row = make_row(tenant_id=uuid4())
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(ForbiddenError):
        await svc.service.invoke_tool(row.id, "get_weather", McpToolInvokeRequest())


@pytest.mark.asyncio
async def test_invoke_tool_requires_cached_tool(svc) -> None:
    row = make_row(tools_cache=[{"name": "get_weather"}])
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(NotFoundError, match="MCP 工具不存在"):
        await svc.service.invoke_tool(row.id, "drop_database", McpToolInvokeRequest())


@pytest.mark.asyncio
async def test_invoke_tool_remote_returns_payload(svc, monkeypatch) -> None:
    row = make_row(tools_cache=[{"name": "get_weather"}])
    svc.db.get = AsyncMock(return_value=row)
    remote = AsyncMock(return_value={"text": "晴", "isError": False})
    monkeypatch.setattr(mod, "remote_invoke_mcp_tool", remote)

    out = await svc.service.invoke_tool(row.id, "get_weather", McpToolInvokeRequest(params={"city": "上海"}))

    assert out.service_id == row.id
    assert out.tool_name == "get_weather"
    assert out.output["text"] == "晴"
    remote.assert_awaited_once_with(
        row.endpoint_url,
        "get_weather",
        {"city": "上海"},
        transport=McpTransport.HTTP,
        connection_config=row.connection_config,
    )


@pytest.mark.asyncio
async def test_invoke_tool_stdio_disabled_raises(svc) -> None:
    row = make_row(
        transport=McpTransport.STDIO.value,
        endpoint_url="stdio://fs",
        connection_config=dict(STDIO_CFG),
        tools_cache=[{"name": "read_file"}],
    )
    svc.db.get = AsyncMock(return_value=row)
    svc.settings.mcp_runner_enabled = False

    with pytest.raises(BadRequestError, match="MCP Runner"):
        await svc.service.invoke_tool(row.id, "read_file", McpToolInvokeRequest())


@pytest.mark.asyncio
async def test_invoke_tool_stdio_uses_runner(svc, monkeypatch) -> None:
    row = make_row(
        transport=McpTransport.STDIO.value,
        endpoint_url="stdio://fs",
        connection_config=dict(STDIO_CFG),
        tools_cache=[{"name": "read_file"}],
    )
    svc.db.get = AsyncMock(return_value=row)
    call_tool = AsyncMock(return_value={"text": "内容"})
    monkeypatch.setattr(mod, "RunnerClient", lambda: SimpleNamespace(call_tool=call_tool))
    monkeypatch.setattr(mod, "build_run_spec", MagicMock(return_value="spec"))

    class _AuditCtx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    record = MagicMock(return_value=_AuditCtx())
    monkeypatch.setattr(mod, "record_runner_session", record)

    out = await svc.service.invoke_tool(row.id, "read_file", McpToolInvokeRequest(params={"path": "/a.txt"}))

    assert out.output == {"text": "内容"}
    call_tool.assert_awaited_once_with("spec", "read_file", {"path": "/a.txt"}, row.connection_config)
    # 试调用同样要留审计，且带上 tool_name
    assert record.call_args.kwargs["tool_name"] == "read_file"
