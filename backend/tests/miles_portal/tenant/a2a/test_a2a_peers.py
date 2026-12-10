"""A2A Peer 登记：Card 同步状态机、重名与探测兜底。

三处关键回归：
1. ``probe_url`` 失败分支里又调了一次 ``resolve_agent_card_url``：输入本身非法
   （空白 / ``http://``）时会让「探测」二次抛错，前端拿不到 ``ok=False``。
2. ``update_peer`` 把 ``auth_config: null`` / ``status: null`` 透传给 NOT NULL 列，
   要到 flush 才炸成 500；改名重名则撞唯一索引变 IntegrityError。
3. ``_peer_out`` 直接对 ``agent_card_json`` 调 ``.get``：历史脏数据（list/str）
   会让整个列表页 500。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.a2a.models import A2aPeer, A2aPeerStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.a2a.schemas.peer import A2aPeerCreate, A2aPeerUpdate
from miles_portal.tenant.a2a.services.peers import A2aPeerService, _safe_card_url

TENANT = uuid4()


def make_ctx(*, tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def make_peer(**over) -> A2aPeer:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "外部 Agent",
        "description": None,
        "base_url": "https://agent.example.com",
        "agent_card_url": "https://agent.example.com/.well-known/agent-card.json",
        "agent_card_json": {"name": "外部", "skills": [{"id": "s1"}]},
        "auth_config": {},
        "card_display_name": "外部",
        "status": A2aPeerStatus.ACTIVE,
        "last_synced_at": now,
        "last_error": None,
        "created_at": now,
        "updated_at": now,
    }
    data.update(over)
    return A2aPeer(**data)


@pytest.fixture
def env():
    return SimpleNamespace(db=AsyncMock(), ctx=make_ctx(), added=[])


def service(env) -> A2aPeerService:
    svc = A2aPeerService(env.db, env.ctx)
    env.db.get = AsyncMock(return_value=None)
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))

    async def _flush() -> None:
        # ORM 主键/时间戳默认值由 flush 填充；mock 掉 flush 后要手工补齐，
        # 否则出参校验（id / created_at 必填）会失败。
        now = datetime(2026, 12, 9, tzinfo=UTC)
        for row in env.added:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            for attr in ("created_at", "updated_at"):
                if getattr(row, attr, None) is None:
                    setattr(row, attr, now)

    env.db.add = MagicMock(side_effect=lambda row: env.added.append(row))
    env.db.flush = AsyncMock(side_effect=_flush)
    return svc


# ── URL 兜底 ────────────────────────────────────────────────


def test_safe_card_url_falls_back_on_invalid() -> None:
    # 关键回归：探测失败分支不能再抛一次
    assert _safe_card_url("   ") == ""
    assert _safe_card_url("http://") == "http://"


def test_safe_card_url_resolves_normal_url() -> None:
    assert _safe_card_url("agent.example.com") == "https://agent.example.com/.well-known/agent-card.json"


# ── 序列化 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_peers_tolerates_corrupt_card_json(env) -> None:
    # 关键回归：JSONB 损坏成 list 时 `.get` 会 AttributeError → 列表页 500
    peer = make_peer(agent_card_json=["not", "a", "dict"])
    svc = service(env)
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [peer])))

    out = await svc.list_peers(PageParams(page=1, size=20))

    assert out.items[0].skills_count == 0
    assert out.total == 1


@pytest.mark.asyncio
async def test_list_peers_total_none_is_zero(env) -> None:
    out = await service(env).list_peers(PageParams(page=1, size=20))

    assert out.total == 0


@pytest.mark.asyncio
async def test_get_meta_has_no_db_access(env) -> None:
    await service(env).get_meta()

    env.db.get.assert_not_awaited()


# ── 加载校验 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_peer_missing(env) -> None:
    with pytest.raises(NotFoundError, match="A2A 外部 Agent 不存在"):
        await service(env)._get_peer_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_peer_deleted(env) -> None:
    svc = service(env)
    env.db.get = AsyncMock(return_value=make_peer())

    with (
        patch("miles_portal.tenant.a2a.services.peers.is_marked_deleted", return_value=True),
        pytest.raises(NotFoundError),
    ):
        await svc._get_peer_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_peer_other_tenant(env) -> None:
    svc = service(env)
    env.db.get = AsyncMock(return_value=make_peer(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await svc._get_peer_or_raise(uuid4())


# ── 创建 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_rejects_blank_name(env) -> None:
    svc = service(env)

    with pytest.raises(BadRequestError, match="名称不能为空"):
        await svc.create_peer(A2aPeerCreate(name="   ", base_url="agent.example.com"))


@pytest.mark.asyncio
async def test_create_rejects_duplicate_name(env) -> None:
    svc = service(env)
    env.db.scalar = AsyncMock(return_value=uuid4())

    with pytest.raises(BadRequestError, match="已存在同名"):
        await svc.create_peer(A2aPeerCreate(name="外部", base_url="agent.example.com"))


@pytest.mark.asyncio
async def test_create_normalizes_name_and_url(env) -> None:
    svc = service(env)

    out = await svc.create_peer(A2aPeerCreate(name="  外部  ", base_url="  agent.example.com  "))

    assert out.name == "外部"
    assert out.agent_card_url == "https://agent.example.com/.well-known/agent-card.json"
    assert out.status == A2aPeerStatus.PENDING


@pytest.mark.asyncio
async def test_create_rejects_invalid_url(env) -> None:
    with pytest.raises(BadRequestError):
        await service(env).create_peer(A2aPeerCreate(name="外部", base_url="   "))


# ── 更新 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_drops_none_for_non_nullable(env) -> None:
    # 关键回归：auth_config / status / name 都是 NOT NULL，透传 None 会 flush 500
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    out = await svc.update_peer(peer.id, A2aPeerUpdate(auth_config=None, status=None))

    assert out.id == peer.id
    assert peer.auth_config == {}
    assert peer.status == A2aPeerStatus.ACTIVE


@pytest.mark.asyncio
async def test_update_rejects_blank_name(env) -> None:
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    with pytest.raises(BadRequestError, match="名称不能为空"):
        await svc.update_peer(peer.id, A2aPeerUpdate(name="   "))


@pytest.mark.asyncio
async def test_update_rejects_duplicate_name(env) -> None:
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)
    env.db.scalar = AsyncMock(return_value=uuid4())

    with pytest.raises(BadRequestError, match="已存在同名"):
        await svc.update_peer(peer.id, A2aPeerUpdate(name="另一个"))


@pytest.mark.asyncio
async def test_update_skips_duplicate_check_when_name_unchanged(env) -> None:
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    await svc.update_peer(peer.id, A2aPeerUpdate(name="  外部 Agent  "))

    env.db.scalar.assert_not_awaited()
    assert peer.name == "外部 Agent"


@pytest.mark.asyncio
async def test_update_base_url_resets_status(env) -> None:
    peer = make_peer(status=A2aPeerStatus.ACTIVE)
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    out = await svc.update_peer(peer.id, A2aPeerUpdate(base_url="new.example.com"))

    # 换地址后旧 Card 与 ACTIVE 都不再可信，必须回到待同步
    assert out.status == A2aPeerStatus.PENDING
    assert peer.agent_card_url == "https://new.example.com/.well-known/agent-card.json"


@pytest.mark.asyncio
async def test_update_allows_explicit_status_override(env) -> None:
    peer = make_peer(status=A2aPeerStatus.ACTIVE)
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    await svc.update_peer(
        peer.id,
        A2aPeerUpdate(base_url="new.example.com", status=A2aPeerStatus.INACTIVE),
    )

    # 显式传入的 status 优先于 URL 变更带来的重置
    assert peer.status == A2aPeerStatus.INACTIVE


@pytest.mark.asyncio
async def test_update_description_can_be_cleared(env) -> None:
    peer = make_peer(description="旧描述")
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    await svc.update_peer(peer.id, A2aPeerUpdate(description=None))

    assert peer.description is None


# ── 删除 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_peer_soft_deletes(env) -> None:
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)
    env.db.execute = AsyncMock()

    with patch("miles_portal.tenant.a2a.services.peers.mark_deleted", AsyncMock()) as mock_mark:
        await svc.delete_peer(peer.id)

    mock_mark.assert_awaited_once_with(env.db, peer)

    # 软删不触发 FK 级联：引用表与宿主绑定表必须显式清，否则留下指向已删 Peer 的悬空行。
    assert env.db.execute.await_count == 2
    sql = " | ".join(str(c.args[0]) for c in env.db.execute.await_args_list)
    assert "agt_agent_a2a_peer_refs" in sql
    assert "agt_a2a_peer_bindings" in sql


# ── Card 同步 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sync_card_activates_peer(env) -> None:
    peer = make_peer(status=A2aPeerStatus.PENDING, agent_card_json={}, card_display_name=None)
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    with patch(
        "miles_portal.tenant.a2a.services.peers.fetch_agent_card",
        AsyncMock(return_value=({"name": "远端", "skills": [{"id": "a"}, {"id": "b"}]}, "https://x/.well-known/agent-card.json")),
    ):
        result = await svc.sync_peer_card(peer.id)

    assert peer.status == A2aPeerStatus.ACTIVE
    assert peer.card_display_name == "远端"
    assert peer.last_error is None
    assert result.peer.skills_count == 2
    assert "2 个 skill" in result.message


@pytest.mark.asyncio
async def test_sync_card_marks_error_and_reraises(env) -> None:
    peer = make_peer(status=A2aPeerStatus.PENDING)
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    with (
        patch(
            "miles_portal.tenant.a2a.services.peers.fetch_agent_card",
            AsyncMock(side_effect=BadRequestError("HTTP 401")),
        ),
        pytest.raises(BadRequestError, match="HTTP 401"),
    ):
        await svc.sync_peer_card(peer.id)

    # 失败要留痕：否则用户只看到一次报错，列表里仍是 pending
    assert peer.status == A2aPeerStatus.ERROR
    assert peer.last_error == "HTTP 401"


@pytest.mark.asyncio
async def test_sync_card_prefers_base_url(env) -> None:
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    with patch(
        "miles_portal.tenant.a2a.services.peers.fetch_agent_card",
        AsyncMock(return_value=({"name": "x"}, "https://u/")),
    ) as mock_fetch:
        await svc.sync_peer_card(peer.id)

    assert mock_fetch.await_args.args[0] == peer.base_url
    assert mock_fetch.await_args.kwargs["auth_config"] == {}


# ── 探测 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_probe_success(env) -> None:
    with patch(
        "miles_portal.tenant.a2a.services.peers.fetch_agent_card",
        AsyncMock(return_value=({"name": "远端", "skills": [{"id": "a"}]}, "https://x/card")),
    ):
        out = await service(env).probe_url("agent.example.com")

    assert out.ok is True
    assert out.skills_count == 1
    assert "远端" in out.message


@pytest.mark.asyncio
async def test_probe_success_without_display_name(env) -> None:
    with patch(
        "miles_portal.tenant.a2a.services.peers.fetch_agent_card",
        AsyncMock(return_value=({}, "https://x/card")),
    ):
        out = await service(env).probe_url("agent.example.com")

    assert out.ok is True
    # 没有展示名时不拼「· 名称」尾巴
    assert out.message == "连通正常 · 0 个 skill"


@pytest.mark.asyncio
async def test_probe_invalid_url_returns_not_ok(env) -> None:
    # 关键回归：规范化二次抛错会让探测接口 400，前端拿不到 ok=False
    out = await service(env).probe_url("   ")

    assert out.ok is False
    assert out.card_url == ""
    assert "请填写" in out.message


@pytest.mark.asyncio
async def test_probe_http_failure_returns_not_ok(env) -> None:
    with patch(
        "miles_portal.tenant.a2a.services.peers.fetch_agent_card",
        AsyncMock(side_effect=BadRequestError("无法连接外部 Agent")),
    ):
        out = await service(env).probe_url("agent.example.com")

    assert out.ok is False
    assert out.card_url == "https://agent.example.com/.well-known/agent-card.json"
    assert "无法连接" in out.message


@pytest.mark.asyncio
async def test_get_peer_returns_detail(env) -> None:
    peer = make_peer()
    svc = service(env)
    env.db.get = AsyncMock(return_value=peer)

    out = await svc.get_peer(peer.id)

    assert out.id == peer.id
    assert out.card_display_name == "外部"
