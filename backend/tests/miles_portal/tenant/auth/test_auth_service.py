"""认证服务（``auth/services/auth.py``）：登录、刷新、资料与会话管理。

修复回归：
1. 刷新令牌 ``sub`` 缺失 / 非 UUID 时 ``UUID(str(...))`` 抛 ValueError → 500；
   应返回 401。
2. ``get_me`` 用 ``scalar_one()`` 加载用户：用户被软删后仍持有效令牌访问会抛
   ``NoResultFound`` → 500；且查询未过滤软删行。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, RateLimitError, UnauthorizedError
from miles_core.tenant import TenantContext
from miles_portal.tenant.auth.schemas.auth import LoginRequest
from miles_portal.tenant.auth.services import auth as auth_mod
from miles_portal.tenant.auth.services.auth import AuthService

TENANT = uuid4()


def _ctx(*, is_superuser=False):
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset({"prompt:read", "agent:read"}),
    )


def _user(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "username": "bob",
        "email": "bob@example.com",
        "is_active": True,
        "is_superuser": False,
        "deleted_at": None,
        "hashed_password": "hashed",
    }
    data.update(over)
    return SimpleNamespace(**data)


class _QueryResult:
    def __init__(self, user):
        self._user = user
        self.statements = []

    def scalar_one_or_none(self):
        return self._user


class _DB:
    def __init__(self, user=None):
        self.user = user
        self.execute_calls = []

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _QueryResult(self.user)


def _service(db=None, *, users=None):
    svc = AuthService(db or _DB())
    svc.users = users or SimpleNamespace(
        get_by_username=AsyncMock(return_value=None),
        get_one=AsyncMock(return_value=None),
    )
    return svc


@pytest.fixture(autouse=True)
def _isolate_guards(monkeypatch):
    """默认把守卫 / 会话 / 审计 / 签发替换成可观测替身。"""
    state = SimpleNamespace(
        allowed=AsyncMock(),
        record=AsyncMock(),
        clear=AsyncMock(),
        register=AsyncMock(),
        blacklist=AsyncMock(),
        revoke=AsyncMock(),
        revoke_all=AsyncMock(return_value=2),
        list_sessions=AsyncMock(return_value=[]),
        audit=AsyncMock(),
        issued=("access-token", "refresh-token"),
        issue_calls=[],
    )

    def _issue(user):
        state.issue_calls.append(user)
        return state.issued

    monkeypatch.setattr(auth_mod.login_guard, "assert_login_allowed", state.allowed)
    monkeypatch.setattr(auth_mod.login_guard, "record_login_failure", state.record)
    monkeypatch.setattr(auth_mod.login_guard, "clear_login_failures", state.clear)
    monkeypatch.setattr(auth_mod.session_store, "register_session", state.register)
    monkeypatch.setattr(auth_mod.session_store, "blacklist_token", state.blacklist)
    monkeypatch.setattr(auth_mod.session_store, "revoke_session", state.revoke)
    monkeypatch.setattr(auth_mod.session_store, "revoke_all_sessions", state.revoke_all)
    monkeypatch.setattr(auth_mod.session_store, "list_sessions", state.list_sessions)
    monkeypatch.setattr(auth_mod, "write_auth_login_audit", state.audit)
    monkeypatch.setattr(auth_mod, "issue_tokens_for_user", _issue)
    monkeypatch.setattr(auth_mod, "verify_password", lambda plain, hashed: plain == "right" and hashed == "hashed")
    return state


# ----------------------------------------------------------------------- login


@pytest.mark.asyncio
async def test_login_success_issues_tokens_and_audits(_isolate_guards):
    user = _user()
    users = SimpleNamespace(get_by_username=AsyncMock(return_value=user), get_one=AsyncMock())
    svc = _service(users=users)
    body = LoginRequest(username="bob", password="right")

    out = await svc.login(body, user_agent="UA", ip="1.2.3.4")

    assert out.access_token == "access-token" and out.refresh_token == "refresh-token"
    _isolate_guards.allowed.assert_awaited_once_with("bob", "1.2.3.4")
    _isolate_guards.clear.assert_awaited_once_with("bob", "1.2.3.4")
    _isolate_guards.register.assert_awaited_once_with(user.id, "access-token", user_agent="UA", ip="1.2.3.4")
    _isolate_guards.audit.assert_awaited_once()
    assert _isolate_guards.audit.await_args.kwargs["tenant_id"] == user.tenant_id
    assert _isolate_guards.audit.await_args.kwargs["user_id"] == user.id


@pytest.mark.asyncio
async def test_login_lockout_blocks_before_user_lookup(_isolate_guards):
    _isolate_guards.allowed.side_effect = RateLimitError("登录失败次数过多，请稍后再试", retry_after=900)
    users = SimpleNamespace(get_by_username=AsyncMock(), get_one=AsyncMock())
    svc = _service(users=users)

    with pytest.raises(RateLimitError):
        await svc.login(LoginRequest(username="bob", password="right"), ip="1.1.1.1")

    users.get_by_username.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user",
    [
        None,
        SimpleNamespace(id=uuid4(), hashed_password="hashed", is_active=True, deleted_at=None),
    ],
)
async def test_login_bad_password_or_unknown_user_records_failure(_isolate_guards, user):
    if user is not None:
        # 密码错误：走 verify_password 分支
        user = SimpleNamespace(
            id=uuid4(),
            hashed_password="hashed",
            is_active=True,
            deleted_at=None,
            tenant_id=TENANT,
        )
    users = SimpleNamespace(get_by_username=AsyncMock(return_value=user), get_one=AsyncMock())
    svc = _service(users=users)

    with pytest.raises(UnauthorizedError, match="用户名或密码错误"):
        await svc.login(LoginRequest(username="bob", password="wrong"), ip="1.1.1.1")

    _isolate_guards.record.assert_awaited_once_with("bob", "1.1.1.1")
    _isolate_guards.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_deleted_user_rejected_without_counting(_isolate_guards):
    user = _user(deleted_at=object())
    users = SimpleNamespace(get_by_username=AsyncMock(return_value=user), get_one=AsyncMock())
    svc = _service(users=users)

    with pytest.raises(UnauthorizedError, match="用户已删除"):
        await svc.login(LoginRequest(username="bob", password="right"), ip="1.1.1.1")

    _isolate_guards.record.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_disabled_user_rejected_without_counting(_isolate_guards):
    user = _user(is_active=False)
    users = SimpleNamespace(get_by_username=AsyncMock(return_value=user), get_one=AsyncMock())
    svc = _service(users=users)

    with pytest.raises(UnauthorizedError, match="用户已禁用"):
        await svc.login(LoginRequest(username="bob", password="right"), ip="1.1.1.1")

    _isolate_guards.record.assert_not_awaited()
    _isolate_guards.clear.assert_not_awaited()


# --------------------------------------------------------------------- logout


@pytest.mark.asyncio
async def test_logout_blacklists_access_and_revokes_jti(_isolate_guards):
    svc = _service()

    await svc.logout(uuid4(), access_token="tok", current_jti="jti-1")

    _isolate_guards.blacklist.assert_awaited_once_with("tok")
    _isolate_guards.revoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_logout_without_token_or_jti_is_noop(_isolate_guards):
    svc = _service()

    await svc.logout(uuid4())

    _isolate_guards.blacklist.assert_not_awaited()
    _isolate_guards.revoke.assert_not_awaited()


# -------------------------------------------------------------------- refresh


@pytest.mark.asyncio
async def test_refresh_missing_token_rejected():
    svc = _service()

    with pytest.raises(BadRequestError, match="缺少 refresh_token"):
        await svc.refresh(None)


@pytest.mark.asyncio
async def test_refresh_wrong_token_type_rejected(monkeypatch):
    monkeypatch.setattr(auth_mod, "decode_token", lambda _t: {"type": "access", "sub": str(uuid4())})
    svc = _service()

    with pytest.raises(UnauthorizedError, match="令牌类型错误"):
        await svc.refresh("token")


@pytest.mark.asyncio
@pytest.mark.parametrize("sub", [None, "", "not-a-uuid", 123])
async def test_refresh_invalid_subject_returns_unauthorized(monkeypatch, sub):
    """``sub`` 缺失/非 UUID 此前抛 ValueError → 500。"""
    payload = {"type": "refresh"}
    if sub is not None:
        payload["sub"] = sub
    monkeypatch.setattr(auth_mod, "decode_token", lambda _t: payload)
    svc = _service()

    with pytest.raises(UnauthorizedError, match="无效的令牌主体"):
        await svc.refresh("token")

    svc.users.get_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_user_missing_or_disabled_returns_unauthorized(monkeypatch):
    uid = uuid4()
    monkeypatch.setattr(auth_mod, "decode_token", lambda _t: {"type": "refresh", "sub": str(uid)})
    users = SimpleNamespace(get_by_username=AsyncMock(), get_one=AsyncMock(return_value=None))
    svc = _service(users=users)

    with pytest.raises(UnauthorizedError, match="用户不存在"):
        await svc.refresh("token")

    # 查询条件应包含启用 + 软删过滤
    sql = " ".join(str(arg) for arg in users.get_one.await_args.args)
    assert "sys_users.is_active IS true" in sql
    assert "sys_users.deleted_at IS NULL" in sql


@pytest.mark.asyncio
async def test_refresh_success_issues_new_pair_and_registers_session(monkeypatch, _isolate_guards):
    uid = uuid4()
    monkeypatch.setattr(auth_mod, "decode_token", lambda _t: {"type": "refresh", "sub": str(uid)})
    user = _user(id=uid)
    users = SimpleNamespace(get_by_username=AsyncMock(), get_one=AsyncMock(return_value=user))
    svc = _service(users=users)

    out = await svc.refresh("token", user_agent="UA", ip="2.2.2.2")

    assert out.access_token == "access-token" and out.refresh_token == "refresh-token"
    assert _isolate_guards.issue_calls == [user]
    _isolate_guards.register.assert_awaited_once_with(user.id, "access-token", user_agent="UA", ip="2.2.2.2")


# --------------------------------------------------------------------- get_me


@pytest.mark.asyncio
async def test_get_me_superuser_gets_wildcard_permissions():
    user = _user(is_superuser=True)
    svc = _service(_DB(user))
    ctx = _ctx(is_superuser=True)

    out = await svc.get_me(ctx)

    assert out.permissions == ["*"]
    assert out.id == user.id and out.tenant_id == user.tenant_id
    sql = str(svc.db.execute_calls[0])
    assert "deleted_at IS NULL" in sql


@pytest.mark.asyncio
async def test_get_me_regular_user_sorted_permissions():
    user = _user()
    svc = _service(_DB(user))
    ctx = _ctx()

    out = await svc.get_me(ctx)

    assert out.permissions == ["agent:read", "prompt:read"]
    assert out.username == "bob" and out.email == "bob@example.com"


@pytest.mark.asyncio
async def test_get_me_soft_deleted_missing_user_returns_unauthorized():
    """用户被软删后仍持有效令牌：此前 scalar_one() 抛 500。"""
    svc = _service(_DB(user=None))

    with pytest.raises(UnauthorizedError, match="用户不存在"):
        await svc.get_me(_ctx())


# ------------------------------------------------------------------- sessions


@pytest.mark.asyncio
async def test_list_sessions_maps_fields_and_marks_current(_isolate_guards):
    _isolate_guards.list_sessions.return_value = [
        {
            "jti": "j1",
            "user_agent": "Chrome",
            "ip": "1.1.1.1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "last_seen_at": "2026-01-02T00:00:00+00:00",
        },
        {"jti": "j2", "user_agent": "", "ip": None, "created_at": None},
    ]
    svc = _service()
    uid = uuid4()

    out = await svc.list_sessions(uid, current_jti="j1")

    assert out[0].is_current is True and out[0].created_at == "2026-01-01T00:00:00+00:00"
    assert out[1].is_current is False
    assert out[1].user_agent is None and out[1].ip is None and out[1].created_at == ""
    assert out[1].last_seen_at is None


@pytest.mark.asyncio
async def test_list_sessions_without_current_jti_marks_none_current(_isolate_guards):
    _isolate_guards.list_sessions.return_value = [{"jti": "j1", "created_at": "t"}]
    svc = _service()

    out = await svc.list_sessions(uuid4())

    assert out[0].is_current is False


@pytest.mark.asyncio
async def test_revoke_session_rejects_current_session(_isolate_guards):
    svc = _service()

    with pytest.raises(BadRequestError, match="不能下线当前会话"):
        await svc.revoke_session(uuid4(), "jti-1", current_jti="jti-1")

    _isolate_guards.revoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_session_revokes_other_or_when_no_current(_isolate_guards):
    svc = _service()
    uid = uuid4()

    await svc.revoke_session(uid, "jti-2", current_jti="jti-1")
    await svc.revoke_session(uid, "jti-1")

    assert _isolate_guards.revoke.await_count == 2


@pytest.mark.asyncio
async def test_revoke_other_sessions_and_admin_revoke(_isolate_guards):
    svc = _service()
    uid = uuid4()

    assert await svc.revoke_other_sessions(uid, keep_jti="j1") == 2
    _isolate_guards.revoke_all.assert_awaited_once_with(uid, keep_jti="j1")

    assert await svc.admin_revoke_user_sessions(uid) == 2
    _isolate_guards.revoke_all.assert_awaited_with(uid)
