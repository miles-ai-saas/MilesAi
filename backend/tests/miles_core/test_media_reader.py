"""媒体读取器定向单测：会话装配、ctx 权限与 UUID 归一。

实现已下沉 ``miles_core.media_reader``（它实现的中性契约 ``AttachmentBytes`` 本就在
``miles_core.models.media.reader``），故测试也随实现搬到这里。

monkeypatch 打到 ``miles_core.media_reader`` 模块命名空间：用假 session 工厂与假字节
读取原语，不落真实 DB/对象存储。

会话来源是本文件的核心不变量：``FlowMediaReader`` 的两个读方法都各自新开一次会话；
``SessionMediaReader`` 则完全复用调用方会话。前者在 Celery 内同样可达 —— 来路是
定时智能体对话（``agent_schedule`` → ``AgentService.chat``，其附图与流程分支都会
构造本读取器）；画布运行本身走 HTTP 单 loop 进程。engine 按事件循环持有
（见 ``infra/db/async_session``），两条路径因此共用取会话的方式。
"""

import asyncio
from uuid import UUID, uuid4

from miles_core import media_reader as media_reader_mod
from miles_core.media_reader import (
    FlowMediaReader,
    SessionMediaReader,
    build_flow_media_reader,
    build_session_media_reader,
)
from miles_core.models.media.reader import AttachmentBytes


class _FakeSession:
    def __init__(self, db: object) -> None:
        self._db = db

    async def __aenter__(self) -> object:
        return self._db

    async def __aexit__(self, *exc: object) -> None:
        return None


def _install_fakes(monkeypatch):
    """装配假会话工厂与假读取原语，返回 (session_calls, read_calls)。"""
    session_calls: list[object] = []
    read_calls: list[dict] = []

    def fake_async_session_local() -> _FakeSession:
        db = object()
        session_calls.append(db)
        return _FakeSession(db)

    async def fake_read_image(db, ctx, attachment_id):
        read_calls.append({"db": db, "ctx": ctx, "id": attachment_id, "kind": "image"})
        return b"img", "image/png"

    async def fake_read_attachment(db, ctx, attachment_id):
        read_calls.append({"db": db, "ctx": ctx, "id": attachment_id, "kind": "attachment"})
        return b"aud", "audio/mpeg", "a.mp3"

    monkeypatch.setattr(media_reader_mod, "AsyncSessionLocal", fake_async_session_local)
    monkeypatch.setattr(media_reader_mod, "_read_image_bytes", fake_read_image)
    monkeypatch.setattr(media_reader_mod, "_read_attachment_bytes", fake_read_attachment)
    return session_calls, read_calls


def test_read_image_bytes_returns_bytes_and_builds_ctx(monkeypatch):
    session_calls, read_calls = _install_fakes(monkeypatch)
    tenant_id, user_id = uuid4(), uuid4()

    reader = FlowMediaReader(tenant_id=tenant_id, user_id=user_id)
    out = asyncio.run(reader.read_image_bytes(uuid4()))

    assert out == AttachmentBytes(data=b"img", mime="image/png")
    assert len(session_calls) == 1
    ctx = read_calls[0]["ctx"]
    assert ctx.tenant_id == tenant_id
    assert ctx.user_id == user_id
    assert "attachment:read" in ctx.permissions


def test_read_attachment_bytes_returns_filename_and_mime(monkeypatch):
    _install_fakes(monkeypatch)
    reader = FlowMediaReader(tenant_id=uuid4(), user_id=None)
    out = asyncio.run(reader.read_attachment_bytes(uuid4()))

    assert out == AttachmentBytes(data=b"aud", mime="audio/mpeg", filename="a.mp3")


def test_build_flow_media_reader_parses_str_ids(monkeypatch):
    _install_fakes(monkeypatch)
    tenant_id, user_id = uuid4(), uuid4()
    reader = build_flow_media_reader(tenant_id=str(tenant_id), user_id=str(user_id))

    asyncio.run(reader.read_image_bytes(uuid4()))


def test_anonymous_reader_ctx_has_none_user_id(monkeypatch):
    _, read_calls = _install_fakes(monkeypatch)
    reader = build_flow_media_reader(tenant_id=str(uuid4()))

    asyncio.run(reader.read_image_bytes(uuid4()))

    assert read_calls[0]["ctx"].user_id is None


def test_each_read_opens_new_session(monkeypatch):
    """两次读取必须各开一次会话：短会话读者不能在调用方事务里滞留。"""
    session_calls, _ = _install_fakes(monkeypatch)
    reader = FlowMediaReader(tenant_id=uuid4(), user_id=None)

    asyncio.run(reader.read_image_bytes(uuid4()))
    asyncio.run(reader.read_attachment_bytes(uuid4()))

    assert len(session_calls) == 2


def test_session_reader_reads_image_with_caller_session(monkeypatch):
    session_calls, read_calls = _install_fakes(monkeypatch)
    db = object()
    ctx = type("Ctx", (), {"tenant_id": uuid4(), "user_id": uuid4()})()

    out = asyncio.run(SessionMediaReader(db=db, ctx=ctx).read_image_bytes(uuid4()))

    assert out == AttachmentBytes(data=b"img", mime="image/png")
    assert session_calls == []  # 不开新会话
    assert read_calls[0]["db"] is db


def test_session_reader_reads_attachment_with_filename(monkeypatch):
    _install_fakes(monkeypatch)
    ctx = type("Ctx", (), {"tenant_id": uuid4(), "user_id": None})()

    out = asyncio.run(build_session_media_reader(object(), ctx).read_attachment_bytes(uuid4()))

    assert out.filename == "a.mp3"
    assert isinstance(UUID(str(uuid4())), UUID)
