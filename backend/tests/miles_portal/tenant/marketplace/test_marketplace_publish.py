"""应用市场上架方：草稿创建、状态机守卫、manifest 组装与提交审核。

两处关键回归：
1. 创建入口此前接受客户端传入的 ``status=published``，可绕过审核直机上架；
2. ``update_app`` 用 ``exclude_unset`` 应用 None 值，与「None 表示不修改」的
   schema 约定相反——``{"version": null}`` 会把非空列写成 NULL（flush 500）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schemas.marketplace import (
    MarketplaceAppCreate,
    MarketplaceAppCreateFromResources,
    MarketplaceAppUpdate,
)
from miles_core.models.marketplace.models import MarketplaceAppStatus, MarketplaceAppVisibility
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import publish as publish_mod
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def fake_app(**over) -> SimpleNamespace:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    data = {
        "id": uuid4(),
        "name": "报表助手",
        "description": "生成日报",
        "icon": "📦",
        "version": "1.0.0",
        "status": MarketplaceAppStatus.DRAFT.value,
        "is_official": False,
        "install_count": 0,
        "rating_avg": 0,
        "rating_count": 0,
        "visibility": MarketplaceAppVisibility.PUBLIC.value,
        "category_id": None,
        "category": None,
        "publisher_tenant_id": TENANT,
        "review_note": None,
        "submitted_at": None,
        "reviewed_at": None,
        "reviewed_by": None,
        "reviewed_by_admin_id": None,
        "reviewer_type": None,
        "created_at": now,
        "manifest": {"resources": {"flow": {"name": "f"}}},
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock()
    monkeypatch.setattr(publish_mod, "replace_entity_tags", AsyncMock())
    monkeypatch.setattr(publish_mod, "get_marketplace_review_mode", AsyncMock(return_value="manual"))
    return SimpleNamespace(db=db, ctx=make_ctx(), mod=publish_mod)


def service(env, ctx: TenantContext | None = None) -> MarketplaceService:
    svc = MarketplaceService(env.db, ctx or env.ctx)
    svc.app_out_with_tags = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    return svc


# ── manifest 组装 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_manifest_requires_some_resource(env) -> None:
    with pytest.raises(BadRequestError, match="至少选择"):
        await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="空应用"))


@pytest.mark.asyncio
async def test_manifest_rejects_foreign_kb(env) -> None:
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="kb", description=None, tenant_id=uuid4()))

    with pytest.raises(NotFoundError, match="知识库不存在"):
        await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", kb_id=uuid4()))


@pytest.mark.asyncio
async def test_manifest_missing_kb(env) -> None:
    env.db.get = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="知识库不存在"):
        await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", kb_id=uuid4()))


@pytest.mark.asyncio
async def test_manifest_includes_kb(env) -> None:
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="产品库", description=None, tenant_id=TENANT))

    manifest = await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", kb_id=uuid4(), description="描述"))

    assert manifest["version"] == "1.0.0"
    assert manifest["resources"]["knowledge_base"] == {"name": "产品库", "description": "描述"}


@pytest.mark.asyncio
async def test_manifest_rejects_foreign_flow(env) -> None:
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="f", tenant_id=uuid4()))

    with pytest.raises(NotFoundError, match="流程不存在"):
        await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", flow_id=uuid4()))


@pytest.mark.asyncio
async def test_manifest_flow_uses_version_graph(env) -> None:
    flow = SimpleNamespace(name="流程", description="d", current_version=2, tenant_id=TENANT)
    env.db.get = AsyncMock(return_value=flow)
    svc = service(env)
    svc.flow_repo.get_version = AsyncMock(return_value=SimpleNamespace(graph_json={"nodes": [{"id": "n1"}]}))

    manifest = await svc.build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", flow_id=uuid4()))

    assert manifest["resources"]["flow"]["graph_json"] == {"nodes": [{"id": "n1"}]}
    assert manifest["resources"]["flow"]["auto_publish"] is False


@pytest.mark.asyncio
async def test_manifest_flow_falls_back_to_template(env) -> None:
    flow = SimpleNamespace(name="流程", description="d", current_version=3, tenant_id=TENANT)
    env.db.get = AsyncMock(return_value=flow)
    svc = service(env)
    svc.flow_repo.get_version = AsyncMock(return_value=SimpleNamespace(graph_json=None))

    manifest = await svc.build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", flow_id=uuid4()))

    # 版本图缺失时回落到内置 rag 模板，而不是写入 None
    assert manifest["resources"]["flow"]["graph_json"]


@pytest.mark.asyncio
async def test_manifest_flow_without_version(env) -> None:
    flow = SimpleNamespace(name="流程", description="d", current_version=0, tenant_id=TENANT)
    env.db.get = AsyncMock(return_value=flow)
    svc = service(env)
    svc.flow_repo.get_version = AsyncMock()

    manifest = await svc.build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", flow_id=uuid4()))

    svc.flow_repo.get_version.assert_not_awaited()
    assert manifest["resources"]["flow"]["graph_json"]


@pytest.mark.asyncio
async def test_manifest_rejects_foreign_agent(env) -> None:
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="a", tenant_id=uuid4()))

    with pytest.raises(NotFoundError, match="智能体不存在"):
        await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", agent_id=uuid4()))


@pytest.mark.asyncio
async def test_manifest_agent_binds_selected_resources(env) -> None:
    agent_row = SimpleNamespace(
        name="助手",
        description="d",
        system_prompt="你是助手",
        tenant_id=TENANT,
    )
    kb_row = SimpleNamespace(name="库", description="kd", tenant_id=TENANT)
    env.db.get = AsyncMock(side_effect=[kb_row, agent_row])

    manifest = await service(env).build_manifest_from_resources(MarketplaceAppCreateFromResources(name="x", kb_id=uuid4(), agent_id=uuid4()))

    agent = manifest["resources"]["agent"]
    assert agent["system_prompt"] == "你是助手"
    assert agent["bind_kb"] is True
    assert agent["bind_flow"] is False


# ── 创建 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_from_resources_builds_draft(env) -> None:
    svc = service(env)
    svc.build_manifest_from_resources = AsyncMock(return_value={"resources": {"flow": {}}})
    svc.create_app = AsyncMock(return_value=SimpleNamespace(id=uuid4()))

    await svc.create_app_from_resources(MarketplaceAppCreateFromResources(name=" 打包 ", visibility=MarketplaceAppVisibility.TENANT_ONLY))

    body = svc.create_app.await_args.args[0]
    assert body.status == MarketplaceAppStatus.DRAFT
    assert body.visibility == MarketplaceAppVisibility.TENANT_ONLY
    assert body.name == " 打包 "


@pytest.mark.asyncio
async def test_create_app_strips_name_and_links_category(env) -> None:
    cat_id = uuid4()
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(id=cat_id))

    await service(env).create_app(MarketplaceAppCreate(name="  报表助手  ", category_slug="rag", manifest={"resources": {"flow": {}}}))

    app = env.db.add.call_args.args[0]
    assert app.name == "报表助手"
    assert app.category_id == cat_id
    assert app.publisher_tenant_id == TENANT
    assert app.is_official is False


@pytest.mark.asyncio
async def test_create_app_unknown_category_is_null(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    await service(env).create_app(MarketplaceAppCreate(name="报表", category_slug="nosuch"))

    assert env.db.add.call_args.args[0].category_id is None


@pytest.mark.asyncio
async def test_create_app_rejects_blank_name(env) -> None:
    with pytest.raises(BadRequestError, match="应用名称不能为空"):
        await service(env).create_app(MarketplaceAppCreate(name="   "))

    env.db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [MarketplaceAppStatus.PUBLISHED, MarketplaceAppStatus.PENDING_REVIEW],
)
async def test_create_app_blocks_self_publish(env, status) -> None:
    # 关键回归：此前 create 入口可直机 published，绕过审核
    with pytest.raises(BadRequestError, match="提交审核"):
        await service(env).create_app(MarketplaceAppCreate(name="报表", status=status, manifest={"resources": {}}))

    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_app_replaces_tags(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    tag_ids = [uuid4()]

    await service(env).create_app(MarketplaceAppCreate(name="报表", tag_ids=tag_ids))

    env.mod.replace_entity_tags.assert_awaited_once()
    assert env.mod.replace_entity_tags.await_args.args[4] == tag_ids


@pytest.mark.asyncio
async def test_create_app_skips_tags_when_empty(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    await service(env).create_app(MarketplaceAppCreate(name="报表"))

    env.mod.replace_entity_tags.assert_not_awaited()


# ── 编辑 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_app_rejects_official(env) -> None:
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=fake_app(is_official=True))

    with pytest.raises(BadRequestError, match="官方应用不可编辑"):
        await svc.update_app(uuid4(), MarketplaceAppUpdate(name="新名"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [MarketplaceAppStatus.PUBLISHED, MarketplaceAppStatus.PENDING_REVIEW],
)
async def test_update_app_blocks_status_jump(env, status) -> None:
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=fake_app())

    with pytest.raises(BadRequestError, match="提交审核"):
        await svc.update_app(uuid4(), MarketplaceAppUpdate(status=status))


@pytest.mark.asyncio
async def test_update_app_applies_fields(env) -> None:
    app = fake_app()
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)

    await svc.update_app(app.id, MarketplaceAppUpdate(name="新名", description="新描述", version="2.0.0"))

    assert (app.name, app.description, app.version) == ("新名", "新描述", "2.0.0")


@pytest.mark.asyncio
async def test_update_app_keeps_fields_on_explicit_none(env) -> None:
    # 关键回归：{"version": null} 此前会把非空列写成 NULL（flush 500）
    app = fake_app(version="1.2.3")
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)

    await svc.update_app(app.id, MarketplaceAppUpdate(version=None, name=None))

    assert app.version == "1.2.3"
    assert app.name == "报表助手"


@pytest.mark.asyncio
async def test_update_app_relinks_category(env) -> None:
    app = fake_app()
    cat_id = uuid4()
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(id=cat_id))
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)

    await svc.update_app(app.id, MarketplaceAppUpdate(category_slug="rag"))

    assert app.category_id == cat_id


@pytest.mark.asyncio
async def test_update_app_clears_category_when_unknown(env) -> None:
    app = fake_app(category_id=uuid4())
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)

    await svc.update_app(app.id, MarketplaceAppUpdate(category_slug="nosuch"))

    assert app.category_id is None


@pytest.mark.asyncio
async def test_update_app_replaces_tags_only_when_provided(env) -> None:
    app = fake_app()
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)
    tag_ids = [uuid4()]

    await svc.update_app(app.id, MarketplaceAppUpdate(tag_ids=tag_ids))
    assert env.mod.replace_entity_tags.await_args.args[4] == tag_ids

    env.mod.replace_entity_tags.reset_mock()
    await svc.update_app(app.id, MarketplaceAppUpdate(name="新名"))
    env.mod.replace_entity_tags.assert_not_awaited()


# ── manifest 校验 ────────────────────────────────────────────


@pytest.mark.parametrize(
    "manifest",
    [
        {"resources": {"flow": {"name": "f"}}},
        {"resources": {"agent": {"name": "a"}}},
        {"resources": {"knowledge_base": {"name": "k"}}},
        {"flow": {"name": "f"}},
    ],
)
def test_validate_manifest_accepts(env, manifest) -> None:
    service(env).validate_manifest(manifest)


@pytest.mark.parametrize("manifest", [{}, {"resources": {}}, {"resources": {"flow": None}}])
def test_validate_manifest_rejects(env, manifest) -> None:
    with pytest.raises(BadRequestError, match="manifest 需包含"):
        service(env).validate_manifest(manifest)


# ── 提交审核 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_publish_rejects_official(env) -> None:
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=fake_app(is_official=True))

    with pytest.raises(BadRequestError, match="官方应用无需发布"):
        await svc.publish_app(uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [MarketplaceAppStatus.PUBLISHED, MarketplaceAppStatus.ARCHIVED, MarketplaceAppStatus.PENDING_REVIEW],
)
async def test_publish_requires_draft_or_rejected(env, status) -> None:
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=fake_app(status=status.value))

    with pytest.raises(BadRequestError, match="仅草稿或已驳回"):
        await svc.publish_app(uuid4())


@pytest.mark.asyncio
async def test_publish_validates_manifest(env) -> None:
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=fake_app(manifest={}))

    with pytest.raises(BadRequestError, match="manifest 需包含"):
        await svc.publish_app(uuid4())


@pytest.mark.asyncio
async def test_publish_without_review_goes_live(env) -> None:
    app = fake_app(review_note="旧备注", reviewed_at=datetime.now(UTC), reviewed_by=uuid4())
    env.mod.get_marketplace_review_mode = AsyncMock(return_value="off")
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)

    await svc.publish_app(app.id)

    assert app.status == MarketplaceAppStatus.PUBLISHED
    assert app.submitted_at is not None
    # 重新提交要清掉上一轮审核痕迹
    assert app.review_note is None
    assert app.reviewed_at is None
    assert app.reviewed_by is None


@pytest.mark.asyncio
async def test_publish_with_review_enters_pending(env) -> None:
    app = fake_app(status=MarketplaceAppStatus.REJECTED.value, review_note="缺说明")
    env.mod.get_marketplace_review_mode = AsyncMock(return_value="manual")
    svc = service(env)
    svc.get_own_app_or_raise = AsyncMock(return_value=app)

    await svc.publish_app(app.id)

    assert app.status == MarketplaceAppStatus.PENDING_REVIEW
    assert app.review_note is None
    env.db.refresh.assert_awaited()
