"""技能包运行时（``skills/runtime.py``）与布局路径解析（``skill_layout.py``）。

修复回归：
1. 工具入参 ``max_chars`` / ``timeout_sec`` / ``max_memory_mb`` 直接 ``int(...)``：
   LLM 传非数字字符串时 ValueError 直接冒成 500，应 400。
2. ``_resolve_under_skill_root`` 用 ``str(target).startswith(str(base))`` 判越界，
   与 storage 的路径前缀遍历同源：技能包内符号链接指向同级 ``demo-secret`` 目录时
   文本仍以 ``/…/demo`` 开头，可跨技能读文件。
3. ``skill_run_script`` 的 ``.sh`` 判定大小写敏感且发生在读取文件之后。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_core.tenant import TenantContext
from miles_portal.tenant.skills import runtime as runtime_mod
from miles_portal.tenant.skills import skill_layout as layout_mod
from miles_portal.tenant.skills.runtime import (
    _int_param,
    bound_skill_slugs,
    resolve_bound_skill,
    resolve_skill_for_tool,
    skill_read_reference,
    skill_run_script,
)

TENANT = uuid4()


def _ctx(*, is_superuser=False, tenant_id=TENANT):
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def _skill(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "slug": "demo-skill",
        "name": "Demo",
        "is_active": True,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _Result:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _DB:
    def __init__(self, *, get_row=None, scalar_value=None, execute_rows=None):
        self.get_row = get_row
        self.scalar_value = scalar_value
        self.execute_rows = list(execute_rows or [])
        self.get_calls = []
        self.scalar_calls = []
        self.execute_calls = []

    async def get(self, model, sid):
        self.get_calls.append((model, sid))
        return self.get_row

    async def scalar(self, stmt):
        self.scalar_calls.append(stmt)
        return self.scalar_value

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _Result(self.execute_rows.pop(0) if self.execute_rows else [])


# ------------------------------------------------------------------ _int_param


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 100), ("", 100), (50, 50), ("200", 50), (-5, 10), (999, 50), ("20", 20), (30, 30)],
)
def test_int_param_defaults_and_clamps(raw, expected):
    assert _int_param({"k": raw}, "k", 100, minimum=10, maximum=50) == expected


@pytest.mark.parametrize("raw", ["abc", "1.5", {"x": 1}, [1], True, False])
def test_int_param_rejects_non_integer(raw):
    with pytest.raises(BadRequestError, match="必须为整数"):
        _int_param({"k": raw}, "k", 100, minimum=10, maximum=50)


# ------------------------------------------------------------ resolve_bound_skill


@pytest.mark.asyncio
async def test_resolve_requires_some_identifier():
    with pytest.raises(BadRequestError, match="未指定技能包"):
        await resolve_bound_skill(_DB(), _ctx())


@pytest.mark.asyncio
async def test_resolve_rejects_invalid_uuid():
    with pytest.raises(BadRequestError, match="skill_package_id 无效"):
        await resolve_bound_skill(_DB(), _ctx(), skill_package_id="not-a-uuid")


@pytest.mark.asyncio
async def test_resolve_by_id_returns_active_tenant_skill():
    row = _skill()
    db = _DB(get_row=row)

    out = await resolve_bound_skill(db, _ctx(), skill_package_id=row.id)

    assert out is row
    assert db.scalar_calls == []


@pytest.mark.asyncio
async def test_resolve_by_id_blocks_foreign_tenant_for_non_superuser():
    row = _skill(tenant_id=uuid4())
    db = _DB(get_row=row)

    with pytest.raises(ForbiddenError, match="无权访问"):
        await resolve_bound_skill(db, _ctx(), skill_package_id=row.id)


@pytest.mark.asyncio
async def test_resolve_by_id_superuser_may_access_foreign():
    row = _skill(tenant_id=uuid4())
    db = _DB(get_row=row)

    assert await resolve_bound_skill(db, _ctx(is_superuser=True), skill_package_id=row.id) is row


@pytest.mark.asyncio
async def test_resolve_falls_back_to_slug_when_id_missing():
    row = _skill(slug="demo")
    db = _DB(get_row=None, scalar_value=row)

    out = await resolve_bound_skill(db, _ctx(), skill_package_id=uuid4(), skill_slug="demo")

    assert out is row
    assert len(db.scalar_calls) == 1
    sql = str(db.scalar_calls[0])
    assert "skill_packages.tenant_id =" in sql and "skill_packages.slug =" in sql


@pytest.mark.asyncio
async def test_resolve_by_slug_only():
    row = _skill()
    db = _DB(scalar_value=row)

    assert await resolve_bound_skill(db, _ctx(), skill_slug="demo-skill") is row


@pytest.mark.asyncio
async def test_resolve_tenant_isolation_with_foreign_id_and_slug():
    """传了其他租户的 ID 且 slug 缺失匹配：落空后返回 NotFound，不泄露存在。"""
    db = _DB(get_row=None, scalar_value=None)

    with pytest.raises(NotFoundError, match="不存在或已停用"):
        await resolve_bound_skill(db, _ctx(), skill_package_id=uuid4(), skill_slug="x")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        SimpleNamespace(id=uuid4(), tenant_id=TENANT, slug="s", is_active=False, deleted_at=None),
        SimpleNamespace(id=uuid4(), tenant_id=TENANT, slug="s", is_active=True, deleted_at=object()),
    ],
)
async def test_resolve_inactive_or_deleted_rejected(row):
    db = _DB(get_row=row)

    with pytest.raises(NotFoundError, match="不存在或已停用"):
        await resolve_bound_skill(db, _ctx(), skill_package_id=row.id)


# -------------------------------------------------------------- bound_skill_slugs


@pytest.mark.asyncio
async def test_bound_skill_slugs_skips_junk_and_returns_slugs():
    good = uuid4()
    db = _DB(execute_rows=[["a", "b"]])

    out = await bound_skill_slugs(db, _ctx(), ["junk", None, str(good), 123])

    assert out == ["a", "b"]
    stmt = db.execute_calls[0]
    sql = str(stmt)
    assert "skill_packages.is_active IS true" in sql
    assert "deleted_at IS NULL" in sql
    params = set()
    for value in stmt.compile().params.values():
        if isinstance(value, (list, tuple, set)):
            params.update(value)
        else:
            params.add(value)
    assert good in params


@pytest.mark.asyncio
async def test_bound_skill_slugs_all_invalid_returns_empty_without_query():
    db = _DB()

    assert await bound_skill_slugs(db, _ctx(), ["x", None]) == []
    assert db.execute_calls == []


@pytest.mark.asyncio
async def test_bound_skill_slugs_empty_input():
    assert await bound_skill_slugs(_DB(), _ctx(), []) == []


# ----------------------------------------------------------- resolve_skill_for_tool


@pytest.mark.asyncio
async def test_resolve_skill_for_tool_explicit_id_wins(monkeypatch):
    row = _skill()
    calls = []

    async def _resolve(db, ctx, *, skill_package_id=None, skill_slug=None):
        calls.append((skill_package_id, skill_slug))
        return row

    monkeypatch.setattr(runtime_mod, "resolve_bound_skill", _resolve)

    out = await resolve_skill_for_tool(
        object(),
        _ctx(),
        params={"skill_package_id": "id-1", "skill_slug": "slug-1"},
        bound_skill_ids=[uuid4()],
    )

    assert out is row and calls == [("id-1", None)]


@pytest.mark.asyncio
async def test_resolve_skill_for_tool_explicit_slug_stripped(monkeypatch):
    row = _skill()
    calls = []

    async def _resolve(db, ctx, *, skill_package_id=None, skill_slug=None):
        calls.append((skill_package_id, skill_slug))
        return row

    monkeypatch.setattr(runtime_mod, "resolve_bound_skill", _resolve)

    await resolve_skill_for_tool(object(), _ctx(), params={"skill_slug": "  my-slug  "}, bound_skill_ids=[])

    assert calls == [(None, "my-slug")]


@pytest.mark.asyncio
async def test_resolve_skill_for_tool_requires_binding():
    with pytest.raises(BadRequestError, match="需要智能体绑定技能包"):
        await resolve_skill_for_tool(object(), _ctx(), params={}, bound_skill_ids=[None, ""])


@pytest.mark.asyncio
async def test_resolve_skill_for_tool_single_binding_used(monkeypatch):
    row = _skill()
    sid = uuid4()
    calls = []

    async def _resolve(db, ctx, *, skill_package_id=None, skill_slug=None):
        calls.append(skill_package_id)
        return row

    monkeypatch.setattr(runtime_mod, "resolve_bound_skill", _resolve)

    assert await resolve_skill_for_tool(object(), _ctx(), params={}, bound_skill_ids=[sid, None]) is row
    assert calls == [sid]


@pytest.mark.asyncio
async def test_resolve_skill_for_tool_multi_binding_lists_slugs(monkeypatch):
    a, b = uuid4(), uuid4()

    async def _slugs(_db, _ctx, _ids):
        return ["alpha", "beta"]

    monkeypatch.setattr(runtime_mod, "bound_skill_slugs", _slugs)

    with pytest.raises(BadRequestError, match="alpha、beta") as exc:
        await resolve_skill_for_tool(object(), _ctx(), params={}, bound_skill_ids=[a, b])

    assert "skill_slug" in str(exc.value)


@pytest.mark.asyncio
async def test_resolve_skill_for_tool_multi_binding_falls_back_to_ids(monkeypatch):
    a, b = uuid4(), uuid4()

    async def _slugs(_db, _ctx, _ids):
        return []

    monkeypatch.setattr(runtime_mod, "bound_skill_slugs", _slugs)

    with pytest.raises(BadRequestError, match=str(a)) as exc:
        await resolve_skill_for_tool(object(), _ctx(), params={}, bound_skill_ids=[a, b])

    assert str(b) in str(exc.value)


# ------------------------------------------------------------- skill_read_reference


@pytest.mark.asyncio
async def test_read_reference_requires_path(monkeypatch):
    skill = _skill()
    monkeypatch.setattr(runtime_mod, "resolve_skill_for_tool", AsyncMock(return_value=skill))

    with pytest.raises(BadRequestError, match="path 不能为空"):
        await skill_read_reference(object(), _ctx(), params={"path": "  "})


@pytest.mark.asyncio
async def test_read_reference_clamps_max_chars_and_delegates(monkeypatch):
    skill = _skill()
    monkeypatch.setattr(runtime_mod, "resolve_skill_for_tool", AsyncMock(return_value=skill))
    calls = []

    def _read(tenant_id, slug, path, *, max_chars):
        calls.append((tenant_id, slug, path, max_chars))
        return {"path": path, "content": "x", "truncated": False, "size": 1}

    monkeypatch.setattr(runtime_mod, "read_skill_resource", _read)

    out = await skill_read_reference(object(), _ctx(), params={"path": "references/a.md", "max_chars": "10"})
    assert out["path"] == "references/a.md"
    assert calls[-1][3] == 256

    await skill_read_reference(object(), _ctx(), params={"path": "references/a.md", "max_chars": 999999})
    assert calls[-1][3] == 32_000

    await skill_read_reference(object(), _ctx(), params={"path": "references/a.md"})
    assert calls[-1][3] == 12_000


@pytest.mark.asyncio
async def test_read_reference_invalid_max_chars_is_bad_request(monkeypatch):
    skill = _skill()
    monkeypatch.setattr(runtime_mod, "resolve_skill_for_tool", AsyncMock(return_value=skill))
    monkeypatch.setattr(runtime_mod, "read_skill_resource", lambda *_a, **_k: pytest.fail("不应读文件"))

    with pytest.raises(BadRequestError, match="max_chars 必须为整数"):
        await skill_read_reference(object(), _ctx(), params={"path": "references/a.md", "max_chars": "lots"})


@pytest.mark.asyncio
async def test_read_reference_maps_errors(monkeypatch):
    skill = _skill()
    monkeypatch.setattr(runtime_mod, "resolve_skill_for_tool", AsyncMock(return_value=skill))

    def _missing(*_a, **_k):
        raise FileNotFoundError("nope")

    monkeypatch.setattr(runtime_mod, "read_skill_resource", _missing)
    with pytest.raises(NotFoundError, match="文件不存在"):
        await skill_read_reference(object(), _ctx(), params={"path": "references/none.md"})

    def _bad(*_a, **_k):
        raise ValueError("非法路径")

    monkeypatch.setattr(runtime_mod, "read_skill_resource", _bad)
    with pytest.raises(BadRequestError, match="非法路径"):
        await skill_read_reference(object(), _ctx(), params={"path": "../x.md"})


# --------------------------------------------------------------- skill_run_script


def _runner_env(monkeypatch):
    state = SimpleNamespace(
        settings=SimpleNamespace(mcp_runner_enabled=True),
        skill=_skill(),
        source="print(1)",
        read_calls=[],
        validated=[],
        exec_calls=[],
        output={"stdout": "ok"},
        audit_started=[],
        audit_finished=[],
    )

    async def _resolve(*_a, **_k):
        return state.skill

    def _read(tenant_id, slug, path):
        state.read_calls.append((tenant_id, slug, path))
        return state.source

    def _validate(source):
        state.validated.append(source)
        return source.strip()

    class _Runner:
        async def exec_script(self, **kwargs):
            state.exec_calls.append(kwargs)
            return state.output

    class _SessionCtx:
        async def __aenter__(self):
            state.audit_started.append(True)
            return self

        async def __aexit__(self, *exc):
            state.audit_finished.append(exc)
            return False

    def _record(*_args, **_kwargs):
        return _SessionCtx()

    monkeypatch.setattr(runtime_mod, "get_settings", lambda: state.settings)
    monkeypatch.setattr(runtime_mod, "resolve_skill_for_tool", _resolve)
    monkeypatch.setattr(runtime_mod, "read_skill_script_source", _read)
    monkeypatch.setattr(runtime_mod, "validate_script_source", _validate)
    monkeypatch.setattr("miles_portal.tenant.mcp.runner.audit.write_script_runner_session", AsyncMock())
    monkeypatch.setattr("miles_portal.tenant.mcp.runner.audit.record_runner_session", _record)
    monkeypatch.setattr("miles_portal.tenant.mcp.runner.client.RunnerClient", _Runner)
    return state


@pytest.mark.asyncio
async def test_run_script_requires_runner_enabled(monkeypatch):
    state = _runner_env(monkeypatch)
    state.settings.mcp_runner_enabled = False

    with pytest.raises(BadRequestError, match="MCP Runner"):
        await skill_run_script(object(), _ctx(), params={"path": "scripts/a.py"})

    assert state.exec_calls == [] and state.read_calls == []


@pytest.mark.asyncio
async def test_run_script_requires_path(monkeypatch):
    state = _runner_env(monkeypatch)

    with pytest.raises(BadRequestError, match="path 不能为空"):
        await skill_run_script(object(), _ctx(), params={"path": "  "})

    assert state.read_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["scripts/a.sh", "scripts/A.SH", "scripts/run.Sh"])
async def test_run_script_rejects_shell_before_reading(monkeypatch, path):
    state = _runner_env(monkeypatch)

    with pytest.raises(BadRequestError, match=r"暂不支持直接执行 \.sh"):
        await skill_run_script(object(), _ctx(), params={"path": path})

    assert state.read_calls == [], "应读取前拒绝 shell 脚本"


@pytest.mark.asyncio
async def test_run_script_maps_read_errors(monkeypatch):
    state = _runner_env(monkeypatch)

    async def _resolve_ok(*_a, **_k):
        return state.skill

    monkeypatch.setattr(runtime_mod, "resolve_skill_for_tool", _resolve_ok)

    def _missing(*_a, **_k):
        raise FileNotFoundError

    monkeypatch.setattr(runtime_mod, "read_skill_script_source", _missing)
    with pytest.raises(NotFoundError, match="脚本不存在"):
        await skill_run_script(object(), _ctx(), params={"path": "scripts/a.py"})

    def _bad(*_a, **_k):
        raise ValueError("非法路径")

    monkeypatch.setattr(runtime_mod, "read_skill_script_source", _bad)
    with pytest.raises(BadRequestError, match="非法路径"):
        await skill_run_script(object(), _ctx(), params={"path": "scripts/../x.py"})


@pytest.mark.asyncio
async def test_run_script_validates_source_and_passes_clamped_limits(monkeypatch):
    state = _runner_env(monkeypatch)
    actor = uuid4()
    ctx = _ctx()
    db = object()

    out = await skill_run_script(
        db,
        ctx,
        params={"path": "scripts/a.py", "timeout_sec": "999", "max_memory_mb": "1", "x": 1},
        actor_user_id=actor,
    )

    assert out == {"path": "scripts/a.py", "output": {"stdout": "ok"}}
    assert state.validated == [state.source]
    call = state.exec_calls[0]
    assert call["max_runtime_sec"] == 120
    assert call["max_memory_mb"] == 128
    assert call["params"] == {"x": 1}
    assert call["tenant_id"] == ctx.tenant_id
    assert call["actor_user_id"] == actor
    assert call["tool_id"] is None
    assert state.audit_started == [True]
    assert state.audit_finished == [(None, None, None)]


@pytest.mark.asyncio
async def test_run_script_defaults_limits_and_actor_and_nested_params(monkeypatch):
    state = _runner_env(monkeypatch)
    ctx = _ctx()

    await skill_run_script(
        object(),
        ctx,
        params={"path": "scripts/a.py", "params": {"n": 3}, "skip": "ignored"},
    )

    call = state.exec_calls[0]
    assert call["max_runtime_sec"] == 30
    assert call["max_memory_mb"] == 512
    assert call["params"] == {"n": 3}
    assert call["actor_user_id"] == ctx.user_id


@pytest.mark.asyncio
async def test_run_script_invalid_limits_are_bad_request(monkeypatch):
    state = _runner_env(monkeypatch)

    with pytest.raises(BadRequestError, match="timeout_sec 必须为整数"):
        await skill_run_script(object(), _ctx(), params={"path": "scripts/a.py", "timeout_sec": "fast"})
    with pytest.raises(BadRequestError, match="max_memory_mb 必须为整数"):
        await skill_run_script(object(), _ctx(), params={"path": "scripts/a.py", "max_memory_mb": "lots"})

    assert state.exec_calls == []


# ------------------------------------------- skill_layout 路径越界（前缀比较）


def test_resolve_under_skill_root_rejects_prefix_sibling_via_symlink(tmp_path):
    """技能包内符号链接指向同级 demo-secret：字符串 startswith 放行，必须拒绝。"""
    base = tmp_path / "demo"
    (base / "references").mkdir(parents=True)
    sibling = tmp_path / "demo-secret"
    sibling.mkdir()
    secret = sibling / "secret.md"
    secret.write_text("top-secret", encoding="utf-8")
    link = base / "references" / "leak.md"
    link.symlink_to(secret)

    with pytest.raises(ValueError, match="非法路径"):
        layout_mod._resolve_under_skill_root(base, "references/leak.md")


def test_resolve_under_skill_root_accepts_regular_file(tmp_path):
    base = tmp_path / "demo"
    (base / "references").mkdir(parents=True)
    target = base / "references" / "guide.md"
    target.write_text("ok", encoding="utf-8")

    assert layout_mod._resolve_under_skill_root(base, "references/guide.md") == target.resolve()


@pytest.mark.parametrize("rel", ["", "   ", "../demo-secret/secret.md", "references/../../x"])
def test_resolve_under_skill_root_rejects_bad_rel(tmp_path, rel):
    base = tmp_path / "demo"
    base.mkdir()

    with pytest.raises(ValueError, match="非法路径"):
        layout_mod._resolve_under_skill_root(base, rel)


def test_resolve_under_skill_root_missing_file(tmp_path):
    base = tmp_path / "demo"
    base.mkdir()

    with pytest.raises(FileNotFoundError):
        layout_mod._resolve_under_skill_root(base, "references/none.md")


def test_read_skill_resource_rejects_symlink_escape(tmp_path, monkeypatch):
    tid = uuid4()
    base = tmp_path / "demo"
    (base / "references").mkdir(parents=True)
    sibling = tmp_path / "demo-secret"
    sibling.mkdir()
    (sibling / "secret.md").write_text("top-secret", encoding="utf-8")
    (base / "references" / "leak.md").symlink_to(sibling / "secret.md")
    monkeypatch.setattr(layout_mod, "skill_package_dir", lambda _t, _s: base)

    with pytest.raises(ValueError, match="非法路径"):
        layout_mod.read_skill_resource(tid, "demo", "references/leak.md")
