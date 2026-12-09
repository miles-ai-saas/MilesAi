"""应用安装：可见性守卫、manifest 形状容错与安装记录。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ConflictError
from miles_common.schema import PageParams
from miles_core.models.marketplace.models import MarketplaceAppStatus, MarketplaceAppVisibility
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import install as install_mod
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
    data = {
        "id": uuid4(),
        "name": "报表助手",
        "description": "生成日报",
        "version": "1.0.0",
        "status": MarketplaceAppStatus.PUBLISHED.value,
        "visibility": MarketplaceAppVisibility.PUBLIC.value,
        "publisher_tenant_id": uuid4(),
        "install_count": 0,
        "manifest": {},
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_install(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "app_id": uuid4(),
        "tenant_id": TENANT,
        "installed_version": "1.0.0",
        "flow_id": None,
        "agent_id": None,
        "kb_id": None,
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "app": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class FakeResourceService:
    """KB / Flow / Agent 服务替身；记录调用参数。"""

    def __init__(self) -> None:
        self.kb_args: list = []
        self.flow_args: list = []
        self.agent_args: list = []
        self.published: list = []

    async def create_kb(self, body):  # noqa: ANN001
        self.kb_args.append(body)
        return SimpleNamespace(id=uuid4())

    async def create_flow(self, body):  # noqa: ANN001
        self.flow_args.append(body)
        return SimpleNamespace(id=uuid4())

    async def publish(self, flow_id) -> None:  # noqa: ANN001
        self.published.append(flow_id)

    async def create_agent(self, body):  # noqa: ANN001
        self.agent_args.append(body)
        return SimpleNamespace(id=uuid4())


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock()

    async def _flush() -> None:
        # 模拟 DB 默认值：flush 后 ORM 行才有 id / created_at
        row = db.add.call_args.args[0] if db.add.called else None
        if row is not None and getattr(row, "id", None) is None:
            row.id = uuid4()
            row.created_at = datetime(2026, 12, 9, tzinfo=UTC)

    db.flush = AsyncMock(side_effect=_flush)
    fake = FakeResourceService()
    monkeypatch.setattr(install_mod, "KnowledgeBaseService", lambda db, ctx: fake)
    monkeypatch.setattr(install_mod, "FlowService", lambda db, ctx: fake)
    monkeypatch.setattr(install_mod, "AgentService", lambda db, ctx: fake)
    return SimpleNamespace(db=db, ctx=make_ctx(), fake=fake)


def service(env, ctx: TenantContext | None = None) -> MarketplaceService:
    return MarketplaceService(env.db, ctx or env.ctx)


# ── 安装守卫 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_install_requires_published(env) -> None:
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(status=MarketplaceAppStatus.DRAFT.value))

    with pytest.raises(BadRequestError, match="应用未发布"):
        await svc.install_app(uuid4())


@pytest.mark.asyncio
async def test_install_rejects_foreign_tenant_only(env) -> None:
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(visibility=MarketplaceAppVisibility.TENANT_ONLY.value, publisher_tenant_id=uuid4()))

    with pytest.raises(BadRequestError, match="应用不可安装"):
        await svc.install_app(uuid4())


@pytest.mark.asyncio
async def test_install_allows_own_tenant_only(env) -> None:
    app = fake_app(visibility=MarketplaceAppVisibility.TENANT_ONLY.value, publisher_tenant_id=TENANT)
    app.manifest = {"resources": {"knowledge_base": {"name": "库"}}}
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.install_app(app.id)

    assert result.kb_id is not None


@pytest.mark.asyncio
async def test_install_conflict_when_already_installed(env) -> None:
    env.db.scalar = AsyncMock(return_value=fake_install())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())

    with pytest.raises(ConflictError, match="已安装"):
        await svc.install_app(uuid4())


@pytest.mark.asyncio
async def test_install_requires_any_resource(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(manifest={"resources": {}}))

    with pytest.raises(BadRequestError, match="未定义可安装资源"):
        await svc.install_app(uuid4())


# ── 安装产物 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_install_creates_kb_flow_agent(env) -> None:
    app = fake_app(
        manifest={
            "version": "1.0.0",
            "resources": {
                "knowledge_base": {"name": "产品库", "description": "kd"},
                "flow": {"name": "问答流", "graph_json": {"nodes": [{"id": "n1"}], "edges": []}},
                "agent": {"name": "助手", "system_prompt": "你是助手"},
            },
        }
    )
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.install_app(app.id)

    assert result.flow_id and result.agent_id and result.kb_id
    assert env.fake.flow_args[0].graph_json == {"nodes": [{"id": "n1"}], "edges": []}
    # 默认 auto_publish，安装后立即可用
    assert env.fake.published == [result.flow_id]
    agent_body = env.fake.agent_args[0]
    assert agent_body.published_flow_id == result.flow_id
    assert agent_body.kb_ids == [result.kb_id]
    assert app.install_count == 1
    assert env.db.add.call_args.args[0].installed_version == "1.0.0"


@pytest.mark.asyncio
async def test_install_auto_publish_off(env) -> None:
    app = fake_app(manifest={"resources": {"flow": {"name": "流", "auto_publish": False}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    assert env.fake.published == []


@pytest.mark.asyncio
async def test_install_flow_graph_string_falls_back(env) -> None:
    # 关键回归：graph_json 写成字符串时 FlowCreate 校验失败会冒成 500
    app = fake_app(manifest={"resources": {"flow": {"name": "流", "graph_json": "not-a-dict"}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    assert isinstance(env.fake.flow_args[0].graph_json, dict)


@pytest.mark.asyncio
async def test_install_non_dict_specs_ignored(env) -> None:
    # 关键回归：`"flow": true` 之类此前 .get 抛 AttributeError → 500
    app = fake_app(manifest={"resources": {"knowledge_base": {"name": "库"}, "flow": True, "agent": []}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.install_app(app.id)

    assert result.kb_id is not None
    assert result.flow_id is None
    assert result.agent_id is None
    assert env.fake.flow_args == []


@pytest.mark.asyncio
async def test_install_manifest_not_dict(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(manifest="bad"))

    with pytest.raises(BadRequestError, match="未定义可安装资源"):
        await svc.install_app(uuid4())


@pytest.mark.asyncio
async def test_install_manifest_flat_format(env) -> None:
    # 兼容旧格式：资源键直接平铺在 manifest 上
    app = fake_app(manifest={"agent": {"name": "助手"}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.install_app(app.id)

    assert result.agent_id is not None
    # 没有 flow/kb 时不绑定
    assert env.fake.agent_args[0].published_flow_id is None
    assert env.fake.agent_args[0].kb_ids == []


@pytest.mark.asyncio
async def test_install_agent_defaults(env) -> None:
    app = fake_app(manifest={"resources": {"agent": {"bind_kb": True}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    body = env.fake.agent_args[0]
    assert body.name == "报表助手 助手"
    assert body.description == "生成日报"
    assert "企业知识库助手" in body.system_prompt


# ── 试用 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_trial_requires_published(env) -> None:
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app(status=MarketplaceAppStatus.REJECTED.value))

    with pytest.raises(BadRequestError, match="无法试用"):
        await svc.trial_app(uuid4())


@pytest.mark.asyncio
async def test_trial_returns_existing_install(env) -> None:
    app = fake_app(version="2.0.0")
    existing = fake_install(installed_version="1.0.0")
    env.db.scalar = AsyncMock(return_value=existing)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.trial_app(app.id)

    assert result.install.installed_version == "1.0.0"
    assert result.install.app_version == "2.0.0"
    assert "无需重复试用" in result.message


@pytest.mark.asyncio
async def test_trial_delegates_to_install(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.install_app = AsyncMock(return_value="installed")

    assert await svc.trial_app(uuid4()) == "installed"


# ── 安装记录 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_installs(env) -> None:
    app = SimpleNamespace(name="报表助手", version="2.0.0")
    row = fake_install(app=app)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row])))
    env.db.scalar = AsyncMock(return_value=1)

    page = await service(env).list_installs(PageParams(page=1, size=10))

    assert page.total == 1
    assert page.items[0].app_name == "报表助手"
    assert page.items[0].app_version == "2.0.0"


@pytest.mark.asyncio
async def test_list_installs_missing_app_relation(env) -> None:
    row = fake_install(app=None)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row])))
    env.db.scalar = AsyncMock(return_value=0)

    page = await service(env).list_installs(PageParams(page=1, size=10))

    assert page.items[0].app_name == ""
    assert page.items[0].app_version is None


@pytest.mark.asyncio
async def test_list_installs_filters_tenant(env) -> None:
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    env.db.scalar = AsyncMock(return_value=0)

    await service(env).list_installs(PageParams(page=1, size=10))

    assert str(TENANT) in str(env.db.execute.await_args.args[0].compile().params.values())
