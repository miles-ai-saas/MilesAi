"""应用市场审核权限判定（``review_config``）与审核动作（``review_core``）。

这里的每一条都是**权限边界**，写错不会报错只会放行：

- ``tenant`` 模式未指定审核租户时，设计文档 §3.2 要求退化为「发布方自审」；
  此前该配置下任何租户都能审全平台队列 —— 发布方自审自通过，审核形同不存在；
- ``platform`` / ``off`` 模式下租户侧必须 403，反之平台侧也必须 403；
- 审核动作只接受 ``pending_review``，重复审核不得改写审核人与时间。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError
from miles_core.models.marketplace import MarketplaceApp, MarketplaceAppStatus
from miles_core.tenant import TenantContext
from miles_portal.marketplace import review_config as cfg
from miles_portal.marketplace import review_core as core

TENANT = uuid4()
OTHER = uuid4()


def ctx(tenant_id=TENANT) -> TenantContext:  # noqa: ANN001
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="reviewer",
        is_superuser=False,
        permissions=frozenset(),
    )


def settings(*, mode=None, tenant_id=None, scope="designated") -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(
        marketplace_review_mode=mode,
        marketplace_review_tenant_id=tenant_id,
        marketplace_review_scope=scope,
    )


@pytest.fixture
def env(monkeypatch):
    """可拨动的 settings 与 sys_configs 替身。"""
    state = SimpleNamespace(settings=settings(), db_mode=None, db_tenant=None)

    monkeypatch.setattr(cfg, "get_settings", lambda: state.settings)

    def _scalar_factory():
        async def _scalar(stmt):  # noqa: ANN001
            # 配置键是绑定参数（不进 SQL 文本），按参数值区分两行 sys_configs
            keys = set(stmt.compile().params.values())
            if cfg.CONFIG_KEY_MODE in keys:
                return state.db_mode
            if cfg.CONFIG_KEY_TENANT in keys:
                return state.db_tenant
            return None

        return _scalar

    state.make_db = lambda: SimpleNamespace(scalar=_scalar_factory())
    return state


# --------------------------------------------------------------------------- #
# normalize_review_mode
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "platform"),
        ("", "platform"),
        ("  ", "platform"),
        ("tenant", "tenant"),
        (" TENANT ", "tenant"),
        ("platform", "platform"),
        ("off", "off"),
        ("OFF", "off"),
        ("bogus", "platform"),
    ],
)
def test_normalize_review_mode(raw, expected):
    assert cfg.normalize_review_mode(raw) == expected


# --------------------------------------------------------------------------- #
# _config_scalar
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("tenant", "tenant"),
        ({"value": "off"}, "off"),
        ({"mode": "platform"}, "platform"),
        ({"value": None}, "None"),
        ({"other": 1}, "{'other': 1}"),
        (3, "3"),
    ],
)
def test_config_scalar_shapes(raw, expected):
    assert cfg._config_scalar(raw) == expected


# --------------------------------------------------------------------------- #
# get_marketplace_review_mode
# --------------------------------------------------------------------------- #


async def test_mode_prefers_settings(env):
    env.settings = settings(mode="off")
    env.db_mode = "tenant"

    assert await cfg.get_marketplace_review_mode(env.make_db()) == "off"


async def test_mode_falls_back_to_sys_config(env):
    assert await cfg.get_marketplace_review_mode(env.make_db()) == "platform"

    env.db_mode = {"value": "tenant"}
    assert await cfg.get_marketplace_review_mode(env.make_db()) == "tenant"


async def test_mode_normalises_bad_config_value(env):
    env.db_mode = "nonsense"

    assert await cfg.get_marketplace_review_mode(env.make_db()) == "platform"


async def test_mode_without_db_defaults_to_platform(env):
    assert await cfg.get_marketplace_review_mode(None) == "platform"


# --------------------------------------------------------------------------- #
# get_marketplace_review_tenant_id
# --------------------------------------------------------------------------- #


async def test_review_tenant_from_settings(env):
    env.settings = settings(tenant_id=str(TENANT))

    assert await cfg.get_marketplace_review_tenant_id(env.make_db()) == TENANT


async def test_invalid_settings_tenant_id_falls_through_to_sys_config(env, caplog):
    """env 写错不该顺带废掉 sys_configs 里的有效值（否则审核策略静默降级为自审）。"""
    env.settings = settings(tenant_id="not-a-uuid")
    env.db_tenant = str(OTHER)

    with caplog.at_level("WARNING"):
        assert await cfg.get_marketplace_review_tenant_id(env.make_db()) == OTHER

    assert "不是合法 UUID" in caplog.text


async def test_invalid_settings_tenant_id_without_db_returns_none(env, caplog):
    env.settings = settings(tenant_id="not-a-uuid")

    with caplog.at_level("WARNING"):
        assert await cfg.get_marketplace_review_tenant_id(None) is None

    assert "不是合法 UUID" in caplog.text


async def test_review_tenant_from_sys_config(env):
    env.db_tenant = {"value": str(OTHER)}

    assert await cfg.get_marketplace_review_tenant_id(env.make_db()) == OTHER


async def test_invalid_db_tenant_id_returns_none(env, caplog):
    env.db_tenant = "nope"

    with caplog.at_level("WARNING"):
        assert await cfg.get_marketplace_review_tenant_id(env.make_db()) is None

    assert "不是合法 UUID" in caplog.text


async def test_no_review_tenant_configured(env):
    assert await cfg.get_marketplace_review_tenant_id(env.make_db()) is None
    assert await cfg.get_marketplace_review_tenant_id(None) is None


# --------------------------------------------------------------------------- #
# is_publisher_review_scope / is_publisher_scoped
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("scope", "expected"), [("publisher", True), ("PUBLISHER ", True), ("designated", False), ("", False)])
def test_is_publisher_review_scope(env, scope, expected):
    env.settings = settings(scope=scope)

    assert cfg.is_publisher_review_scope() is expected


async def test_explicit_publisher_scope_is_publisher_scoped(env):
    env.settings = settings(mode="tenant", scope="publisher")

    assert await cfg.is_publisher_scoped(env.make_db()) is True


async def test_tenant_mode_without_review_tenant_is_publisher_scoped(env):
    """§3.2 二选一：没指定审核租户就只能发布方自审，否则发布方可自审自通过。"""
    env.settings = settings(mode="tenant")

    assert await cfg.is_publisher_scoped(env.make_db()) is True


async def test_tenant_mode_with_review_tenant_is_not_publisher_scoped(env):
    env.settings = settings(mode="tenant", tenant_id=str(OTHER))

    assert await cfg.is_publisher_scoped(env.make_db()) is False


@pytest.mark.parametrize("mode", ["platform", "off"])
async def test_non_tenant_mode_is_not_publisher_scoped(env, mode):
    env.settings = settings(mode=mode)

    assert await cfg.is_publisher_scoped(env.make_db()) is False


# --------------------------------------------------------------------------- #
# require_tenant_review_allowed
# --------------------------------------------------------------------------- #


async def test_platform_mode_blocks_tenant_review(env):
    env.settings = settings(mode="platform")

    with pytest.raises(ForbiddenError, match="平台运营审核"):
        await cfg.require_tenant_review_allowed(env.make_db(), ctx())


async def test_off_mode_blocks_tenant_review(env):
    env.settings = settings(mode="off")

    with pytest.raises(ForbiddenError, match="未启用"):
        await cfg.require_tenant_review_allowed(env.make_db(), ctx())


async def test_tenant_mode_allows_designated_review_tenant(env):
    env.settings = settings(mode="tenant", tenant_id=str(TENANT))

    await cfg.require_tenant_review_allowed(env.make_db(), ctx())


async def test_tenant_mode_blocks_other_tenant(env):
    env.settings = settings(mode="tenant", tenant_id=str(OTHER))

    with pytest.raises(ForbiddenError, match="无权审核"):
        await cfg.require_tenant_review_allowed(env.make_db(), ctx())


async def test_tenant_mode_without_review_tenant_does_not_block_here(env):
    """归属校验交给 ``assert_tenant_can_review_app``（退化为发布方自审）。"""
    env.settings = settings(mode="tenant")

    await cfg.require_tenant_review_allowed(env.make_db(), ctx())


async def test_publisher_scope_skips_designated_tenant_check(env):
    env.settings = settings(mode="tenant", tenant_id=str(OTHER), scope="publisher")

    await cfg.require_tenant_review_allowed(env.make_db(), ctx())


# --------------------------------------------------------------------------- #
# assert_tenant_can_review_app
# --------------------------------------------------------------------------- #


async def test_publisher_scope_allows_own_app(env):
    env.settings = settings(mode="tenant", scope="publisher")

    await cfg.assert_tenant_can_review_app(env.make_db(), ctx(), publisher_tenant_id=TENANT)


async def test_publisher_scope_blocks_foreign_app(env):
    env.settings = settings(mode="tenant", scope="publisher")

    with pytest.raises(ForbiddenError, match="本租户发布"):
        await cfg.assert_tenant_can_review_app(env.make_db(), ctx(), publisher_tenant_id=OTHER)


async def test_tenant_mode_without_designated_tenant_becomes_self_review(env):
    """未指定审核租户 + 非 publisher 配置：也不能审别家应用（否则等于全平台互通）。"""
    env.settings = settings(mode="tenant")

    with pytest.raises(ForbiddenError, match="本租户发布"):
        await cfg.assert_tenant_can_review_app(env.make_db(), ctx(), publisher_tenant_id=OTHER)


async def test_designated_tenant_may_review_foreign_app(env):
    env.settings = settings(mode="tenant", tenant_id=str(TENANT))

    await cfg.assert_tenant_can_review_app(env.make_db(), ctx(), publisher_tenant_id=OTHER)


async def test_app_without_publisher_is_not_own(env):
    env.settings = settings(mode="tenant", scope="publisher")

    with pytest.raises(ForbiddenError):
        await cfg.assert_tenant_can_review_app(env.make_db(), ctx(), publisher_tenant_id=None)


# --------------------------------------------------------------------------- #
# require_platform_review_allowed
# --------------------------------------------------------------------------- #


async def test_platform_review_allowed_only_in_platform_mode(env):
    env.settings = settings(mode="platform")
    await cfg.require_platform_review_allowed(env.make_db())


@pytest.mark.parametrize("mode", ["tenant", "off"])
async def test_platform_review_blocked_outside_platform_mode(env, mode):
    env.settings = settings(mode=mode)

    with pytest.raises(ForbiddenError, match="租户侧审核"):
        await cfg.require_platform_review_allowed(env.make_db())


# --------------------------------------------------------------------------- #
# review_core：approve / reject
# --------------------------------------------------------------------------- #


def app(status=MarketplaceAppStatus.PENDING_REVIEW, **over):  # noqa: ANN001
    row = MarketplaceApp(
        id=uuid4(),
        publisher_tenant_id=over.pop("publisher_tenant_id", TENANT),
        name="报表助手",
        status=status,
        manifest={},
    )
    for key, value in over.items():
        setattr(row, key, value)
    return row


class _DB:
    def __init__(self) -> None:
        self.flushes = 0

    async def flush(self) -> None:
        self.flushes += 1


async def test_approve_publishes_and_records_tenant_reviewer():
    row = app(review_note="旧驳回原因")
    db = _DB()

    out = await core.approve_marketplace_app(db, row, reviewer_type="tenant", reviewer_user_id=TENANT)

    assert out is row
    assert row.status == MarketplaceAppStatus.PUBLISHED
    assert row.reviewer_type == "tenant"
    assert row.reviewed_by == TENANT
    assert row.reviewed_by_admin_id is None
    assert row.review_note is None  # 通过后清掉历史驳回原因
    assert row.reviewed_at is not None
    assert db.flushes == 1


async def test_approve_records_admin_reviewer_and_clears_user():
    row = app(reviewed_by=TENANT)
    db = _DB()
    admin_id = uuid4()

    await core.approve_marketplace_app(db, row, reviewer_type="admin", reviewer_admin_id=admin_id)

    assert row.reviewed_by is None
    assert row.reviewed_by_admin_id == admin_id
    assert row.reviewer_type == "admin"


@pytest.mark.parametrize(
    "status",
    [
        MarketplaceAppStatus.DRAFT,
        MarketplaceAppStatus.PUBLISHED,
        MarketplaceAppStatus.REJECTED,
        MarketplaceAppStatus.ARCHIVED,
    ],
)
async def test_approve_rejects_non_pending(status):
    row = app(status=status)

    with pytest.raises(BadRequestError, match="仅待审核应用可通过"):
        await core.approve_marketplace_app(_DB(), row, reviewer_type="tenant", reviewer_user_id=TENANT)


async def test_reject_writes_note_and_reviewer():
    db = _DB()

    row = await core.reject_marketplace_app(db, app(), note="素材不完整", reviewer_type="tenant", reviewer_user_id=TENANT)

    assert row.status == MarketplaceAppStatus.REJECTED
    assert row.review_note == "素材不完整"
    assert row.reviewed_by == TENANT
    assert row.reviewed_by_admin_id is None
    assert db.flushes == 1


async def test_reject_records_admin_reviewer():
    admin_id = uuid4()

    row = await core.reject_marketplace_app(_DB(), app(reviewed_by=TENANT), note="x", reviewer_type="admin", reviewer_admin_id=admin_id)

    assert row.reviewed_by is None
    assert row.reviewed_by_admin_id == admin_id


@pytest.mark.parametrize("note", [None, "", "   "])
async def test_reject_without_note_uses_placeholder(note):
    row = await core.reject_marketplace_app(_DB(), app(), note=note, reviewer_type="tenant", reviewer_user_id=TENANT)

    assert row.review_note == "未填写驳回原因"


async def test_reject_strips_note():
    row = await core.reject_marketplace_app(_DB(), app(), note="  缺少截图  ", reviewer_type="tenant", reviewer_user_id=TENANT)

    assert row.review_note == "缺少截图"


@pytest.mark.parametrize("status", [MarketplaceAppStatus.DRAFT, MarketplaceAppStatus.PUBLISHED, MarketplaceAppStatus.ARCHIVED])
async def test_reject_rejects_non_pending(status):
    with pytest.raises(BadRequestError, match="仅待审核应用可驳回"):
        await core.reject_marketplace_app(_DB(), app(status=status), note="x", reviewer_type="tenant", reviewer_user_id=TENANT)
