"""评测视图（``eval/views/eval_api.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.eval.schemas.eval import (
    EvalCaseCreate,
    EvalCaseCsvImport,
    EvalCasePromoteFromCallCreate,
    EvalCaseUpdate,
    EvalDatasetCreate,
    EvalDatasetUpdate,
    EvalRunCreate,
)
from miles_portal.tenant.eval.views import eval_api as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


def _page(items=None):
    rows = items if items is not None else ["x"]
    return PageResult(items=rows, total=len(rows), page=2, size=5)


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        list_datasets=AsyncMock(return_value=_page(["d"])),
        create_dataset=AsyncMock(return_value="dataset-created"),
        get_dataset=AsyncMock(return_value="dataset"),
        update_dataset=AsyncMock(return_value="dataset-updated"),
        delete_dataset=AsyncMock(),
        list_cases=AsyncMock(return_value=_page(["c"])),
        create_case=AsyncMock(return_value="case-created"),
        promote_case_from_call_record=AsyncMock(return_value="case-promoted"),
        import_cases_csv=AsyncMock(return_value={"created": 2}),
        update_case=AsyncMock(return_value="case-updated"),
        delete_case=AsyncMock(),
        list_runs=AsyncMock(return_value=_page(["r"])),
        create_run=AsyncMock(return_value="run-created"),
        get_run=AsyncMock(return_value="run"),
        start_run=AsyncMock(return_value="run-started"),
        list_run_items=AsyncMock(return_value=_page(["i"])),
    )
    monkeypatch.setattr(views, "EvalService", lambda db, ctx: fake)
    return fake


@pytest.mark.asyncio
async def test_dataset_routes(svc):
    dataset_id = uuid4()
    body = EvalDatasetCreate(name="ds")

    assert (await views.list_datasets(params=PAGE, ctx=CTX, db=DB)).data.total == 1
    svc.list_datasets.assert_awaited_once_with(PAGE)

    assert (await views.create_dataset(body, ctx=CTX, db=DB)).data == "dataset-created"
    svc.create_dataset.assert_awaited_once_with(body)

    assert (await views.get_dataset(dataset_id, ctx=CTX, db=DB)).data == "dataset"
    svc.get_dataset.assert_awaited_once_with(dataset_id)

    upd = EvalDatasetUpdate(name="ds2")
    assert (await views.update_dataset(dataset_id, upd, ctx=CTX, db=DB)).data == "dataset-updated"
    svc.update_dataset.assert_awaited_once_with(dataset_id, upd)

    resp = await views.delete_dataset(dataset_id, ctx=CTX, db=DB)
    svc.delete_dataset.assert_awaited_once_with(dataset_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_case_routes(svc):
    dataset_id, case_id = uuid4(), uuid4()

    assert (await views.list_cases(dataset_id, params=PAGE, ctx=CTX, db=DB)).data.page == 2
    svc.list_cases.assert_awaited_once_with(dataset_id, PAGE)

    create = EvalCaseCreate(query="q")
    await views.create_case(dataset_id, create, ctx=CTX, db=DB)
    svc.create_case.assert_awaited_once_with(dataset_id, create)

    promote = EvalCasePromoteFromCallCreate(agent_id=uuid4(), call_id=uuid4())
    assert (await views.promote_case_from_call_record(dataset_id, promote, ctx=CTX, db=DB)).data == "case-promoted"
    svc.promote_case_from_call_record.assert_awaited_once_with(dataset_id, promote)

    csv_body = EvalCaseCsvImport(csv_text="query\na")
    assert (await views.import_cases_csv(dataset_id, csv_body, ctx=CTX, db=DB)).data == {"created": 2}
    svc.import_cases_csv.assert_awaited_once_with(dataset_id, csv_body)

    upd = EvalCaseUpdate(query="q2")
    await views.update_case(dataset_id, case_id, upd, ctx=CTX, db=DB)
    svc.update_case.assert_awaited_once_with(dataset_id, case_id, upd)

    resp = await views.delete_case(dataset_id, case_id, ctx=CTX, db=DB)
    svc.delete_case.assert_awaited_once_with(dataset_id, case_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_run_routes(svc):
    run_id = uuid4()
    dataset_id = uuid4()

    assert (await views.list_runs(params=PAGE, dataset_id=dataset_id, ctx=CTX, db=DB)).data.items == ["r"]
    svc.list_runs.assert_awaited_once_with(PAGE, dataset_id=dataset_id)

    create = EvalRunCreate(dataset_id=dataset_id, agent_id=uuid4())
    await views.create_run(create, ctx=CTX, db=DB)
    svc.create_run.assert_awaited_once_with(create)

    assert (await views.get_run(run_id, ctx=CTX, db=DB)).data == "run"
    svc.get_run.assert_awaited_once_with(run_id)

    assert (await views.start_run(run_id, ctx=CTX, db=DB)).data == "run-started"
    svc.start_run.assert_awaited_once_with(run_id)

    assert (await views.list_run_items(run_id, params=PAGE, ctx=CTX, db=DB)).data.total == 1
    svc.list_run_items.assert_awaited_once_with(run_id, PAGE)
