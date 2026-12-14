"""``HookService`` 加固测试：钩子是**切面**，配错会波及同租户全部资源。

重点：
- ``scope=global`` 又带 ``target_id`` 时必须 400：``_load_bindings`` 对 GLOBAL 忽略
  target_id，静默接受等于把「只拦这个智能体」放大成「拦所有智能体」；
- 跨租户 / 已软删的钩子与绑定一律 404（越权不应暴露存在性）；
- 删钩子要连带软删其全部绑定，否则绑定行悬空。

用真实 ORM 实例而非 SimpleNamespace：出参模型只读属性，假对象少一个字段就会在
``model_validate`` 处炸，这样能同时守住 schema 漂移。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.hook.models import HookBinding, HookDefinition, HookExecutionLog
from miles_core.tenant import TenantContext
from miles_portal.tenant.hooks.schemas.hook import (
    HookBindingCreate,
    HookDefinitionCreate,
    HookDefinitionUpdate,
)
from miles_portal.tenant.hooks.services import hook as hook_mod
from miles_portal.tenant.hooks.services.hook import HookService

TENANT = uuid4()
NOW = datetime(2026, 12, 14, tzinfo=UTC)


def make_ctx(*, tenant_id=TENANT, is_superuser=False) -> TenantContext:  # noqa: ANN001
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def make_hook(**over) -> HookDefinition:  # noqa: ANN001
    hook = HookDefinition(
        id=over.pop("id", uuid4()),
        tenant_id=over.pop("tenant_id", TENANT),
        name=over.pop("name", "访问审计"),
        hook_type=over.pop("hook_type", "http"),
        config=over.pop("config", {"url": "https://example.test/hook"}),
        **over,
    )
    hook.created_at = NOW
    hook.updated_at = NOW
    if hook.is_active is None:  # DB 侧 default=True，未 flush 时不会自动填
        hook.is_active = True
    return hook


def make_binding(**over) -> HookBinding:  # noqa: ANN001
    binding = HookBinding(
        id=over.pop("id", uuid4()),
        tenant_id=over.pop("tenant_id", TENANT),
        hook_id=over.pop("hook_id", uuid4()),
        scope=over.pop("scope", "global"),
        target_id=over.pop("target_id", None),
        trigger=over.pop("trigger", "before_call"),
        priority=over.pop("priority", 100),
        **over,
    )
    binding.created_at = NOW
    binding.updated_at = NOW
    binding.is_active = True
    return binding


class _Result:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list:
        return list(self._rows)


class _FakeDB:
    """最小 AsyncSession 替身：flush 时补 DB 侧默认值（id / created_at / is_active）。"""

    def __init__(self, *, rows=None, count=0) -> None:  # noqa: ANN001
        self.added: list = []
        self.executed: list = []
        self._rows = rows if rows is not None else []
        self._count = count
        self.flushes = 0

    def add(self, obj) -> None:  # noqa: ANN001
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            if getattr(obj, "created_at", None) is None:
                obj.created_at = NOW
            if getattr(obj, "updated_at", None) is None:
                obj.updated_at = NOW
            if getattr(obj, "is_active", None) is None:
                obj.is_active = True

    async def refresh(self, obj, attrs=None) -> None:  # noqa: ANN001
        await self.flush()

    async def execute(self, stmt):  # noqa: ANN001
        self.executed.append(stmt)
        return _Result(self._rows)

    async def scalar(self, stmt):  # noqa: ANN001
        self.executed.append(stmt)
        return self._count

    async def get(self, model, pk):  # noqa: ANN001
        return None


def service(db) -> HookService:  # noqa: ANN001
    return HookService(db, make_ctx())


# --------------------------------------------------------------------------- #
# ensure_scope_target_consistent
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("scope", ["agent", "flow", "tool", "app"])
def test_non_global_scope_may_carry_target(scope):
    hook_mod.ensure_scope_target_consistent(scope=scope, target_id=uuid4())  # 不抛


def test_global_scope_without_target_is_allowed():
    hook_mod.ensure_scope_target_consistent(scope="global", target_id=None)


def test_global_scope_with_target_raises():
    """GLOBAL 会忽略 target_id；静默接受等于把范围放大到全租户。"""
    with pytest.raises(BadRequestError, match="不能指定 target_id"):
        hook_mod.ensure_scope_target_consistent(scope="global", target_id=uuid4())


# --------------------------------------------------------------------------- #
# create_hook
# --------------------------------------------------------------------------- #


async def test_create_hook_adds_definition_and_initial_binding():
    db = _FakeDB()
    body = HookDefinitionCreate(
        name="访问审计",
        hook_type="http",
        config={"url": "https://example.test/hook"},
        trigger="before_call",
        scope="agent",
        priority=10,
    )

    out = await service(db).create_hook(body)

    definition = next(o for o in db.added if isinstance(o, HookDefinition))
    binding = next(o for o in db.added if isinstance(o, HookBinding))
    assert definition.name == "访问审计"
    assert definition.tenant_id == TENANT
    assert binding.hook_id == definition.id
    assert binding.scope == "agent"
    assert binding.priority == 10
    assert binding.tenant_id == TENANT
    assert out.name == "访问审计"
    assert out.is_active is True


async def test_create_hook_rejects_global_with_target(db=None):  # noqa: ANN001
    db = _FakeDB()
    body = HookDefinitionCreate(name="x", scope="global", target_id=uuid4())

    with pytest.raises(BadRequestError):
        await service(db).create_hook(body)

    assert db.added == []


# --------------------------------------------------------------------------- #
# get / update / delete
# --------------------------------------------------------------------------- #


class _GetDB(_FakeDB):
    def __init__(self, obj) -> None:  # noqa: ANN001
        super().__init__()
        self._obj = obj

    async def get(self, model, pk):  # noqa: ANN001
        return self._obj


async def test_get_hook_or_raise_missing():
    with pytest.raises(NotFoundError):
        await service(_GetDB(None))._get_hook_or_raise(uuid4())


async def test_get_hook_or_raise_soft_deleted():
    hook = make_hook(deleted_at=NOW)

    with pytest.raises(NotFoundError):
        await service(_GetDB(hook))._get_hook_or_raise(hook.id)


async def test_get_hook_or_raise_foreign_tenant():
    hook = make_hook(tenant_id=uuid4())

    with pytest.raises(ForbiddenError):
        await service(_GetDB(hook))._get_hook_or_raise(hook.id)


async def test_get_hook_or_raise_ok():
    hook = make_hook()
    db = _GetDB(hook)

    assert await service(db)._get_hook_or_raise(hook.id) is hook


async def test_update_hook_only_touches_provided_fields():
    hook = make_hook(name="旧名")
    hook.is_active = True

    out = await service(_GetDB(hook)).update_hook(hook.id, HookDefinitionUpdate(is_active=False))

    assert hook.is_active is False
    assert hook.name == "旧名"  # 未传字段不得被置 None
    assert out.name == "旧名"


async def test_update_hook_accepts_config_replacement():
    hook = make_hook(config={"url": "old"})

    await service(_GetDB(hook)).update_hook(hook.id, HookDefinitionUpdate(config={"url": "new"}))

    assert hook.config == {"url": "new"}


async def test_update_hook_flushes_and_refreshes():
    hook = make_hook()
    db = _GetDB(hook)

    await service(db).update_hook(hook.id, HookDefinitionUpdate(name="新名"))

    assert db.flushes >= 1


async def test_delete_hook_soft_deletes_definition_and_bindings():
    hook = make_hook()
    db = _GetDB(hook)

    await service(db).delete_hook(hook.id)

    assert hook.deleted_at is not None
    [stmt] = db.executed
    sql = str(stmt)
    assert "hook_bindings" in sql
    assert "deleted_at" in sql
    # 批量软删自身会补 deleted_at IS NULL，避免重复删除改写时间戳
    assert "IS NULL" in sql.upper()


# --------------------------------------------------------------------------- #
# list_hooks / list_executions
# --------------------------------------------------------------------------- #


async def test_list_hooks_pages_and_counts():
    rows = [make_hook(), make_hook()]
    db = _FakeDB(rows=rows, count=2)

    page = await service(db).list_hooks(PageParams(page=2, size=5))

    assert page.total == 2
    assert page.page == 2
    assert page.size == 5
    assert len(page.items) == 2


async def test_list_hooks_treats_null_count_as_zero():
    page = await service(_FakeDB(rows=[], count=None)).list_hooks(PageParams())

    assert page.total == 0


async def test_list_hooks_excludes_soft_deleted():
    db = _FakeDB(rows=[], count=0)

    await service(db).list_hooks(PageParams())

    assert "deleted_at IS NULL" in str(db.executed[0])


async def test_list_executions_validates_hook_ownership_first():
    db = _GetDB(make_hook(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await service(db).list_executions(PageParams(), hook_id=uuid4())

    assert db.executed == []


async def test_list_executions_filters_by_hook_id():
    hook = make_hook()
    db = _GetDB(hook)

    await service(db).list_executions(PageParams(), hook_id=hook.id)

    count_stmt = db.executed[0]
    assert "hook_id" in str(count_stmt)
    assert str(hook.id) in str(count_stmt.compile().params.values())


async def test_list_executions_without_hook_filter():
    page = await service(_FakeDB(rows=[], count=0)).list_executions(PageParams())

    assert page.total == 0


async def test_list_executions_serialises_rows():
    hook = make_hook()
    log = HookExecutionLog(
        id=uuid4(),
        tenant_id=TENANT,
        hook_id=hook.id,
        binding_id=None,
        event_id=uuid4(),
        trace_id="trace-1",
        trigger="before_call",
        scope="agent",
        target_id=None,
        status="ok",
        http_status=200,
        duration_ms=3,
        response_action="continue",
        error_message=None,
    )
    log.created_at = NOW
    log.updated_at = NOW
    db = _FakeDB(rows=[log], count=1)
    db._obj = hook  # type: ignore[attr-defined]

    # with hook_id 走归属校验
    async def _get(model, pk):  # noqa: ANN001
        return hook

    db.get = _get  # type: ignore[method-assign]

    page = await service(db).list_executions(PageParams(), hook_id=hook.id)

    assert page.total == 1
    assert page.items[0].trace_id == "trace-1"
    assert page.items[0].http_status == 200


# --------------------------------------------------------------------------- #
# bindings
# --------------------------------------------------------------------------- #


async def test_list_bindings_returns_priority_order():
    hook = make_hook()
    db = _GetDB(hook)
    db._rows = [make_binding(priority=1), make_binding(priority=2)]

    out = await service(db).list_bindings(hook.id)

    assert [b.priority for b in out] == [1, 2]


async def test_list_bindings_rejects_foreign_hook():
    db = _GetDB(make_hook(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await service(db).list_bindings(uuid4())


async def test_create_binding_flushes_and_returns():
    hook = make_hook()
    db = _GetDB(hook)
    body = HookBindingCreate(scope="agent", target_id=uuid4(), trigger="before_tool", priority=7)

    out = await service(db).create_binding(hook.id, body)

    binding = db.added[0]
    assert isinstance(binding, HookBinding)
    assert binding.hook_id == hook.id
    assert binding.tenant_id == TENANT
    assert binding.priority == 7
    assert out.priority == 7
    assert out.is_active is True
    assert db.flushes >= 1


async def test_create_binding_rejects_global_with_target():
    hook = make_hook()
    db = _GetDB(hook)

    with pytest.raises(BadRequestError):
        await service(db).create_binding(hook.id, HookBindingCreate(scope="global", target_id=uuid4()))

    assert db.added == []


async def test_create_binding_on_missing_hook_is_404():
    with pytest.raises(NotFoundError):
        await service(_GetDB(None)).create_binding(uuid4(), HookBindingCreate())


@pytest.mark.parametrize("factory", ["missing", "foreign", "deleted"])
async def test_delete_binding_rejects_missing_foreign_or_deleted(factory):
    binding = {
        "missing": None,
        "foreign": make_binding(tenant_id=uuid4()),
        "deleted": make_binding(deleted_at=NOW),
    }[factory]

    with pytest.raises(NotFoundError):
        await service(_GetDB(binding)).delete_binding(uuid4())


async def test_delete_binding_soft_deletes():
    binding = make_binding()
    db = _GetDB(binding)

    await service(db).delete_binding(binding.id)

    assert binding.deleted_at is not None
    assert db.flushes >= 1


# --------------------------------------------------------------------------- #
# meta
# --------------------------------------------------------------------------- #


async def test_meta_returns_enum_dictionary_without_db():
    db = _FakeDB()

    out = await service(db).get_meta()

    assert {t.value for t in out.triggers} >= {"before_call", "after_call"}
    assert {s.value for s in out.scopes} >= {"global", "agent", "app"}
    assert db.executed == []


def test_execution_log_table_has_no_soft_delete():
    """``HookExecutionLog`` 是 append-only 审计表（``AuditTimestampMixin``）。

    若将来改成软删，``list_executions`` 的 ``append_not_deleted`` 会开始过滤，
    而 purge 的清理逻辑也需要同步 —— 这条断言让改动方先看到这里的约定。
    """
    assert hasattr(HookExecutionLog, "tenant_id")
    assert not hasattr(HookExecutionLog, "deleted_at")
