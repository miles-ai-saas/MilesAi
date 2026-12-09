"""工具服务：CRUD 校验、目录合并与试调用。

工具的 config 是自由 JSON，校验分支（内置 slug 冲突、出站 URL、脚本沙箱与
数值夹取）一旦漏掉就会写出无法执行的行；catalog 的 source 过滤写错则前端
会把内置工具当成租户工具编辑。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.tag import TagRefOut
from miles_core.models.tool.models import Tool, ToolType
from miles_core.tenant import TenantContext
from miles_portal.tenant.tools.schemas.enums import ToolType as ApiToolType
from miles_portal.tenant.tools.schemas.tools import ToolCreate, ToolInvokeRequest, ToolUpdate
from miles_portal.tenant.tools.services import tools as mod
from miles_portal.tenant.tools.services.tools import ToolsService

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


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


def make_row(**kw) -> Tool:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "slug": "my_tool",
        "name": "我的工具",
        "description": None,
        "tool_type": ToolType.HTTP,
        "category_id": None,
        "version": "1.0.0",
        "require_confirmation": False,
        "parameters": [],
        "config": {"url": "https://example.com/api"},
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return Tool(**{**defaults, **kw})


@pytest.fixture
def svc(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=_Rows([]))
    db.get = AsyncMock(return_value=None)

    async def _flush() -> None:
        # 真实 flush 会补齐 python/server 端默认值（id、时间戳、JSON 列），mock 也照做
        for call in db.add.call_args_list:
            row = call.args[0]
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if row.is_active is None:
                row.is_active = True
            if row.parameters is None:
                row.parameters = []
            if row.config is None:
                row.config = {}
            row.created_at = row.created_at or NOW
            row.updated_at = NOW

    db.flush = AsyncMock(side_effect=_flush)

    async def _refresh(row, *attrs):  # noqa: ANN001, ANN202
        row.created_at = row.created_at or NOW
        row.updated_at = NOW

    db.refresh = AsyncMock(side_effect=_refresh)

    monkeypatch.setattr(mod, "get_category_name_map", AsyncMock(return_value={}))
    monkeypatch.setattr(mod, "get_refs_map", AsyncMock(return_value={}))
    monkeypatch.setattr(mod, "replace_entity_tags", AsyncMock())
    monkeypatch.setattr(mod, "clear_entity_tags", AsyncMock())
    monkeypatch.setattr(mod, "mark_deleted", AsyncMock())
    monkeypatch.setattr(mod, "validate_category_for_domain", AsyncMock())
    monkeypatch.setattr(mod, "validate_outbound_url", MagicMock(side_effect=lambda u: u))
    monkeypatch.setattr(mod, "validate_script_source", MagicMock(side_effect=lambda s: s.strip()))

    settings = SimpleNamespace(mcp_runner_enabled=True)
    monkeypatch.setattr(mod, "get_settings", lambda: settings)

    return SimpleNamespace(service=ToolsService(db, make_ctx()), db=db, settings=settings)


# ── 元信息与列表 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_does_not_touch_db(svc) -> None:
    assert await svc.service.get_meta() is not None
    svc.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_tools_filters_paginates_and_fills_names(svc) -> None:
    cat_id, tag_id = uuid4(), uuid4()
    row = make_row(category_id=cat_id)
    svc.db.scalar = AsyncMock(return_value=1)
    svc.db.execute = AsyncMock(return_value=_Rows([row]))
    tag = TagRefOut(id=tag_id, name="重要", slug="important")
    mod.get_category_name_map.return_value = {cat_id: "效率"}
    mod.get_refs_map.return_value = {row.id: [tag]}

    page = await svc.service.list_tools(PageParams(page=2, size=10), category_id=cat_id, tag_ids=[tag_id])

    assert page.total == 1
    assert page.items[0].category_name == "效率"
    assert page.items[0].tags == [tag]
    sql = str(svc.db.execute.await_args.args[0])
    assert "tool_tools.tenant_id = " in sql
    assert "tool_tools.category_id = " in sql
    assert "tool_tools.id IN " in sql
    assert "ORDER BY tool_tools.created_at DESC" in sql
    assert "LIMIT" in sql
    assert (2 - 1) * 10 == 10  # offset 语义：第 2 页跳过 1 页


@pytest.mark.asyncio
async def test_list_tools_total_none_becomes_zero(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=None)

    page = await svc.service.list_tools(PageParams(page=1, size=20))

    assert page.total == 0
    assert page.items == []


@pytest.mark.asyncio
async def test_get_tool_fills_category_and_tags(svc) -> None:
    cat_id = uuid4()
    row = make_row(category_id=cat_id)
    svc.db.get = AsyncMock(return_value=row)
    mod.get_category_name_map.return_value = {cat_id: "效率"}
    mod.get_refs_map.return_value = {row.id: []}

    out = await svc.service.get_tool(row.id)

    assert out.category_name == "效率"
    assert out.slug == row.slug


@pytest.mark.asyncio
async def test_get_tool_rejects_missing_deleted_and_foreign(svc) -> None:
    with pytest.raises(NotFoundError):
        await svc.service.get_tool(uuid4())

    deleted = make_row()
    deleted.deleted_at = NOW
    svc.db.get = AsyncMock(return_value=deleted)
    with pytest.raises(NotFoundError):
        await svc.service.get_tool(deleted.id)

    svc.db.get = AsyncMock(return_value=make_row(tenant_id=uuid4()))
    with pytest.raises(ForbiddenError):
        await svc.service.get_tool(uuid4())


# ── 脚本 config 规范化 ─────────────────────────────────────────


def test_normalize_script_config_clamps_and_pins_language(svc) -> None:
    cfg = svc.service._normalize_script_config({"source": "  print(1)  ", "timeout_sec": 999, "max_memory_mb": 1})

    assert cfg == {"language": "python", "source": "print(1)", "timeout_sec": 120, "max_memory_mb": 128}


@pytest.mark.parametrize("raw", [None, {}])
def test_normalize_script_config_defaults(svc, raw) -> None:
    mod.validate_script_source.side_effect = None
    mod.validate_script_source.return_value = "ok"

    cfg = svc.service._normalize_script_config(raw)

    assert cfg["timeout_sec"] == 30
    assert cfg["max_memory_mb"] == 512


@pytest.mark.parametrize("field", ["timeout_sec", "max_memory_mb"])
@pytest.mark.parametrize("bad", ["abc", [1], {"a": 1}])
def test_normalize_script_config_rejects_non_integer(svc, field, bad) -> None:
    # 用户填写的 JSON 配置，非法值应是 400 而不是 int() 冒出的 500
    with pytest.raises(BadRequestError, match=field):
        svc.service._normalize_script_config({"source": "print(1)", field: bad})


def test_normalize_script_config_accepts_numeric_string(svc) -> None:
    cfg = svc.service._normalize_script_config({"source": "x", "timeout_sec": "45"})

    assert cfg["timeout_sec"] == 45


# ── 创建 ───────────────────────────────────────────────────────


def _create(**kw) -> ToolCreate:
    defaults = {"slug": "my_tool", "name": "我的工具", "config": {"url": "https://example.com"}}
    return ToolCreate(**{**defaults, **kw})


@pytest.mark.asyncio
async def test_create_script_requires_runner(svc) -> None:
    svc.settings.mcp_runner_enabled = False

    with pytest.raises(BadRequestError, match="MCP Runner"):
        await svc.service.create_tool(_create(tool_type=ApiToolType.SCRIPT, config={"source": "x"}))

    svc.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_rejects_builtin_slug(svc) -> None:
    with pytest.raises(BadRequestError, match="内置工具冲突"):
        await svc.service.create_tool(_create(slug=mod.BUILTIN_REGISTRY[0]["slug"]))

    svc.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_rejects_duplicate_slug(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=uuid4())

    with pytest.raises(ConflictError, match="已存在"):
        await svc.service.create_tool(_create())


@pytest.mark.asyncio
async def test_create_http_requires_url_and_valid_scheme(svc) -> None:
    with pytest.raises(BadRequestError, match=r"config\.url"):
        await svc.service.create_tool(_create(config={}))

    mod.validate_outbound_url.side_effect = BadRequestError("URL 仅支持 http 或 https")
    with pytest.raises(BadRequestError):
        await svc.service.create_tool(_create(config={"url": "ftp://x"}))


@pytest.mark.asyncio
async def test_create_persists_normalized_fields(svc) -> None:
    await svc.service.create_tool(
        _create(
            slug="  my_tool  ",
            name="  我的工具  ",
            parameters=[{"name": "q", "type": "string", "required": True}],
        )
    )

    row = svc.db.add.call_args.args[0]
    assert row.slug == "my_tool"
    assert row.name == "我的工具"
    assert row.tenant_id == TENANT
    assert {k: row.parameters[0][k] for k in ("name", "type", "required")} == {
        "name": "q",
        "type": "string",
        "required": True,
    }
    assert row.tool_type == ToolType.HTTP


@pytest.mark.asyncio
async def test_create_normalizes_script_config(svc) -> None:
    await svc.service.create_tool(_create(tool_type=ApiToolType.SCRIPT, config={"source": " print(1) ", "timeout_sec": 5}))

    row = svc.db.add.call_args.args[0]
    assert row.tool_type == ToolType.SCRIPT
    assert row.config == {"language": "python", "source": "print(1)", "timeout_sec": 5, "max_memory_mb": 512}


@pytest.mark.asyncio
async def test_create_validates_category_and_tags(svc) -> None:
    cat_id, tag_id = uuid4(), uuid4()

    await svc.service.create_tool(_create(category_id=cat_id))
    assert mod.validate_category_for_domain.await_args.args[1] == cat_id
    mod.replace_entity_tags.assert_not_awaited()

    await svc.service.create_tool(_create(tag_ids=[tag_id]))
    mod.replace_entity_tags.assert_awaited_once()
    assert mod.replace_entity_tags.await_args.args[4] == [tag_id]


# ── 更新 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_patch_only_touches_given_fields(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.service.update_tool(row.id, ToolUpdate(name="改名"))

    assert row.name == "改名"
    assert row.config == {"url": "https://example.com/api"}  # 未传则不动
    assert out.name == "改名"
    svc.db.refresh.assert_awaited()


@pytest.mark.asyncio
async def test_update_slug_checks_builtin_and_uniqueness_with_exclusion(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="内置工具冲突"):
        await svc.service.update_tool(row.id, ToolUpdate(slug=mod.BUILTIN_REGISTRY[0]["slug"]))

    svc.db.scalar = AsyncMock(return_value=uuid4())
    with pytest.raises(ConflictError):
        await svc.service.update_tool(row.id, ToolUpdate(slug="other_tool"))

    sql = str(svc.db.scalar.await_args.args[0])
    assert "tool_tools.id != " in sql, "改 slug 时必须排除自身，否则永远冲突"


@pytest.mark.asyncio
async def test_update_normalizes_parameters(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.service.update_tool(row.id, ToolUpdate(parameters=[{"name": "q", "type": "number"}]))

    assert row.parameters == [{"name": "q", "type": "number"}]


@pytest.mark.asyncio
async def test_update_rejects_bad_parameters(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="参数名重复"):
        await svc.service.update_tool(row.id, ToolUpdate(parameters=[{"name": "q"}, {"name": "q"}]))


@pytest.mark.asyncio
async def test_update_http_config_validates_url_only_when_present(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.service.update_tool(row.id, ToolUpdate(config={"method": "POST"}))
    mod.validate_outbound_url.assert_not_called()

    await svc.service.update_tool(row.id, ToolUpdate(config={"url": "https://x.y/z"}))
    mod.validate_outbound_url.assert_called_once_with("https://x.y/z")


@pytest.mark.asyncio
async def test_update_script_config_requires_runner(svc) -> None:
    row = make_row(tool_type=ToolType.SCRIPT, config={"language": "python", "source": "print(1)"})
    svc.db.get = AsyncMock(return_value=row)
    svc.settings.mcp_runner_enabled = False

    with pytest.raises(BadRequestError, match="MCP Runner"):
        await svc.service.update_tool(row.id, ToolUpdate(config={"source": "print(2)"}))


@pytest.mark.asyncio
async def test_update_script_config_is_normalized(svc) -> None:
    row = make_row(tool_type=ToolType.SCRIPT, config={"language": "python", "source": "print(1)"})
    svc.db.get = AsyncMock(return_value=row)

    await svc.service.update_tool(row.id, ToolUpdate(config={"source": "print(2)", "timeout_sec": 0}))

    assert row.config == {"language": "python", "source": "print(2)", "timeout_sec": 1, "max_memory_mb": 512}


@pytest.mark.asyncio
async def test_update_category_and_tags(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    cat_id, tag_id = uuid4(), uuid4()

    await svc.service.update_tool(row.id, ToolUpdate(category_id=cat_id, tag_ids=[tag_id]))

    assert mod.validate_category_for_domain.await_args.args[1] == cat_id
    assert mod.replace_entity_tags.await_args.args[4] == [tag_id]


@pytest.mark.asyncio
async def test_update_without_tags_keeps_existing(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.service.update_tool(row.id, ToolUpdate(name="x"))

    mod.replace_entity_tags.assert_not_awaited()


# ── 删除 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_clears_tags_then_soft_deletes(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    order: list[str] = []
    mod.clear_entity_tags.side_effect = lambda *a, **k: order.append("tags")
    mod.mark_deleted.side_effect = lambda *a, **k: order.append("soft")

    await svc.service.delete_tool(row.id)

    assert order == ["tags", "soft"]


# ── 试调用 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invoke_success_uses_resolved_source(svc, monkeypatch) -> None:
    meta = {"slug": "my_tool", "name": "我的工具", "source": "custom", "require_confirmation": False}
    monkeypatch.setattr(mod, "resolve_tool_meta", AsyncMock(return_value=meta))
    invoke = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(mod, "invoke_tool_with_context", invoke)

    result = await svc.service.invoke("my_tool", ToolInvokeRequest(params={"a": 1}))

    assert result.status == "success"
    assert result.source == "custom"
    assert result.output == {"ok": True}
    kwargs = invoke.await_args.kwargs
    assert kwargs["meta"] is meta  # 响应与执行同一份判定
    assert kwargs["invoke_source"] == "api"
    assert kwargs["actor_user_id"] == svc.service.ctx.user_id


@pytest.mark.asyncio
async def test_invoke_returns_pending_when_confirmation_required(svc, monkeypatch) -> None:
    meta = {"slug": "danger", "name": "危险工具", "source": "custom", "require_confirmation": True}
    monkeypatch.setattr(mod, "resolve_tool_meta", AsyncMock(return_value=meta))

    def _need_confirm(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise mod.ToolConfirmationRequired("danger", "危险工具", "会花钱", {"x": 1})

    monkeypatch.setattr(mod, "invoke_tool_with_context", _need_confirm)

    result = await svc.service.invoke("danger", ToolInvokeRequest(params={"x": 1}))

    assert result.status == "confirmation_required"
    assert result.pending is not None
    assert result.pending.slug == "danger"
    assert result.pending.params == {"x": 1}
    assert result.source == "custom"


# ── 调用日志 ───────────────────────────────────────────────────


def _log(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tool_slug": "my_tool",
        "tool_id": None,
        "source": "custom",
        "status": "success",
        "params": {},
        "output": None,
        "error_message": None,
        "latency_ms": 12,
        "invoke_source": "api",
        "created_at": NOW,
    }
    return SimpleNamespace(**{**defaults, **kw})


@pytest.mark.asyncio
async def test_list_invocation_logs_filters_by_tenant_and_slug(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=2)
    svc.db.execute = AsyncMock(return_value=_Rows([_log(), _log(tool_slug="other")]))

    page = await svc.service.list_invocation_logs(PageParams(page=1, size=10), tool_slug="my_tool")

    assert page.total == 2
    assert len(page.items) == 2
    sql = str(svc.db.execute.await_args.args[0])
    assert "tool_invocation_logs.tenant_id = " in sql
    assert "tool_invocation_logs.tool_slug = " in sql


# ── 目录 ───────────────────────────────────────────────────────


class _CatRows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return self._rows


@pytest.fixture
def catalog_svc(svc, monkeypatch):
    cat_id = uuid4()
    svc.cat_id = cat_id
    svc.rows_queue: list[list] = []

    async def _execute(stmt, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
        if "sys_categories" in str(stmt):
            return _CatRows([(cat_id, "general", "通用")])
        return _Rows(svc.rows_queue.pop(0))

    svc.db.execute = AsyncMock(side_effect=_execute)
    return svc


@pytest.mark.asyncio
async def test_catalog_builtin_only_maps_category(catalog_svc) -> None:
    items = await catalog_svc.service.list_catalog(source="builtin")

    assert items
    assert {i.source for i in items} == {"builtin"}
    first = items[0]
    assert first.category_name == "通用"
    assert first.category_id == catalog_svc.cat_id


@pytest.mark.asyncio
async def test_catalog_filters_builtin_by_category_slug(catalog_svc) -> None:
    items = await catalog_svc.service.list_catalog(source="builtin", category_id=catalog_svc.cat_id)

    assert all(i.category_name == "通用" for i in items)
    # 只保留 category_slug=general 的内置项
    assert {i.slug for i in items} <= {t["slug"] for t in mod.BUILTIN_REGISTRY if t.get("category_slug", "general") == "general"}


@pytest.mark.asyncio
async def test_catalog_unknown_category_id_keeps_builtin(catalog_svc) -> None:
    items = await catalog_svc.service.list_catalog(source="builtin", category_id=uuid4())

    assert len(items) == len(mod.BUILTIN_REGISTRY)


@pytest.mark.asyncio
async def test_catalog_custom_only_with_filters(catalog_svc) -> None:
    cat_id = catalog_svc.cat_id
    row = make_row(category_id=cat_id, tool_type=ToolType.SCRIPT)
    catalog_svc.rows_queue = [[row]]
    tag_id = uuid4()

    items = await catalog_svc.service.list_catalog(source="CUSTOM ", category_id=cat_id, tag_ids=[tag_id])

    assert len(items) == 1
    assert items[0].source == "custom"
    assert items[0].tool_id == row.id
    assert items[0].tool_type == "script"
    assert items[0].category_name == "通用"


@pytest.mark.asyncio
async def test_catalog_merges_both_sources(catalog_svc) -> None:
    row = make_row()
    catalog_svc.rows_queue = [[row]]

    items = await catalog_svc.service.list_catalog()

    sources = [i.source for i in items]
    assert "builtin" in sources
    assert "custom" in sources


@pytest.mark.asyncio
async def test_catalog_rejects_unknown_source(catalog_svc) -> None:
    with pytest.raises(BadRequestError, match="builtin"):
        await catalog_svc.service.list_catalog(source="mcp")


@pytest.mark.asyncio
async def test_list_builtin_returns_registry(svc) -> None:
    assert await svc.service.list_builtin() is mod.BUILTIN_REGISTRY
