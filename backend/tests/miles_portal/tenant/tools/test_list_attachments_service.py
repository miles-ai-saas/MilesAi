"""``list_attachments`` 内置工具服务（``tools/services/list_attachments.py``）分支测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_common.schema import PageResult
from miles_portal.tenant.tools.services import list_attachments as mod
from miles_portal.tenant.tools.services.list_attachments import (
    _clamp_page,
    _clamp_size,
    _parse_uuid,
    list_scoped_attachments,
    resolve_attachment_list_scope,
)


def test_parse_uuid_rejects_missing_and_invalid():
    with pytest.raises(BadRequestError, match="需要 resource_id"):
        _parse_uuid(None, field="resource_id")
    with pytest.raises(BadRequestError, match="resource_id 非法"):
        _parse_uuid("bad", field="resource_id")


def test_clamp_page_and_size_variants():
    assert _clamp_page(None) == 1
    assert _clamp_page("3") == 3
    assert _clamp_page("abc") == 1
    assert _clamp_page(0) == 1
    assert _clamp_page(-5, default=2) == 1

    assert _clamp_size(None) == mod.DEFAULT_PAGE_SIZE
    assert _clamp_size("not-int") == mod.DEFAULT_PAGE_SIZE
    assert _clamp_size(0) == 1
    assert _clamp_size(999) == mod.MAX_PAGE_SIZE
    assert _clamp_size("5") == 5


def test_resolve_scope_purpose_validation_and_blank_ignored():
    agent_id = uuid4()

    assert resolve_attachment_list_scope({"purpose": "   "}, agent_id=agent_id) == ("agent", agent_id, None)
    assert resolve_attachment_list_scope({"purpose": " chat "}, agent_id=agent_id) == ("agent", agent_id, "chat")

    with pytest.raises(BadRequestError, match="purpose 不支持"):
        resolve_attachment_list_scope({"purpose": "evil"}, agent_id=agent_id)


def test_resolve_scope_explicit_requires_pair_and_valid_type_and_uuid():
    with pytest.raises(BadRequestError, match="须成对传入"):
        resolve_attachment_list_scope({"resource_type": "agent"}, agent_id=None)
    with pytest.raises(BadRequestError, match="须成对传入"):
        resolve_attachment_list_scope({"resource_id": str(uuid4())}, agent_id=None)
    with pytest.raises(BadRequestError, match="resource_type 不支持"):
        resolve_attachment_list_scope(
            {"resource_type": "evil", "resource_id": str(uuid4())},
            agent_id=None,
        )
    with pytest.raises(BadRequestError, match="resource_id 非法"):
        resolve_attachment_list_scope(
            {"resource_type": "agent", "resource_id": "bad"},
            agent_id=None,
        )

    rid = uuid4()
    assert resolve_attachment_list_scope(
        {"resource_type": " flow ", "resource_id": f" {rid} ", "purpose": "flow"},
        agent_id=None,
    ) == ("flow", rid, "flow")
    assert resolve_attachment_list_scope({}, agent_id=rid) == ("agent", rid, None)


def test_resolve_scope_requires_range_without_agent():
    with pytest.raises(BadRequestError, match="需要资源范围"):
        resolve_attachment_list_scope({}, agent_id=None)


@pytest.mark.asyncio
async def test_list_scoped_attachments_formats_items_and_defaults(monkeypatch):
    ctx = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())
    agent_id = uuid4()
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    item_with_meta = SimpleNamespace(
        id=uuid4(),
        filename="a.txt",
        mime_type="text/plain",
        file_size=12,
        purpose="chat",
        resource_type="agent",
        resource_id=agent_id,
        created_at=created,
    )
    item_minimal = SimpleNamespace(
        id=uuid4(),
        filename="b.txt",
        mime_type="text/plain",
        file_size=0,
        purpose="general",
        resource_type="agent",
        resource_id=None,
        created_at=None,
    )
    captured = {}

    async def fake_list(db, ctx_arg, params, **kwargs):  # noqa: ANN001
        captured.update({"db": db, "ctx": ctx_arg, "page": params.page, "size": params.size, **kwargs})
        return PageResult(items=[item_with_meta, item_minimal], total=2, page=params.page, size=params.size)

    monkeypatch.setattr(mod, "list_attachments_page", fake_list)
    db = object()

    result = await list_scoped_attachments(db, ctx, {"page": "2", "size": "99"}, agent_id=agent_id)

    assert captured["page"] == 2
    assert captured["size"] == mod.MAX_PAGE_SIZE
    assert captured["resource_type"] == "agent"
    assert captured["resource_id"] == agent_id
    assert captured["purpose"] is None

    assert result["total"] == 2
    assert result["scope"] == {
        "resource_type": "agent",
        "resource_id": str(agent_id),
        "purpose": None,
    }
    first, second = result["items"]
    assert first["id"] == str(item_with_meta.id)
    assert first["resource_id"] == str(agent_id)
    assert first["created_at"] == created.isoformat()
    assert second["resource_id"] is None
    assert second["created_at"] is None


@pytest.mark.asyncio
async def test_list_scoped_attachments_propagates_bad_scope(monkeypatch):
    monkeypatch.setattr(mod, "list_attachments_page", AsyncMock())
    with pytest.raises(BadRequestError, match="需要资源范围"):
        await list_scoped_attachments(object(), SimpleNamespace(), {}, agent_id=None)
    mod.list_attachments_page.assert_not_awaited()
