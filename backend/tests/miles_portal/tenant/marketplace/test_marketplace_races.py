"""市场写链路的并发与状态竞态。

这三处都不是「脏输入」而是「时序」问题，真机上必然出现：

1. 双击安装：预检通过 → 两个请求都走进创建资源 → 唯一约束
   ``uk_mkt_installs_tenant_id_app_id`` 兜底。没有映射时用户看到 500，
   且不知道「其实已经装上了」。
2. 双击评分：同理会撞 ``uk_mkt_ratings_tenant_app_user``。
3. 应用被发布方下架/归档后回滚：回滚只恢复本租户资源，发布方状态与它无关；
   若沿用升级的「必须 published」校验，资源被新 manifest 覆盖后就永久卡死。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, ConflictError
from miles_common.schemas.marketplace import AppRatingCreate
from miles_core.models.marketplace.models import MarketplaceAppStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.marketplace.services.marketplace import install as install_mod
from miles_portal.tenant.marketplace.services.marketplace.service import MarketplaceService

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
        "status": MarketplaceAppStatus.PUBLISHED.value,
        "visibility": "public",
        "publisher_tenant_id": TENANT,
        "install_count": 0,
        "manifest": {"resources": {"agent": {"name": "助手"}}},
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
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env(monkeypatch):  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.refresh = AsyncMock()
    fake = SimpleNamespace(
        create_kb=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
        create_flow=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
        publish=AsyncMock(),
        create_agent=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
    )
    db.flush = AsyncMock()
    monkeypatch.setattr(install_mod, "KnowledgeBaseService", lambda db, ctx: fake)
    monkeypatch.setattr(install_mod, "FlowService", lambda db, ctx: fake)
    monkeypatch.setattr(install_mod, "AgentService", lambda db, ctx: fake)
    return SimpleNamespace(db=db, ctx=make_ctx(), fake=fake)


def service(env) -> MarketplaceService:  # noqa: ANN001
    return MarketplaceService(env.db, env.ctx)


def unique_violation() -> IntegrityError:
    return IntegrityError("INSERT ...", {}, Exception("duplicate key value violates unique constraint"))


# --------------------------------------------------------------------------- #
# 并发安装
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_concurrent_install_maps_to_conflict(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=None)
    env.db.flush = AsyncMock(side_effect=unique_violation())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())

    with pytest.raises(ConflictError, match="已安装"):
        await svc.install_app(uuid4())

    # 唯一约束后必须回滚会话，否则后续写入全部失败
    env.db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_install_flush_error_is_not_swallowed(env) -> None:  # noqa: ANN001
    """非唯一约束错误要原样抛出，不能被误标成「已安装」。"""
    env.db.scalar = AsyncMock(return_value=None)
    env.db.flush = AsyncMock(side_effect=RuntimeError("db down"))
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())

    with pytest.raises(RuntimeError, match="db down"):
        await svc.install_app(uuid4())

    env.db.rollback.assert_not_awaited()


# --------------------------------------------------------------------------- #
# 并发评分
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_concurrent_rating_maps_to_conflict(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=None)
    env.db.flush = AsyncMock(side_effect=unique_violation())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.require_installed = AsyncMock()

    with pytest.raises(ConflictError, match="评分提交冲突"):
        await svc.upsert_rating(uuid4(), AppRatingCreate(score=5))

    env.db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_rating_does_not_refresh_stats_after_conflict(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=None)
    env.db.flush = AsyncMock(side_effect=unique_violation())
    svc = service(env)
    svc.get_app_or_raise = AsyncMock(return_value=fake_app())
    svc.require_installed = AsyncMock()
    svc.refresh_rating_stats = AsyncMock()

    with pytest.raises(ConflictError):
        await svc.upsert_rating(uuid4(), AppRatingCreate(score=5))

    svc.refresh_rating_stats.assert_not_awaited()


# --------------------------------------------------------------------------- #
# 下架/归档后的回滚
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_upgrade_still_requires_published(env) -> None:  # noqa: ANN001
    app = fake_app(status=MarketplaceAppStatus.ARCHIVED.value)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: fake_install(app=app)))

    with pytest.raises(BadRequestError, match="应用未发布，无法升级"):
        await service(env)._get_install_for_upgrade(app.id)


@pytest.mark.asyncio
async def test_rollback_lookup_allows_archived_app(env) -> None:  # noqa: ANN001
    app = fake_app(status=MarketplaceAppStatus.ARCHIVED.value)
    install = fake_install(app=app)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: install))

    got, got_app = await service(env)._get_install_for_upgrade(app.id, require_published=False)

    assert got is install
    assert got_app is app


@pytest.mark.asyncio
async def test_preview_rollback_works_for_archived_app(env) -> None:  # noqa: ANN001
    """关键回归：应用下架后仍要能看到回滚预览，否则资源被覆盖就只能改库。"""
    app = fake_app(status=MarketplaceAppStatus.ARCHIVED.value)
    install = fake_install(app=app)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: install))
    env.db.get = AsyncMock(return_value=None)
    env.db.scalar = AsyncMock(return_value=None)
    svc = service(env)
    svc._get_latest_snapshot = AsyncMock(return_value=SimpleNamespace(version="0.9.0", resources={"agent": {"name": "旧助手"}}))

    preview = await svc.preview_rollback(app.id)

    assert preview.can_rollback is True
    assert preview.target_version == "0.9.0"


@pytest.mark.asyncio
async def test_rollback_app_works_for_archived_app(env) -> None:  # noqa: ANN001
    app = fake_app(status=MarketplaceAppStatus.ARCHIVED.value)
    install = fake_install(app=app)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: install))
    svc = service(env)

    async def restore(target):  # noqa: ANN001, ANN202
        target.installed_version = "0.9.0"
        return SimpleNamespace(version="0.9.0")

    svc._restore_latest_snapshot = restore

    result = await svc.rollback_app(app.id)

    assert result.restored_version == "0.9.0"
    assert install.installed_version == "0.9.0"
