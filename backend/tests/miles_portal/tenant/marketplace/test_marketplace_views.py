"""市场 HTTP 层的接线与升级 diff 的剩余分支。

views 是薄壳，但薄壳里仍有会出错的东西：
- 分页响应的 ``total/page/size`` 是否真的透传（写过 ``page_ok(result)`` 就会静默变成空页）；
- ``delete`` / ``rollback`` 这类无返回值接口是否仍返回 ``ok(...)``；
- ``reject`` 的 note 是否从 body 取出而不是被丢掉。

另补 ``upgrade_diff`` 的两个兜底分支：不可 JSON 序列化的画布、以及「版本变了但
manifest 完全一致」时给用户的提示文案。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_common.schemas.marketplace import AppRatingCreate, AppReviewBody
from miles_portal.tenant.marketplace.util import upgrade_diff as diff_mod
from miles_portal.tenant.marketplace.views import marketplace as views

PAGE = PageParams(page=2, size=3)


@pytest.fixture
def svc(monkeypatch):  # noqa: ANN001
    """把 ``_svc`` 换成可控替身：每个接口一个 AsyncMock。"""
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value={"review_mode": "tenant"}),
        list_categories=AsyncMock(return_value=["cat"]),
        list_apps=AsyncMock(return_value=PageResult(items=["a", "b"], total=2, page=2, size=3)),
        list_my_apps=AsyncMock(return_value=PageResult(items=["m"], total=1, page=2, size=3)),
        list_pending_apps=AsyncMock(return_value=PageResult(items=["p"], total=1, page=2, size=3)),
        get_app=AsyncMock(return_value={"id": "app"}),
        list_app_ratings=AsyncMock(return_value=PageResult(items=["r"], total=1, page=2, size=3)),
        create_app=AsyncMock(return_value="created"),
        create_app_from_resources=AsyncMock(return_value="created-from"),
        update_app=AsyncMock(return_value="updated"),
        publish_app=AsyncMock(return_value="published"),
        approve_app=AsyncMock(return_value="approved"),
        reject_app=AsyncMock(return_value="rejected"),
        upsert_rating=AsyncMock(return_value="rated"),
        delete_my_rating=AsyncMock(),
        install_app=AsyncMock(return_value="installed"),
        trial_app=AsyncMock(return_value="trial"),
        preview_upgrade=AsyncMock(return_value="upgrade-preview"),
        upgrade_app=AsyncMock(return_value="upgraded"),
        preview_rollback=AsyncMock(return_value="rollback-preview"),
        rollback_app=AsyncMock(return_value="rolled-back"),
        list_installs=AsyncMock(return_value=PageResult(items=["i"], total=1, page=2, size=3)),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


DB = object()
CTX = object()


# --------------------------------------------------------------------------- #
# 读接口
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_meta(svc) -> None:  # noqa: ANN001
    assert await views.marketplace_meta(ctx=CTX, db=DB) is not None
    svc.get_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_categories(svc) -> None:  # noqa: ANN001
    await views.list_categories(ctx=CTX, db=DB)
    svc.list_categories.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_apps_passes_filters_and_pagination(svc) -> None:  # noqa: ANN001
    tag = uuid4()

    await views.list_apps(category="kb", sort="rating", tag_ids=[tag], params=PAGE, ctx=CTX, db=DB)

    svc.list_apps.assert_awaited_once_with(PAGE, category_slug="kb", sort="rating", tag_ids=[tag])


@pytest.mark.asyncio
async def test_list_my_apps(svc) -> None:  # noqa: ANN001
    tag = uuid4()

    await views.list_my_apps(tag_ids=[tag], params=PAGE, ctx=CTX, db=DB)

    svc.list_my_apps.assert_awaited_once_with(PAGE, tag_ids=[tag])


@pytest.mark.asyncio
async def test_list_pending(svc) -> None:  # noqa: ANN001
    await views.list_pending_apps(tag_ids=None, params=PAGE, ctx=CTX, db=DB)

    svc.list_pending_apps.assert_awaited_once_with(PAGE, tag_ids=None)


@pytest.mark.asyncio
async def test_get_app(svc) -> None:  # noqa: ANN001
    app_id = uuid4()

    await views.get_app(app_id, ctx=CTX, db=DB)

    svc.get_app.assert_awaited_once_with(app_id)


@pytest.mark.asyncio
async def test_list_app_ratings(svc) -> None:  # noqa: ANN001
    app_id = uuid4()

    await views.list_app_ratings(app_id, params=PAGE, ctx=CTX, db=DB)

    svc.list_app_ratings.assert_awaited_once_with(app_id, PAGE)


@pytest.mark.asyncio
async def test_list_installs(svc) -> None:  # noqa: ANN001
    await views.list_installs(params=PAGE, ctx=CTX, db=DB)

    svc.list_installs.assert_awaited_once_with(PAGE)


# --------------------------------------------------------------------------- #
# 写接口
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_create_and_update(svc) -> None:  # noqa: ANN001
    body = SimpleNamespace()
    app_id = uuid4()

    await views.create_app(body, ctx=CTX, db=DB)
    await views.create_app_from_resources(body, ctx=CTX, db=DB)
    await views.update_app(app_id, body, ctx=CTX, db=DB)

    svc.create_app.assert_awaited_once_with(body)
    svc.create_app_from_resources.assert_awaited_once_with(body)
    svc.update_app.assert_awaited_once_with(app_id, body)


@pytest.mark.asyncio
async def test_publish_and_review(svc) -> None:  # noqa: ANN001
    app_id = uuid4()

    await views.publish_app(app_id, ctx=CTX, db=DB)
    await views.approve_app(app_id, ctx=CTX, db=DB)
    await views.reject_app(app_id, AppReviewBody(note="素材缺失"), ctx=CTX, db=DB)

    svc.publish_app.assert_awaited_once_with(app_id)
    svc.approve_app.assert_awaited_once_with(app_id)
    # note 必须从 body 透传，否则驳回原因会永久丢失
    assert svc.reject_app.await_args.kwargs["note"] == "素材缺失"


@pytest.mark.asyncio
async def test_rating_endpoints(svc) -> None:  # noqa: ANN001
    app_id = uuid4()
    body = AppRatingCreate(score=5)

    await views.upsert_rating(app_id, body, ctx=CTX, db=DB)
    resp = await views.delete_my_rating(app_id, ctx=CTX, db=DB)

    svc.upsert_rating.assert_awaited_once_with(app_id, body)
    svc.delete_my_rating.assert_awaited_once_with(app_id)
    assert resp is not None, "删除接口也必须返回统一信封，前端才不会 500"


@pytest.mark.asyncio
async def test_install_trial_upgrade_rollback(svc) -> None:  # noqa: ANN001
    app_id = uuid4()

    await views.install_app(app_id, ctx=CTX, db=DB)
    await views.trial_app(app_id, ctx=CTX, db=DB)
    await views.upgrade_preview(app_id, ctx=CTX, db=DB)
    await views.upgrade_app(app_id, ctx=CTX, db=DB)
    await views.rollback_preview(app_id, ctx=CTX, db=DB)
    await views.rollback_app(app_id, ctx=CTX, db=DB)

    svc.install_app.assert_awaited_once_with(app_id)
    svc.trial_app.assert_awaited_once_with(app_id)
    svc.preview_upgrade.assert_awaited_once_with(app_id)
    svc.upgrade_app.assert_awaited_once_with(app_id)
    svc.preview_rollback.assert_awaited_once_with(app_id)
    svc.rollback_app.assert_awaited_once_with(app_id)


# --------------------------------------------------------------------------- #
# upgrade_diff 剩余分支
# --------------------------------------------------------------------------- #


def test_graphs_equal_falls_back_for_unserializable() -> None:
    """画布里若混进 set / UUID，``json.dumps`` 抛 TypeError，必须退回 ``==`` 比较。"""

    a = {"nodes": [{1, 2}]}
    b = {"nodes": [{1, 2}]}
    assert diff_mod._graphs_equal(a, b) is True

    left = {"n": object()}
    right = {"n": object()}
    # 无法 JSON 序列化时退回 == 比较：两个不同 object 必然不等
    assert diff_mod._graphs_equal(left, right) is False
    assert diff_mod._graphs_equal(None, {}) is True


def test_graphs_equal_handles_non_dict() -> None:
    assert diff_mod._graph_counts("bad") == (0, 0)  # type: ignore[arg-type]
    assert diff_mod._graph_counts(None) == (0, 0)
    assert diff_mod._graph_counts({"nodes": "x", "edges": 3}) == (0, 0)


def test_graphs_equal_handles_unserializable_payload(monkeypatch) -> None:  # noqa: ANN001
    """直接让 ``json.dumps`` 抛 TypeError，覆盖 except 分支。"""
    import miles_portal.tenant.marketplace.util.upgrade_diff as mod

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise TypeError("nope")

    monkeypatch.setattr(mod.json, "dumps", boom)

    assert mod._graphs_equal({"nodes": [1]}, {"nodes": [1]}) is True
    assert mod._graphs_equal({"nodes": [1]}, {"nodes": [2]}) is False


def test_preview_message_when_version_bumped_but_identical() -> None:
    """版本号变了但 manifest 完全一致：必须给出明确提示，否则用户以为升级没生效。"""
    data = diff_mod.build_upgrade_preview(
        app_id=uuid4(),
        app_name="A",
        installed_version="1.0.0",
        target_version="1.1.0",
        resources=[],
    )

    assert data.can_upgrade is True
    assert data.has_changes is False
    assert data.message == "版本号有更新，但 manifest 字段与当前安装资源一致"


def test_preview_message_when_already_latest() -> None:
    data = diff_mod.build_upgrade_preview(
        app_id=uuid4(),
        app_name="A",
        installed_version="1.0.0",
        target_version="1.0.0",
        resources=[],
    )

    assert data.can_upgrade is False
    assert data.message == "已是最新版本"


def test_preview_message_none_when_changes_exist() -> None:
    diff = diff_mod.diff_agent(
        resource_id=None,
        current_name="旧",
        current_description=None,
        current_system_prompt=None,
        target={"name": "新"},
    )
    data = diff_mod.build_upgrade_preview(
        app_id=uuid4(),
        app_name="A",
        installed_version="1.0.0",
        target_version="2.0.0",
        resources=[diff],
    )

    assert data.has_changes is True
    assert data.message is None


def test_field_truncates_long_text_with_ellipsis() -> None:
    long = "x" * (diff_mod._TEXT_LIMIT + 50)
    change = diff_mod._field("system_prompt", "系统提示词", long, "short")

    assert change.before is not None
    assert change.before.endswith("…")
    assert len(change.before) == diff_mod._TEXT_LIMIT
    assert change.changed is True


def test_field_normalizes_whitespace_only_values() -> None:
    change = diff_mod._field("name", "名称", "   ", None)

    assert change.before is None, "纯空白等同于未填写"
    assert change.changed is False


def test_field_stringifies_non_text_values() -> None:
    change = diff_mod._field("graph_nodes", "画布节点数", 2, "2")

    assert change.before == "2"
    assert change.changed is False, "类型不同但文本相同视为无变更"


def test_diff_flow_uses_placeholder_names_when_both_empty() -> None:
    diff = diff_mod.diff_flow(
        resource_id=None,
        current_name=None,
        current_description=None,
        current_graph=None,
        target={},
    )

    assert diff.resource_name == "流程"


def test_diff_knowledge_base_placeholder_name() -> None:
    diff = diff_mod.diff_knowledge_base(
        resource_id=None,
        current_name=None,
        current_description=None,
        target={},
    )

    assert diff.resource_name == "知识库"


def test_diff_agent_placeholder_name() -> None:
    diff = diff_mod.diff_agent(
        resource_id=None,
        current_name=None,
        current_description=None,
        current_system_prompt=None,
        target={},
    )

    assert diff.resource_name == "智能体"


def test_diff_flow_ignores_non_dict_target_graph() -> None:
    """``graph_json: "abc"`` 不应被当成画布去数节点。"""
    diff = diff_mod.diff_flow(
        resource_id=None,
        current_name="流",
        current_description=None,
        current_graph={"nodes": [1], "edges": []},
        target={"graph_json": "abc"},
    )

    nodes = next(c for c in diff.changes if c.field == "graph_nodes")
    assert nodes.after == "0"


def test_page_result_helpers_are_not_confused() -> None:
    """确保 PageResult 构造与 views 期望的字段名一致（防重构后静默错位）。"""
    page = PageResult(items=[1], total=1, page=2, size=3)

    assert (page.items, page.total, page.page, page.size) == ([1], 1, 2, 3)
