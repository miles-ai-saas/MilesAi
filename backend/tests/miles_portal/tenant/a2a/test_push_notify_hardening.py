"""A2A webhook 推送加固测试：``best-effort`` 不等于「静默错」。

覆盖：
- ``schemes`` 被登记成字符串时不得把 ``"bearer"`` 拆成单字符（否则配了凭证却不带
  ``Authorization``，对端一律 401）；
- 只有 2xx 算送达：不跟随重定向，3xx 说明请求体停在中转页；
- ``list_configs`` / 任务缺失 / 跨租户都必须安全退出，不得打断进度发布主路径；
- 调度出去的 task 必须被强引用持有，否则可能在发出请求前被 GC 回收。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_portal.tenant.a2a.services import push_notify as mod

# --------------------------------------------------------------------------- #
# _auth_headers
# --------------------------------------------------------------------------- #


def test_auth_headers_always_has_content_type():
    assert mod._auth_headers({}) == {"Content-Type": "application/json"}


def test_auth_headers_adds_notification_token():
    headers = mod._auth_headers({"token": "t-1"})
    assert headers["X-A2A-Notification-Token"] == "t-1"


def test_auth_headers_bearer_from_list():
    cfg = {"authentication": {"schemes": ["Bearer"], "credentials": "abc"}}
    assert mod._auth_headers(cfg)["Authorization"] == "Bearer abc"


def test_auth_headers_bearer_from_bare_string():
    """``schemes: "bearer"`` 是合法 JSON 写法，此前会被逐字符遍历成 ['b','e',...]。"""
    cfg = {"authentication": {"schemes": "bearer", "credentials": "abc"}}
    assert mod._auth_headers(cfg)["Authorization"] == "Bearer abc"


def test_auth_headers_basic_from_bare_string():
    cfg = {"authentication": {"schemes": "basic", "credentials": "dXNlcjpwYXNz"}}
    assert mod._auth_headers(cfg)["Authorization"] == "Basic dXNlcjpwYXNz"


def test_auth_headers_basic_preferred_over_unknown_scheme():
    cfg = {"authentication": {"schemes": ["digest", "basic"], "credentials": "c"}}
    assert mod._auth_headers(cfg)["Authorization"] == "Basic c"


def test_auth_headers_ignores_unknown_scheme():
    cfg = {"authentication": {"schemes": ["digest"], "credentials": "c"}}
    assert "Authorization" not in mod._auth_headers(cfg)


def test_auth_headers_without_credentials():
    cfg = {"authentication": {"schemes": ["bearer"]}}
    assert "Authorization" not in mod._auth_headers(cfg)


@pytest.mark.parametrize("authentication", ["bearer", 1, None, ["bearer"]])
def test_auth_headers_tolerates_non_dict_authentication(authentication):
    headers = mod._auth_headers({"token": "t", "authentication": authentication})
    assert headers == {"Content-Type": "application/json", "X-A2A-Notification-Token": "t"}


# --------------------------------------------------------------------------- #
# _post_one
# --------------------------------------------------------------------------- #


class _FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _FakeClient:
    instances: list[_FakeClient] = []

    def __init__(self, *, response=None, raise_exc=None, **kwargs) -> None:  # noqa: ANN001
        self.kwargs = kwargs
        self.posts: list[dict] = []
        self._response = response
        self._raise = raise_exc
        _FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):  # noqa: ANN002
        return False

    async def post(self, url, json=None, headers=None):  # noqa: ANN001, A002
        self.posts.append({"url": url, "json": json, "headers": headers})
        if self._raise is not None:
            raise self._raise
        return self._response


@pytest.fixture
def client(monkeypatch):
    _FakeClient.instances = []

    def _install(**kwargs):  # noqa: ANN001
        def _factory(**ctor):  # noqa: ANN001
            merged = {**kwargs, **ctor}
            return _FakeClient(**merged)

        monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
        return _FakeClient.instances

    return _install


async def test_post_one_skips_when_url_missing(client, caplog):
    instances = client()

    await mod._post_one({"id": "c1"}, {"task": 1})

    assert instances == []


async def test_post_one_does_not_follow_redirects(client):
    instances = client(response=_FakeResponse(200))

    await mod._post_one({"url": "https://peer.example/hook"}, {"task": 1})

    assert instances[0].kwargs["follow_redirects"] is False
    assert instances[0].kwargs["timeout"] is mod._HTTP_TIMEOUT


async def test_post_one_sends_payload_and_headers(client):
    instances = client(response=_FakeResponse(200))

    await mod._post_one({"url": "https://peer.example/hook", "token": "t"}, {"state": "working"})

    post = instances[0].posts[0]
    assert post["url"] == "https://peer.example/hook"
    assert post["json"] == {"state": "working"}
    assert post["headers"]["X-A2A-Notification-Token"] == "t"


async def test_post_one_accepts_2xx_silently(client, caplog):
    client(response=_FakeResponse(204))

    with caplog.at_level("INFO"):
        await mod._post_one({"url": "https://peer.example/hook"}, {})

    assert "未送达" not in caplog.text


@pytest.mark.parametrize("status", [301, 302, 400, 401, 500])
async def test_post_one_logs_non_2xx(client, caplog, status):
    client(response=_FakeResponse(status))

    with caplog.at_level("INFO"):
        await mod._post_one({"url": "https://peer.example/hook"}, {})

    assert "未送达" in caplog.text
    assert str(status) in caplog.text


async def test_post_one_swallows_transport_errors(client, caplog):
    client(raise_exc=RuntimeError("connection reset"))

    with caplog.at_level("INFO"):
        await mod._post_one({"url": "https://peer.example/hook"}, {})  # 不抛出

    assert "a2a push webhook failed" in caplog.text


async def test_post_one_truncates_url_in_logs(client, caplog):
    url = "https://peer.example/" + "x" * 300
    client(response=_FakeResponse(500))

    with caplog.at_level("INFO"):
        await mod._post_one({"url": url}, {})

    assert url not in caplog.text
    assert "x" * 121 not in caplog.text


# --------------------------------------------------------------------------- #
# notify_job_push_configs
# --------------------------------------------------------------------------- #


@pytest.fixture
def notify_env(monkeypatch, client):
    """装配 list_configs / DB / 组装函数替身。"""
    records = SimpleNamespace(
        configs=[],
        job=None,
        list_calls=[],
        list_error=None,
        build_calls=[],
        instances=client(response=_FakeResponse(200)),
        session_opened=0,
    )

    async def _list_configs(*, tenant_id, task_id):  # noqa: ANN001
        records.list_calls.append((tenant_id, task_id))
        if records.list_error is not None:
            raise records.list_error
        return records.configs

    class _DB:
        async def get(self, model, pk):  # noqa: ANN001
            return records.job

    class _Ctx:
        async def __aenter__(self):
            records.session_opened += 1
            return _DB()

        async def __aexit__(self, *exc):  # noqa: ANN002
            return False

    def _build(**kwargs):  # noqa: ANN001
        records.build_calls.append(kwargs)
        return {"payload": True}

    monkeypatch.setattr(mod, "list_configs", _list_configs)
    monkeypatch.setattr(mod, "AsyncSessionLocal", lambda: _Ctx())
    monkeypatch.setattr(mod, "build_a2a_task", _build)
    monkeypatch.setattr(mod, "timestamp_iso", lambda dt: "2026-12-14T00:00:00Z")
    monkeypatch.setattr(mod, "to_a2a_task_state", lambda status: f"state:{status}")
    monkeypatch.setattr(mod, "context_id_from_job_params", lambda params: "ctx-1")
    monkeypatch.setattr(mod, "progress_text", lambda **kw: "生成中 50%")  # noqa: ANN001
    return records


def _job(tenant_id, **overrides):  # noqa: ANN001
    base = dict(
        id=uuid4(),
        tenant_id=tenant_id,
        status=SimpleNamespace(value="running"),
        progress_message="生成中",
        progress_percent=50,
        updated_at="2026-12-14",
        params={"context_id": "x"},
        source_ref_type="agent",
        source_ref_id=uuid4(),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


async def test_notify_returns_when_config_lookup_fails(notify_env, caplog):
    tenant = uuid4()
    notify_env.list_error = RuntimeError("redis down")

    with caplog.at_level("DEBUG"):
        await mod.notify_job_push_configs(tenant, uuid4())

    assert notify_env.session_opened == 0


async def test_notify_returns_when_no_configs(notify_env):
    await mod.notify_job_push_configs(uuid4(), uuid4())

    assert notify_env.session_opened == 0
    assert notify_env.instances == []


async def test_notify_returns_when_job_missing(notify_env):
    notify_env.configs = [{"id": "c1", "url": "https://peer.example/hook"}]

    await mod.notify_job_push_configs(uuid4(), uuid4())

    assert notify_env.instances == []


async def test_notify_returns_when_job_belongs_to_other_tenant(notify_env):
    tenant, other = uuid4(), uuid4()
    notify_env.configs = [{"id": "c1", "url": "https://peer.example/hook"}]
    notify_env.job = _job(other)

    await mod.notify_job_push_configs(tenant, uuid4())

    assert notify_env.instances == []


async def test_notify_posts_task_payload_to_every_config(notify_env):
    tenant = uuid4()
    job = _job(tenant)
    notify_env.job = job
    notify_env.configs = [
        {"id": "c1", "url": "https://a.example/hook", "token": "t1"},
        {"id": "c2", "url": "https://b.example/hook"},
    ]

    await mod.notify_job_push_configs(tenant, job.id)

    posts = [p for inst in notify_env.instances for p in inst.posts]
    assert sorted(p["url"] for p in posts) == ["https://a.example/hook", "https://b.example/hook"]
    assert all(p["json"] == {"payload": True} for p in posts)


async def test_notify_accepts_string_ids(notify_env):
    """Celery / 画布回调传进来的可能是字符串 id。"""
    tenant = uuid4()
    job = _job(tenant)
    notify_env.job = job
    notify_env.configs = [{"id": "c1", "url": "https://a.example/hook"}]

    await mod.notify_job_push_configs(str(tenant), str(job.id))

    assert notify_env.list_calls == [(tenant, job.id)]


async def test_notify_builds_task_with_job_state_and_progress(notify_env):
    tenant = uuid4()
    job = _job(tenant)
    notify_env.job = job
    notify_env.configs = [{"id": "c1", "url": "https://a.example/hook"}]

    await mod.notify_job_push_configs(tenant, job.id)

    kwargs = notify_env.build_calls[0]
    assert kwargs["task_id"] == str(job.id)
    assert kwargs["context_id"] == "ctx-1"
    assert kwargs["state"] == "state:running"
    assert kwargs["timestamp"] == "2026-12-14T00:00:00Z"
    assert kwargs["text"] == "生成中 50%"
    assert kwargs["percent"] == 50
    # 不附产物绝对 URL：无请求 base_url，对端应走 tasks/get
    assert kwargs["artifacts"] is None


async def test_notify_one_failing_endpoint_does_not_block_others(notify_env, monkeypatch):
    """一个对端连不通，其余对端仍必须收到推送（``_post_one`` 吞异常 + gather 并发）。"""
    tenant = uuid4()
    job = _job(tenant)
    notify_env.job = job
    notify_env.configs = [{"id": "c1", "url": "https://a.example/hook"}, {"id": "c2", "url": "https://b.example/hook"}]
    posted: list[str] = []

    async def _post(cfg, payload):  # noqa: ANN001
        posted.append(cfg["url"])
        if cfg["url"].startswith("https://a."):
            raise RuntimeError("connection reset")

    # 生产实现里 _post_one 自己吞异常；此处模拟最坏情况（抛错）仍不影响另一个对端被调用
    monkeypatch.setattr(mod, "_post_one", _post)

    with pytest.raises(RuntimeError):
        await mod.notify_job_push_configs(tenant, job.id)

    assert "https://b.example/hook" in posted


async def test_notify_skips_configs_without_url(notify_env):
    tenant = uuid4()
    job = _job(tenant)
    notify_env.job = job
    notify_env.configs = [{"id": "c1"}]

    await mod.notify_job_push_configs(tenant, job.id)

    assert all(inst.posts == [] for inst in notify_env.instances)


# --------------------------------------------------------------------------- #
# schedule_notify_job_push_configs
# --------------------------------------------------------------------------- #


def test_schedule_without_running_loop_returns_silently():
    """同步上下文（Celery worker 无 loop）里调度必须安全退出。"""
    mod._PENDING_PUSHES.clear()

    mod.schedule_notify_job_push_configs(uuid4(), uuid4())

    assert mod._PENDING_PUSHES == set()


async def test_schedule_holds_strong_reference_and_releases(monkeypatch):
    tenant, job_id = uuid4(), uuid4()
    done = asyncio.Event()
    calls: list[tuple] = []

    async def _notify(tid, jid):  # noqa: ANN001
        calls.append((tid, jid))
        done.set()

    monkeypatch.setattr(mod, "notify_job_push_configs", _notify)
    mod._PENDING_PUSHES.clear()

    mod.schedule_notify_job_push_configs(tenant, job_id)

    # 任务在 awaiting 前必须被强引用持有，否则可能被 GC 回收导致推送丢失
    assert len(mod._PENDING_PUSHES) == 1
    await asyncio.wait_for(done.wait(), timeout=1)
    await asyncio.sleep(0)
    assert mod._PENDING_PUSHES == set()
    assert calls == [(tenant, job_id)]


async def test_schedule_swallows_task_failure_without_unhandled_warning(monkeypatch):
    async def _notify(tid, jid):  # noqa: ANN001
        raise RuntimeError("boom")

    monkeypatch.setattr(mod, "notify_job_push_configs", _notify)
    mod._PENDING_PUSHES.clear()

    mod.schedule_notify_job_push_configs(uuid4(), uuid4())
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert mod._PENDING_PUSHES == set()
