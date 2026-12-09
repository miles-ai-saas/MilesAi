"""评测批跑：状态机、幂等抢占、逐条打分与汇总。

批跑是最容易「静默错」的一段：worker 抢不到状态会空跑、chat 失败会被吞掉、
打分失败记成成功、汇总口径写错会让 UI 显示「全部通过」。这里逐条锁定。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_core.models.eval import EvalRunStatus
from miles_portal.tenant.eval.services import run_batch as mod

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Many:
    def __init__(self, rows: list) -> None:
        self._rows = list(rows)

    def scalars(self) -> _Many:
        return self

    def all(self) -> list:
        return list(self._rows)

    def scalar_one_or_none(self):
        raise AssertionError("期望多行结果")

    def all_rows(self) -> list:
        return list(self._rows)


class _One:
    def __init__(self, row) -> None:  # noqa: ANN001
        self._row = row

    def scalar_one_or_none(self):
        return self._row

    def scalars(self) -> _One:
        return self

    def all(self) -> list:
        return [] if self._row is None else [self._row]


class _UpdateResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _Db:
    """按语句类型分派的最小 AsyncSession 替身。"""

    def __init__(
        self,
        *,
        run,  # noqa: ANN001
        agent=None,  # noqa: ANN001
        user=None,  # noqa: ANN001
        items: list | None = None,
        cases: dict | None = None,
        call=None,  # noqa: ANN001
        rowcount: int = 1,
        final_run="unchanged",  # noqa: ANN001
    ) -> None:
        self.run = run
        self.agent = agent
        self.user = user
        self.items = items if items is not None else []
        self.cases = cases or {}
        self.call = call
        self.rowcount = rowcount
        self.final_run = final_run
        self.commits = 0
        self._run_reads = 0

    async def get(self, model, pk):  # noqa: ANN001, ANN201
        name = model.__name__
        if name == "EvalRun":
            self._run_reads += 1
            if self._run_reads > 1 and self.final_run != "unchanged":
                return self.final_run
            return self.run
        if name == "Agent":
            return self.agent
        if name == "User":
            return self.user
        if name == "EvalCase":
            return self.cases.get(pk)
        if name == "ModelConfig":
            return getattr(self, "judge_cfg", None)
        return None

    async def execute(self, stmt):  # noqa: ANN001, ANN201
        if getattr(stmt, "is_update", False):
            return _UpdateResult(self.rowcount)
        entity = stmt.column_descriptions[0].get("entity")
        name = getattr(entity, "__name__", "")
        if name == "Agent":
            return _One(self.agent)
        if name == "EvalRunItem":
            return _Many(self.items)
        if name == "AgentChatCall":
            return _One(self.call)
        return _Many([])

    async def commit(self) -> None:
        self.commits += 1


def make_run(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "dataset_id": uuid4(),
        "agent_id": uuid4(),
        "status": EvalRunStatus.PENDING.value,
        "scoring_mode": "auto",
        "options": {},
        "created_by": uuid4(),
        "started_at": None,
        "finished_at": None,
        "error_message": None,
        "summary": {},
        "created_at": NOW,
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_item(**kw) -> SimpleNamespace:
    defaults = {
        "id": uuid4(),
        "run_id": uuid4(),
        "case_id": uuid4(),
        "status": "pending",
        "answer_preview": "",
        "score": None,
        "passed": None,
        "latency_ms": 0,
        "call_id": None,
        "trace_id": None,
        "error_message": None,
        "score_detail": {},
    }
    return SimpleNamespace(**{**defaults, **kw})


def make_case(**kw) -> SimpleNamespace:
    defaults = {"id": uuid4(), "query": "问题", "expected": {"contains": "答"}}
    return SimpleNamespace(**{**defaults, **kw})


@pytest.fixture
def env(monkeypatch):
    db_holder: dict[str, _Db] = {}
    chat = AsyncMock(return_value=SimpleNamespace(answer="答"))
    score = AsyncMock(return_value=(1.0, True, {"method": "contains"}))

    class _SessionCtx:
        async def __aenter__(self):
            return db_holder["db"]

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: _SessionCtx())
    monkeypatch.setattr(mod, "AgentService", lambda db, ctx: SimpleNamespace(chat=chat))
    monkeypatch.setattr(mod, "score_case", score)
    monkeypatch.setattr(mod, "get_trace_id", lambda: "trace-fallback")
    monkeypatch.setattr(mod, "resolve_model_for_invoke", AsyncMock(return_value="agent-model"))

    def _install(db: _Db) -> _Db:
        db_holder["db"] = db
        return db

    return SimpleNamespace(install=_install, chat=chat, score=score, monkeypatch=monkeypatch)


# ── 抢占与前置校验 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_run_is_noop(env) -> None:
    db = env.install(_Db(run=None))

    await mod.run_eval_batch_async(uuid4())

    assert db.commits == 0


@pytest.mark.asyncio
async def test_missing_created_by_fails_run(env) -> None:
    run = make_run(created_by=None)
    env.install(_Db(run=run))

    await mod.run_eval_batch_async(run.id)

    assert run.status == EvalRunStatus.FAILED.value
    assert "created_by" in run.error_message
    env.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_claim_failure_skips_batch(env) -> None:
    run = make_run()
    env.install(_Db(run=run, items=[make_item()], rowcount=0))

    await mod.run_eval_batch_async(run.id)

    # 另一个 worker 已抢占：不能再跑一遍（否则重复 chat + 重复计费）
    env.chat.assert_not_awaited()
    assert run.status == EvalRunStatus.PENDING.value


@pytest.mark.asyncio
async def test_claim_only_accepts_pending_or_failed(env) -> None:
    """抢占语句必须带状态条件，避免把已成功的 run 再跑一遍。"""
    run = make_run()
    captured: list = []
    db = env.install(_Db(run=run, rowcount=0))

    original = db.execute

    async def _execute(stmt):  # noqa: ANN001, ANN202
        captured.append(stmt)
        return await original(stmt)

    db.execute = _execute  # type: ignore[method-assign]

    await mod.run_eval_batch_async(run.id)

    update_stmt = next(s for s in captured if getattr(s, "is_update", False))
    # in_ 的右侧是列表参数，故整体比对集合
    assert [EvalRunStatus.PENDING.value, EvalRunStatus.FAILED.value] in update_stmt.compile().params.values()


@pytest.mark.asyncio
async def test_missing_agent_fails_run(env) -> None:
    run = make_run()
    db = env.install(_Db(run=run, agent=None))

    await mod.run_eval_batch_async(run.id)

    assert run.status == EvalRunStatus.FAILED.value
    assert run.error_message == "智能体不存在或已删除"
    env.chat.assert_not_awaited()
    assert db.commits >= 1


@pytest.mark.asyncio
async def test_deleted_agent_fails_run(env) -> None:
    run = make_run()
    agent = SimpleNamespace(id=run.agent_id, deleted_at=NOW, model_config=None)
    env.install(_Db(run=run, agent=agent))

    await mod.run_eval_batch_async(run.id)

    assert run.status == EvalRunStatus.FAILED.value


# ── 正常批跑 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_happy_path_scores_and_summarizes(env) -> None:
    run = make_run()
    case1, case2 = make_case(), make_case(query="问题2")
    item1, item2 = make_item(run_id=run.id, case_id=case1.id), make_item(run_id=run.id, case_id=case2.id)
    env.score.side_effect = [(1.0, True, {"method": "contains"}), (0.0, False, {"method": "contains"})]
    db = env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[item1, item2], cases={case1.id: case1, case2.id: case2}))

    await mod.run_eval_batch_async(run.id)

    assert run.status == EvalRunStatus.SUCCESS.value
    assert run.summary == {"total": 2, "passed": 1, "failed": 1, "errored": 0, "unscored": 0}
    assert run.finished_at is not None
    assert run.error_message is None
    assert [i.status for i in (item1, item2)] == ["success", "success"]
    assert item1.latency_ms >= 0
    assert db.commits >= 2


@pytest.mark.asyncio
async def test_chat_uses_per_case_conversation(env) -> None:
    run = make_run()
    case = make_case()
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[make_item(case_id=case.id)], cases={case.id: case}))

    await mod.run_eval_batch_async(run.id)

    req = env.chat.await_args.args[1]
    assert req.query == case.query
    assert req.conversation_id == f"eval:{run.id}:{case.id}"


@pytest.mark.asyncio
async def test_answer_preview_is_truncated(env) -> None:
    run = make_run()
    case = make_case()
    item = make_item(case_id=case.id)
    env.chat.return_value = SimpleNamespace(answer="x" * 800)
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[item], cases={case.id: case}))

    await mod.run_eval_batch_async(run.id)

    assert len(item.answer_preview) == 500
    assert env.score.await_args.kwargs["answer"] == "x" * 800


@pytest.mark.asyncio
async def test_answer_none_becomes_empty_string(env) -> None:
    run = make_run()
    case = make_case()
    item = make_item(case_id=case.id)
    env.chat.return_value = SimpleNamespace(answer=None)
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[item], cases={case.id: case}))

    await mod.run_eval_batch_async(run.id)

    assert env.score.await_args.kwargs["answer"] == ""
    assert item.answer_preview == ""


@pytest.mark.asyncio
async def test_call_record_overrides_trace_and_latency(env) -> None:
    run = make_run()
    case = make_case()
    item = make_item(case_id=case.id)
    call = SimpleNamespace(id=uuid4(), trace_id="trace-call", latency_ms=88)
    env.install(
        _Db(
            run=run,
            agent=SimpleNamespace(deleted_at=None, model_config=None),
            items=[item],
            cases={case.id: case},
            call=call,
        )
    )

    await mod.run_eval_batch_async(run.id)

    assert item.call_id == call.id
    assert item.trace_id == "trace-call"
    assert item.latency_ms == 88


@pytest.mark.asyncio
async def test_call_without_trace_keeps_fallback(env) -> None:
    run = make_run()
    case = make_case()
    item = make_item(case_id=case.id)
    call = SimpleNamespace(id=uuid4(), trace_id=None, latency_ms=None)
    env.install(
        _Db(
            run=run,
            agent=SimpleNamespace(deleted_at=None, model_config=None),
            items=[item],
            cases={case.id: case},
            call=call,
        )
    )

    await mod.run_eval_batch_async(run.id)

    assert item.trace_id == "trace-fallback"
    assert item.latency_ms >= 0


@pytest.mark.asyncio
async def test_unscored_result_counts_as_unscored(env) -> None:
    run = make_run()
    case = make_case(expected=None)
    item = make_item(case_id=case.id)
    env.score.return_value = (None, None, {"method": "none"})
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[item], cases={case.id: case}))

    await mod.run_eval_batch_async(run.id)

    assert run.summary["unscored"] == 1
    assert run.summary["passed"] == 0
    assert run.status == EvalRunStatus.SUCCESS.value
    assert item.status == "success"


# ── 失败路径 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_case_marks_item_error(env) -> None:
    run = make_run()
    item = make_item(case_id=uuid4())
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[item], cases={}))

    await mod.run_eval_batch_async(run.id)

    assert item.status == "error"
    assert item.error_message == "用例不存在"
    assert run.status == EvalRunStatus.FAILED.value
    assert run.summary == {"total": 1, "passed": 0, "failed": 0, "errored": 1, "unscored": 0}
    assert run.error_message == "1/1 条用例执行失败"
    env.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_exception_marks_item_error_and_truncates(env) -> None:
    run = make_run()
    case = make_case()
    item = make_item(case_id=case.id)
    env.chat.side_effect = RuntimeError("x" * 5000)
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[item], cases={case.id: case}))

    await mod.run_eval_batch_async(run.id)

    assert item.status == "error"
    assert len(item.error_message) == 2000
    assert item.score_detail == {"method": "error"}
    assert run.status == EvalRunStatus.FAILED.value


@pytest.mark.asyncio
async def test_partial_failure_records_ratio(env) -> None:
    run = make_run()
    ok_case, bad_case = make_case(), make_case()
    ok_item, bad_item = make_item(case_id=ok_case.id), make_item(case_id=bad_case.id)
    env.score.side_effect = [(1.0, True, {}), RuntimeError("打分炸了")]
    env.install(
        _Db(
            run=run,
            agent=SimpleNamespace(deleted_at=None, model_config=None),
            items=[ok_item, bad_item],
            cases={ok_case.id: ok_case, bad_case.id: bad_case},
        )
    )

    await mod.run_eval_batch_async(run.id)

    assert run.status == EvalRunStatus.FAILED.value
    assert run.error_message == "1/2 条用例执行失败"
    assert run.summary == {"total": 2, "passed": 1, "failed": 0, "errored": 1, "unscored": 0}


@pytest.mark.asyncio
async def test_run_vanishes_mid_batch(env) -> None:
    run = make_run()
    vanished = None
    db = env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[], final_run=vanished))

    await mod.run_eval_batch_async(run.id)

    # 不能因为二次读取为空就抛异常，任务应安静结束
    assert db.commits >= 1


# ── judge 模型解析 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_judge_model_resolved_from_options(env) -> None:
    judge_id = uuid4()
    run = make_run(scoring_mode="llm_judge", options={"judge_model_config_id": str(judge_id)})
    case = make_case()
    db = env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[make_item(case_id=case.id)], cases={case.id: case}))
    db.judge_cfg = SimpleNamespace(id=judge_id, deleted_at=None)

    resolved = AsyncMock(return_value="judge-model")
    env.monkeypatch.setattr("miles_portal.tenant.models.services.model_resolve.resolve_model_by_id", resolved)

    await mod.run_eval_batch_async(run.id)

    resolved.assert_awaited_once_with(db, judge_id, run.tenant_id)
    assert env.score.await_args.kwargs["model"] == "judge-model"


@pytest.mark.asyncio
async def test_judge_model_falls_back_to_agent_model(env) -> None:
    model_config = SimpleNamespace(id=uuid4())
    run = make_run(scoring_mode="llm_judge")
    case = make_case()
    env.install(
        _Db(
            run=run,
            agent=SimpleNamespace(deleted_at=None, model_config=model_config),
            items=[make_item(case_id=case.id)],
            cases={case.id: case},
        )
    )

    await mod.run_eval_batch_async(run.id)

    assert env.score.await_args.kwargs["model"] == "agent-model"


@pytest.mark.asyncio
async def test_judge_resolution_error_is_swallowed(env) -> None:
    run = make_run(scoring_mode="auto", options={"judge_model_config_id": str(uuid4())})
    case = make_case()
    db = env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[make_item(case_id=case.id)], cases={case.id: case}))
    db.judge_cfg = SimpleNamespace(id=uuid4(), deleted_at=None)
    env.monkeypatch.setattr(
        "miles_portal.tenant.models.services.model_resolve.resolve_model_by_id",
        AsyncMock(side_effect=RuntimeError("模型不可用")),
    )

    await mod.run_eval_batch_async(run.id)

    # 解析失败不应让整批直接崩，降级为无模型打分
    assert env.score.await_args.kwargs["model"] is None
    assert run.status == EvalRunStatus.SUCCESS.value


@pytest.mark.asyncio
async def test_rules_mode_skips_judge_resolution(env) -> None:
    run = make_run(scoring_mode="rules")
    case = make_case()
    db = env.install(
        _Db(
            run=run, agent=SimpleNamespace(deleted_at=None, model_config=SimpleNamespace(id=uuid4())), items=[make_item(case_id=case.id)], cases={case.id: case}
        )
    )

    await mod.run_eval_batch_async(run.id)

    mod.resolve_model_for_invoke.assert_not_awaited()  # type: ignore[attr-defined]
    assert db.commits >= 1


@pytest.mark.asyncio
async def test_options_not_dict_is_tolerated(env) -> None:
    run = make_run(scoring_mode="auto", options=["bad"])  # type: ignore[arg-type]
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[]))

    await mod.run_eval_batch_async(run.id)

    assert run.status == EvalRunStatus.SUCCESS.value


@pytest.mark.asyncio
async def test_missing_user_falls_back_to_eval_username(env) -> None:
    run = make_run()
    case = make_case()
    captured_ctx: list = []

    def _svc(db, ctx):  # noqa: ANN001, ANN202
        captured_ctx.append(ctx)
        return SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(answer="答")))

    env.monkeypatch.setattr(mod, "AgentService", _svc)
    env.install(_Db(run=run, agent=SimpleNamespace(deleted_at=None, model_config=None), items=[make_item(case_id=case.id)], cases={case.id: case}))

    await mod.run_eval_batch_async(run.id)

    assert captured_ctx[0].username == "eval"
    assert captured_ctx[0].tenant_id == run.tenant_id
    assert captured_ctx[0].user_id == run.created_by
