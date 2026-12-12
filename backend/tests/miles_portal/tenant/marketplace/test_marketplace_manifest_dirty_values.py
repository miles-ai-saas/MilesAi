"""manifest 脏值加固：安装与升级/回滚写回时的默认值收敛。

真机上这些输入全部来自发布方手写或模型生成的自由 JSON，且升级只改其中
一两项。此前：
- ``"name": null`` → ``KnowledgeBaseCreate(name=None)`` Pydantic 校验失败 → 500；
- ``"auto_publish": "false"`` → 字符串为真 → 意外发布流程；
- ``"config": [...]`` → ``AgentCreate`` 校验失败 → 500；
- 升级 manifest 只带 ``name``（不带 ``graph_json``）→ 模板画布覆盖租户改好的画布。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import install as install_mod
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService
from miles_portal.tenant.marketplace.util import install_resources as res_mod

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def fake_app(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "name": "报表助手",
        "description": "生成日报",
        "version": "1.0.0",
        "status": "published",
        "visibility": "public",
        "publisher_tenant_id": TENANT,
        "install_count": 0,
        "manifest": {},
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_install(**over) -> SimpleNamespace:
    from datetime import UTC, datetime

    data = {
        "id": uuid4(),
        "app_id": uuid4(),
        "tenant_id": TENANT,
        "installed_version": "1.0.0",
        "flow_id": None,
        "agent_id": None,
        "kb_id": None,
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
    }
    data.update(over)
    return SimpleNamespace(**data)


class _FakeServices:
    def __init__(self) -> None:
        self.kb: list = []
        self.flow: list = []
        self.graph: list = []
        self.agent: list = []
        self.published: list = []

    async def create_kb(self, body):  # noqa: ANN001
        self.kb.append(body)
        return SimpleNamespace(id=uuid4())

    async def create_flow(self, body):  # noqa: ANN001
        self.flow.append(body)
        return SimpleNamespace(id=uuid4())

    async def publish(self, flow_id) -> None:  # noqa: ANN001
        self.published.append(flow_id)

    async def create_agent(self, body):  # noqa: ANN001
        self.agent.append(body)
        return SimpleNamespace(id=uuid4())

    async def update_kb(self, kb_id, body):  # noqa: ANN001
        self.kb.append(body)

    async def update_flow(self, flow_id, body):  # noqa: ANN001
        self.flow.append(body)

    async def save_graph(self, flow_id, body):  # noqa: ANN001
        self.graph.append(body)

    async def update_agent(self, agent_id, body):  # noqa: ANN001
        self.agent.append(body)


@pytest.fixture
def env(monkeypatch):  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock()
    fake = _FakeServices()

    async def _flush() -> None:
        row = db.add.call_args.args[0] if db.add.called else None
        if row is not None and getattr(row, "id", None) is None:
            from datetime import UTC, datetime

            row.id = uuid4()
            row.created_at = datetime(2026, 12, 9, tzinfo=UTC)

    db.flush = AsyncMock(side_effect=_flush)
    monkeypatch.setattr(install_mod, "KnowledgeBaseService", lambda db, ctx: fake)
    monkeypatch.setattr(install_mod, "FlowService", lambda db, ctx: fake)
    monkeypatch.setattr(install_mod, "AgentService", lambda db, ctx: fake)
    monkeypatch.setattr(res_mod, "KnowledgeBaseService", lambda db, ctx: fake)
    monkeypatch.setattr(res_mod, "FlowService", lambda db, ctx: fake)
    monkeypatch.setattr(res_mod, "AgentService", lambda db, ctx: fake)
    return SimpleNamespace(db=db, ctx=make_ctx(), fake=fake)


def service(env) -> MarketplaceService:  # noqa: ANN001
    return MarketplaceService(env.db, env.ctx)


# --------------------------------------------------------------------------- #
# 安装：manifest 文本/布尔/配置脏值
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_install_null_name_falls_back_to_default(env) -> None:  # noqa: ANN001
    app = fake_app(manifest={"resources": {"knowledge_base": {"name": None}, "agent": {"name": None}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.install_app(app.id)

    assert result.kb_id and result.agent_id
    assert env.fake.kb[0].name == "报表助手 知识库"
    assert env.fake.agent[0].name == "报表助手 助手"


@pytest.mark.asyncio
async def test_install_blank_name_falls_back_to_default(env) -> None:  # noqa: ANN001
    app = fake_app(manifest={"resources": {"flow": {"name": "   "}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    assert env.fake.flow[0].name == "报表助手 流程"


@pytest.mark.asyncio
async def test_install_coerces_non_string_name(env) -> None:  # noqa: ANN001
    app = fake_app(manifest={"resources": {"agent": {"name": 12345}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    assert env.fake.agent[0].name == "12345"


@pytest.mark.asyncio
async def test_install_string_false_auto_publish_is_off(env) -> None:  # noqa: ANN001
    """``"auto_publish": "false"`` 在 Python 里是真值：此前会意外发布流程。"""
    app = fake_app(manifest={"resources": {"flow": {"name": "流", "auto_publish": "false"}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    assert env.fake.published == []


@pytest.mark.asyncio
async def test_install_string_false_bind_flags(env) -> None:  # noqa: ANN001
    app = fake_app(
        manifest={
            "resources": {
                "knowledge_base": {"name": "库"},
                "flow": {"name": "流"},
                "agent": {"name": "助手", "bind_kb": "0", "bind_flow": "no"},
            }
        }
    )
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    result = await svc.install_app(app.id)

    assert result.kb_id and result.flow_id
    body = env.fake.agent[0]
    assert body.kb_ids == []
    assert body.published_flow_id is None


@pytest.mark.asyncio
async def test_install_non_dict_agent_config(env) -> None:  # noqa: ANN001
    """``"config": [...]`` 直接进 AgentCreate 会校验失败 → 500。"""
    app = fake_app(manifest={"resources": {"agent": {"name": "助手", "config": ["bad"]}}})
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=app)

    await svc.install_app(app.id)

    assert env.fake.agent[0].config == {}


# --------------------------------------------------------------------------- #
# 升级/回滚：只写显式出现的字段
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_apply_skips_absent_kb_fields(env) -> None:  # noqa: ANN001
    """manifest 只写描述时不能把 name 传成 None（KB 会 400 / Flow 会 500）。"""
    await res_mod.apply_resources_to_install(env.db, env.ctx, fake_install(kb_id=uuid4()), {"knowledge_base": {"description": "新描述"}})

    body = env.fake.kb[0]
    assert body.model_fields_set == {"description"}


@pytest.mark.asyncio
async def test_apply_skips_absent_flow_fields(env) -> None:  # noqa: ANN001
    await res_mod.apply_resources_to_install(env.db, env.ctx, fake_install(flow_id=uuid4()), {"flow": {"graph_json": {"nodes": []}}})

    assert env.fake.flow == [], "没带 name/description 时不应调用 update_flow"


@pytest.mark.asyncio
async def test_apply_skips_absent_agent_fields(env) -> None:  # noqa: ANN001
    await res_mod.apply_resources_to_install(env.db, env.ctx, fake_install(agent_id=uuid4()), {"agent": {"system_prompt": "新提示"}})

    body = env.fake.agent[0]
    assert body.model_fields_set == {"system_prompt"}


@pytest.mark.asyncio
async def test_apply_keeps_canvas_when_graph_absent(env) -> None:  # noqa: ANN001
    """关键回归：manifest 只改流程名称时，租户画布不能被模板覆盖。"""
    await res_mod.apply_resources_to_install(env.db, env.ctx, fake_install(flow_id=uuid4()), {"flow": {"name": "新名字"}})

    assert env.fake.flow[0].name == "新名字"
    assert env.fake.graph == [], "graph_json 缺省时必须保留租户现有画布"


@pytest.mark.asyncio
async def test_apply_empty_specs_are_noop(env) -> None:  # noqa: ANN001
    await res_mod.apply_resources_to_install(
        env.db,
        env.ctx,
        fake_install(kb_id=uuid4(), flow_id=uuid4(), agent_id=uuid4()),
        {"knowledge_base": {}, "flow": {}, "agent": {}},
    )

    assert (env.fake.kb, env.fake.flow, env.fake.graph, env.fake.agent) == ([], [], [], [])


@pytest.mark.asyncio
async def test_apply_explicit_null_description_clears_it(env) -> None:  # noqa: ANN001
    """显式 ``null`` 表示清空可空列，语义要与「字段缺失」区分开。"""
    await res_mod.apply_resources_to_install(env.db, env.ctx, fake_install(kb_id=uuid4()), {"knowledge_base": {"description": None}})

    body = env.fake.kb[0]
    assert body.model_fields_set == {"description"}
    assert body.description is None
