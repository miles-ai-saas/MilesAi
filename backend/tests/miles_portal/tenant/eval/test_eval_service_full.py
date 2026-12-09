"""EvalService：数据集/用例 CRUD 与创建批跑。

评测的子资源（用例、run、run item）都挂在数据集下，租户归属必须**取自数据集**
而不是请求上下文——否则超管代管他租户数据集时，用例会落进超管自己的租户，
数据集属主反而查不到；run 则会以错误租户构造 chat 上下文而必然失败。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.eval import EvalRunStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.eval.schemas.eval import (
    EvalCaseCreate,
    EvalCaseCsvImport,
    EvalCasePromoteFromCallCreate,
    EvalCaseUpdate,
    EvalDatasetCreate,
    EvalDatasetUpdate,
    EvalRunCreate,
)
from miles_portal.tenant.eval.services import eval_service as mod
from miles_portal.tenant.eval.services.eval_service import EvalService

TENANT = uuid4()
OTHER_TENANT = uuid4()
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
        "permissions": frozenset(["agent:read", "agent:write"]),
    }
    return TenantContext(**{**defaults, **kw})


def make_dataset(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "回归集",
        "description": None,
        "deleted_at": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_case(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "dataset_id": uuid4(),
        "name": "用例",
        "query": "问题",
        "expected": None,
        "sort_index": 0,
        "created_at": NOW,
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_agent(**kw) -> SimpleNamespace:
    defaults = {"id": uuid4(), "tenant_id": TENANT, "deleted_at": None}
    return SimpleNamespace(**{**defaults, **kw})


def make_run(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "dataset_id": uuid4(),
        "agent_id": uuid4(),
        "status": EvalRunStatus.PENDING.value,
        "scoring_mode": "auto",
        "options": {},
        "started_at": None,
        "finished_at": None,
        "error_message": None,
        "summary": {},
        "created_at": NOW,
    }
    return SimpleNamespace(**{**defaults, **kw})


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.delete = AsyncMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.get = AsyncMock(return_value=None)
    db.scalar = AsyncMock(return_value=0)
    db.execute = AsyncMock(return_value=_Rows([]))

    async def _flush() -> None:
        # 真实 flush 会补齐 Python 端默认值（uuid、时间戳、JSON 列）
        for call in db.add.call_args_list:
            row = call.args[0]
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if getattr(row, "created_at", None) is None:
                row.created_at = NOW
            if getattr(row, "updated_at", None) is None:
                row.updated_at = NOW
            if getattr(row, "sort_index", "missing") == "missing":
                row.sort_index = 0

    db.flush = AsyncMock(side_effect=_flush)

    monkeypatch.setattr(mod, "mark_deleted", AsyncMock())

    ctx = make_ctx()
    return SimpleNamespace(service=EvalService(db, ctx), db=db, ctx=ctx)


# ── 数据集 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_datasets_paginates_with_case_counts(env) -> None:
    ds1, ds2 = make_dataset(), make_dataset(name="空集")
    env.db.scalar = AsyncMock(return_value=2)
    env.db.execute = AsyncMock(
        side_effect=[
            _Rows([ds1, ds2]),
            _Rows([(ds1.id, 3)]),
        ]
    )

    page = await env.service.list_datasets(PageParams(page=1, size=10))

    assert [item.name for item in page.items] == ["回归集", "空集"]
    assert [item.case_count for item in page.items] == [3, 0]
    assert page.total == 2


@pytest.mark.asyncio
async def test_list_datasets_empty_page_skips_count_query(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=_Rows([]))

    page = await env.service.list_datasets(PageParams(page=1, size=10))

    assert page.items == []
    assert page.total == 0
    # 没有数据集时不应再发聚合查询
    assert env.db.execute.await_count == 1


@pytest.mark.asyncio
async def test_create_dataset_strips_name(env) -> None:
    out = await env.service.create_dataset(EvalDatasetCreate(name="  回归集  "))

    assert out.name == "回归集"
    assert out.case_count == 0
    env.db.add.assert_called_once()


@pytest.mark.asyncio
async def test_get_dataset_returns_count(env) -> None:
    ds = make_dataset()
    env.db.get = AsyncMock(return_value=ds)
    env.db.execute = AsyncMock(return_value=_Rows([(ds.id, 5)]))

    out = await env.service.get_dataset(ds.id)

    assert out.case_count == 5


@pytest.mark.asyncio
async def test_get_dataset_missing_raises(env) -> None:
    env.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError, match="数据集"):
        await env.service.get_dataset(uuid4())


@pytest.mark.asyncio
async def test_get_dataset_soft_deleted_raises(env) -> None:
    env.db.get = AsyncMock(return_value=make_dataset(deleted_at=NOW))
    with pytest.raises(NotFoundError):
        await env.service.get_dataset(uuid4())


@pytest.mark.asyncio
async def test_get_dataset_blocks_cross_tenant(env) -> None:
    env.db.get = AsyncMock(return_value=make_dataset(tenant_id=OTHER_TENANT))
    with pytest.raises(ForbiddenError):
        await env.service.get_dataset(uuid4())


@pytest.mark.asyncio
async def test_update_dataset_partial(env) -> None:
    ds = make_dataset(name="旧", description="旧描述")
    env.db.get = AsyncMock(return_value=ds)
    env.db.execute = AsyncMock(return_value=_Rows([]))

    out = await env.service.update_dataset(ds.id, EvalDatasetUpdate(name=" 新 "))

    assert out.name == "新"
    assert out.description == "旧描述"


@pytest.mark.asyncio
async def test_update_dataset_can_clear_description(env) -> None:
    ds = make_dataset(description="旧描述")
    env.db.get = AsyncMock(return_value=ds)
    env.db.execute = AsyncMock(return_value=_Rows([]))

    out = await env.service.update_dataset(ds.id, EvalDatasetUpdate(description=None))
    # None 表示「未提供」，不应清空
    assert out.description == "旧描述"

    env.db.get = AsyncMock(return_value=ds)
    ds.description = "旧描述"
    await env.service.update_dataset(ds.id, EvalDatasetUpdate(description=""))
    assert ds.description == ""


@pytest.mark.asyncio
async def test_delete_dataset_soft_deletes(env) -> None:
    ds = make_dataset()
    env.db.get = AsyncMock(return_value=ds)

    await env.service.delete_dataset(ds.id)

    mod.mark_deleted.assert_awaited_once_with(env.db, ds)


# ── 用例 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_cases_filters_by_dataset_only(env) -> None:
    ds = make_dataset()
    case = make_case(dataset_id=ds.id)
    env.db.get = AsyncMock(return_value=ds)
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Rows([case]))

    page = await env.service.list_cases(ds.id, PageParams(page=1, size=10))

    assert page.total == 1
    assert page.items[0].query == "问题"
    sql = str(env.db.scalar.await_args.args[0])
    # 只按 dataset 过滤，超管才有机会看到他租户数据集的用例
    assert "eval_cases.dataset_id" in sql
    assert "eval_cases.tenant_id" not in sql


@pytest.mark.asyncio
async def test_create_case_inherits_dataset_tenant(env) -> None:
    ds = make_dataset(tenant_id=OTHER_TENANT)
    env.db.get = AsyncMock(return_value=ds)
    env.service = EvalService(env.db, make_ctx(is_superuser=True))

    out = await env.service.create_case(ds.id, EvalCaseCreate(query="  问题  ", name="  用例  "))

    row = env.db.add.call_args.args[0]
    assert row.tenant_id == OTHER_TENANT
    assert row.query == "问题"
    assert out.name == "用例"


@pytest.mark.asyncio
async def test_create_case_allows_blank_name(env) -> None:
    ds = make_dataset()
    env.db.get = AsyncMock(return_value=ds)

    out = await env.service.create_case(ds.id, EvalCaseCreate(query="q"))

    assert out.name is None


@pytest.mark.asyncio
async def test_update_case_partial_fields(env) -> None:
    ds = make_dataset()
    case = make_case(dataset_id=ds.id, expected={"contains": "a"}, sort_index=3)
    env.db.get = AsyncMock(side_effect=[ds, case])

    out = await env.service.update_case(
        ds.id,
        case.id,
        EvalCaseUpdate(query="  新问题 ", name="  ", sort_index=9, expected={"exact": "新答案"}),
    )

    assert out.query == "新问题"
    assert out.name is None
    assert out.sort_index == 9
    assert out.expected == {"exact": "新答案"}


@pytest.mark.asyncio
async def test_update_case_rejects_foreign_case(env) -> None:
    ds = make_dataset()
    other_case = make_case(dataset_id=uuid4())
    env.db.get = AsyncMock(side_effect=[ds, other_case])

    with pytest.raises(NotFoundError, match="用例"):
        await env.service.update_case(ds.id, other_case.id, EvalCaseUpdate(query="x"))


@pytest.mark.asyncio
async def test_update_case_blocks_cross_tenant_case(env) -> None:
    ds = make_dataset()
    case = make_case(dataset_id=ds.id, tenant_id=OTHER_TENANT)
    env.db.get = AsyncMock(side_effect=[ds, case])

    with pytest.raises(ForbiddenError):
        await env.service.update_case(ds.id, case.id, EvalCaseUpdate(query="x"))


@pytest.mark.asyncio
async def test_delete_case_hard_deletes(env) -> None:
    ds = make_dataset()
    case = make_case(dataset_id=ds.id)
    env.db.get = AsyncMock(side_effect=[ds, case])

    await env.service.delete_case(ds.id, case.id)

    env.db.delete.assert_awaited_once_with(case)


@pytest.mark.asyncio
async def test_import_cases_csv_appends_after_max_sort_index(env) -> None:
    ds = make_dataset(tenant_id=OTHER_TENANT)
    env.service = EvalService(env.db, make_ctx(is_superuser=True))
    env.db.get = AsyncMock(return_value=ds)
    env.db.scalar = AsyncMock(return_value=4)

    out = await env.service.import_cases_csv(
        ds.id,
        EvalCaseCsvImport(csv_text="query,name\na,b\nc,d\n"),
    )

    assert out.created == 2
    assert [item.sort_index for item in out.items] == [5, 6]
    for call in env.db.add.call_args_list:
        assert call.args[0].tenant_id == OTHER_TENANT


@pytest.mark.asyncio
async def test_import_cases_csv_starts_at_zero_when_empty(env) -> None:
    ds = make_dataset()
    env.db.get = AsyncMock(return_value=ds)
    env.db.scalar = AsyncMock(return_value=None)

    out = await env.service.import_cases_csv(ds.id, EvalCaseCsvImport(csv_text="query\nq1\n"))

    assert [item.sort_index for item in out.items] == [0]


@pytest.mark.asyncio
async def test_promote_passes_dataset_tenant(env, monkeypatch) -> None:
    ds = make_dataset(tenant_id=OTHER_TENANT)
    env.service = EvalService(env.db, make_ctx(is_superuser=True))
    env.db.get = AsyncMock(return_value=ds)
    promote = AsyncMock(return_value=make_case(dataset_id=ds.id))
    monkeypatch.setattr(mod, "promote_case_from_call", promote)

    body = EvalCasePromoteFromCallCreate(agent_id=uuid4(), call_id=uuid4(), name="n")
    await env.service.promote_case_from_call_record(ds.id, body)

    assert promote.await_args.kwargs["tenant_id"] == OTHER_TENANT
    assert promote.await_args.kwargs["dataset_id"] == ds.id


# ── 创建 run ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_run_requires_cases(env) -> None:
    ds, agent = make_dataset(), make_agent()
    env.db.get = AsyncMock(side_effect=lambda model, pk: ds if model.__name__ == "EvalDataset" else agent)
    env.db.scalar = AsyncMock(return_value=0)

    with pytest.raises(BadRequestError, match="没有用例"):
        await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id))


@pytest.mark.asyncio
async def test_create_run_rejects_missing_agent(env) -> None:
    ds = make_dataset()
    env.db.get = AsyncMock(side_effect=[ds, None])

    with pytest.raises(NotFoundError, match="智能体"):
        await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=uuid4()))


@pytest.mark.asyncio
async def test_create_run_rejects_deleted_agent(env) -> None:
    ds = make_dataset()
    env.db.get = AsyncMock(side_effect=[ds, make_agent(deleted_at=NOW)])

    with pytest.raises(NotFoundError, match="智能体"):
        await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=uuid4()))


@pytest.mark.asyncio
async def test_create_run_rejects_agent_from_other_tenant(env) -> None:
    ds = make_dataset(tenant_id=TENANT)
    agent = make_agent(tenant_id=OTHER_TENANT)
    env.db.get = AsyncMock(side_effect=[ds, agent])
    env.service = EvalService(env.db, make_ctx(is_superuser=True))

    # 超管能「访问」该智能体，但数据集与智能体不同租户时批跑注定失败
    with pytest.raises(BadRequestError, match="同一租户"):
        await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id))


@pytest.mark.asyncio
async def test_create_run_creates_items_for_every_case(env) -> None:
    ds, agent = make_dataset(), make_agent()
    cases = [make_case(dataset_id=ds.id, sort_index=0), make_case(dataset_id=ds.id, sort_index=1)]
    env.db.get = AsyncMock(side_effect=lambda model, pk: ds if model.__name__ == "EvalDataset" else agent)
    env.db.scalar = AsyncMock(return_value=2)
    env.db.execute = AsyncMock(return_value=_Rows(cases))

    out = await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id))

    assert out.status == EvalRunStatus.PENDING.value
    assert out.summary == {}
    added = [call.args[0] for call in env.db.add.call_args_list]
    items = [row for row in added if type(row).__name__ == "EvalRunItem"]
    run = next(row for row in added if type(row).__name__ == "EvalRun")
    assert len(items) == 2
    assert {item.case_id for item in items} == {c.id for c in cases}
    assert all(item.tenant_id == ds.tenant_id for item in items)
    assert run.tenant_id == ds.tenant_id


@pytest.mark.asyncio
async def test_create_run_inherits_dataset_tenant_for_superuser(env) -> None:
    ds = make_dataset(tenant_id=OTHER_TENANT)
    agent = make_agent(tenant_id=OTHER_TENANT)
    env.service = EvalService(env.db, make_ctx(is_superuser=True))
    env.db.get = AsyncMock(side_effect=lambda model, pk: ds if model.__name__ == "EvalDataset" else agent)
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Rows([make_case(dataset_id=ds.id)]))

    out = await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id))

    assert out.tenant_id == OTHER_TENANT


@pytest.mark.asyncio
async def test_create_run_stores_judge_model(env) -> None:
    ds, agent = make_dataset(), make_agent()
    judge = SimpleNamespace(id=uuid4(), tenant_id=TENANT, deleted_at=None)
    env.db.get = AsyncMock(side_effect=lambda model, pk: {"EvalDataset": ds, "Agent": agent, "ModelConfig": judge}[model.__name__])
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Rows([make_case(dataset_id=ds.id)]))

    out = await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id, scoring_mode="llm_judge", judge_model_config_id=judge.id))

    assert out.options["judge_model_config_id"] == str(judge.id)
    assert out.scoring_mode == "llm_judge"


@pytest.mark.asyncio
async def test_create_run_allows_builtin_judge_model(env) -> None:
    ds, agent = make_dataset(), make_agent()
    judge = SimpleNamespace(id=uuid4(), tenant_id=None, deleted_at=None)
    env.db.get = AsyncMock(side_effect=lambda model, pk: {"EvalDataset": ds, "Agent": agent, "ModelConfig": judge}[model.__name__])
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Rows([make_case(dataset_id=ds.id)]))

    out = await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id, judge_model_config_id=judge.id))

    assert out.options["judge_model_config_id"] == str(judge.id)


@pytest.mark.asyncio
async def test_create_run_rejects_missing_judge(env) -> None:
    ds, agent = make_dataset(), make_agent()
    env.db.get = AsyncMock(side_effect=[ds, agent, None])
    env.db.scalar = AsyncMock(return_value=1)

    with pytest.raises(NotFoundError, match="Judge"):
        await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id, judge_model_config_id=uuid4()))


@pytest.mark.asyncio
async def test_create_run_rejects_judge_of_other_tenant(env) -> None:
    ds, agent = make_dataset(), make_agent()
    judge = SimpleNamespace(id=uuid4(), tenant_id=OTHER_TENANT, deleted_at=None)
    env.service = EvalService(env.db, make_ctx(is_superuser=True))
    env.db.get = AsyncMock(side_effect=lambda model, pk: {"EvalDataset": ds, "Agent": agent, "ModelConfig": judge}[model.__name__])
    env.db.scalar = AsyncMock(return_value=1)

    with pytest.raises(NotFoundError, match="Judge"):
        await env.service.create_run(EvalRunCreate(dataset_id=ds.id, agent_id=agent.id, judge_model_config_id=judge.id))


# ── run 启动与查询 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_start_run_commits_before_dispatch(env) -> None:
    run = make_run()
    env.db.get = AsyncMock(return_value=run)
    order: list[str] = []

    env.db.commit = AsyncMock(side_effect=lambda: order.append("commit"))

    async def _dispatch(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        order.append("dispatch")

    with patch.object(mod, "dispatch_task", side_effect=_dispatch):
        out = await env.service.start_run(run.id)

    # 任务行必须先落库，否则 worker 可能查不到 run
    assert order[:2] == ["commit", "dispatch"]
    assert out.id == run.id


@pytest.mark.asyncio
async def test_start_run_allows_failed_retry(env) -> None:
    run = make_run(status=EvalRunStatus.FAILED.value, error_message="上次失败")
    env.db.get = AsyncMock(return_value=run)

    with patch.object(mod, "dispatch_task", new_callable=AsyncMock):
        out = await env.service.start_run(run.id)

    assert out.status == EvalRunStatus.PENDING.value
    assert out.error_message is None


@pytest.mark.asyncio
async def test_start_run_rejects_running(env) -> None:
    run = make_run(status=EvalRunStatus.RUNNING.value)
    env.db.get = AsyncMock(return_value=run)

    with pytest.raises(BadRequestError, match="不可启动"):
        await env.service.start_run(run.id)


@pytest.mark.asyncio
async def test_start_run_rejects_success(env) -> None:
    run = make_run(status=EvalRunStatus.SUCCESS.value)
    env.db.get = AsyncMock(return_value=run)

    with pytest.raises(BadRequestError, match="不可启动"):
        await env.service.start_run(run.id)


@pytest.mark.asyncio
async def test_get_run_missing_raises(env) -> None:
    env.db.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError, match="评测运行"):
        await env.service.get_run(uuid4())


@pytest.mark.asyncio
async def test_get_run_blocks_cross_tenant(env) -> None:
    env.db.get = AsyncMock(return_value=make_run(tenant_id=OTHER_TENANT))
    with pytest.raises(ForbiddenError):
        await env.service.get_run(uuid4())


@pytest.mark.asyncio
async def test_list_runs_optional_dataset_filter(env) -> None:
    ds_id = uuid4()
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Rows([make_run(dataset_id=ds_id)]))

    page = await env.service.list_runs(PageParams(page=1, size=10), dataset_id=ds_id)

    assert page.total == 1
    assert "eval_runs.dataset_id" in str(env.db.scalar.await_args.args[0])


@pytest.mark.asyncio
async def test_list_runs_without_dataset_filter(env) -> None:
    env.db.scalar = AsyncMock(return_value=0)
    env.db.execute = AsyncMock(return_value=_Rows([]))

    await env.service.list_runs(PageParams(page=1, size=10))

    assert "eval_runs.dataset_id" not in str(env.db.scalar.await_args.args[0])


@pytest.mark.asyncio
async def test_list_run_items_checks_run_ownership(env) -> None:
    run = make_run()
    item = SimpleNamespace(
        id=uuid4(),
        run_id=run.id,
        case_id=uuid4(),
        status="success",
        answer_preview="答",
        score=1.0,
        passed=True,
        latency_ms=10,
        call_id=None,
        trace_id=None,
        error_message=None,
        score_detail={},
        created_at=NOW,
    )
    env.db.get = AsyncMock(return_value=run)
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Rows([item]))

    page = await env.service.list_run_items(run.id, PageParams(page=1, size=10))

    assert page.items[0].score == 1.0


@pytest.mark.asyncio
async def test_list_run_items_rejects_foreign_run(env) -> None:
    env.db.get = AsyncMock(return_value=make_run(tenant_id=OTHER_TENANT))

    with pytest.raises(ForbiddenError):
        await env.service.list_run_items(uuid4(), PageParams(page=1, size=10))
