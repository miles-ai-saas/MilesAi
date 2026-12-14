"""``purge_tenant_data`` 行为测试：删租户是**不可恢复**的物理删除，只能靠替身逐条锁定。

重点覆盖四类回归风险：

1. 顺序：子表/引用先于被引用行（评测 items→runs→cases、标签绑定→标签定义、
   A2A 引用→Peer、媒体资产→附件）；
2. 对象存储 best-effort：单个 blob 删失败不得让整个清库回滚（否则租户永远删不掉）；
3. 多租户隔离：封面附件必须按 ``tenant_id`` 限定，否则会删掉别家租户的 blob；
4. 空 key / ``pending`` 占位不得下发到 ``delete_object``。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.sql import Delete, Select

from miles_core.models.a2a.models import A2aPeer, A2aPeerBinding, AgentA2aPeerRef
from miles_core.models.agent import Agent
from miles_core.models.flow import Flow
from miles_core.models.kb import Document, KnowledgeBase
from miles_core.models.media import Attachment, MediaAsset
from miles_core.models.platform.role import Role, role_permissions, user_roles
from miles_core.models.platform.user import User
from miles_portal.deletion import tenant as tenant_module


class _Result:
    """最小 Result：支持 ``.all()`` 与 ``.scalars().all()``。"""

    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Result:
        return _Result([row[0] if isinstance(row, tuple) else row for row in self._rows])


class _FakeStorage:
    def __init__(self, *, fail_keys: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._fail_keys = fail_keys or set()

    def delete_object(self, object_key: str, bucket: str | None = None) -> None:
        self.calls.append((object_key, bucket))
        if object_key in self._fail_keys:
            raise RuntimeError(f"storage down: {object_key}")


class _FakeDB:
    """记录 select/delete/get 的替身；select 结果按 (模型, 列名) 查表返回。"""

    def __init__(self, rows: dict[tuple[type, tuple[str, ...]], list], gets: dict | None = None) -> None:
        self._rows = rows
        self._gets = gets or {}
        self.deletes: list[tuple[str, object]] = []
        self.selects: list[Select] = []

    async def execute(self, stmt):  # noqa: ANN001
        if isinstance(stmt, Delete):
            self.deletes.append((stmt.table.name, stmt))
            return _Result([])
        assert isinstance(stmt, Select), stmt
        self.selects.append(stmt)
        descriptions = stmt.column_descriptions
        entity = descriptions[0]["entity"]
        names = tuple(d["name"] for d in descriptions)
        return _Result(self._rows.get((entity, names), []))

    async def get(self, model, pk):  # noqa: ANN001
        return self._gets.get((model, pk))

    async def delete(self, obj) -> None:  # noqa: ANN001
        self.deletes.append((type(obj).__name__, obj))

    def deleted_tables(self) -> list[str]:
        return [name for name, _ in self.deletes]

    def select_sql(self, entity: type) -> list[str]:
        return [str(s) for s in self.selects if s.column_descriptions[0]["entity"] is entity]


@pytest.fixture
def storage():
    return _FakeStorage()


@pytest.fixture
def patched(monkeypatch, storage):
    """装配外部副作用替身，返回观测记录。"""
    records = SimpleNamespace(
        documents=[],
        kbs=[],
        agents=[],
        flows=[],
        skills=[],
        storage=storage,
    )

    async def _resolve(tenant_id, db):  # noqa: ANN001
        # 取 records.storage 而非闭包里的 storage：失败场景测试会中途换掉它
        return SimpleNamespace(storage=records.storage)

    async def _clear_doc(db, doc_id):  # noqa: ANN001
        records.documents.append(doc_id)

    async def _before_kb(db, kb_id):  # noqa: ANN001
        records.kbs.append(kb_id)

    async def _before_agent(db, agent_id):  # noqa: ANN001
        records.agents.append(agent_id)

    async def _before_flow(db, flow_id):  # noqa: ANN001
        records.flows.append(flow_id)

    def _remove_skills(tid):  # noqa: ANN001
        records.skills.append(tid)

    monkeypatch.setattr(tenant_module, "resolve_object_storage_async", _resolve)
    monkeypatch.setattr(tenant_module, "clear_document_derived_data_async", _clear_doc)
    monkeypatch.setattr(tenant_module, "before_delete_kb", _before_kb)
    monkeypatch.setattr(tenant_module, "before_delete_agent", _before_agent)
    monkeypatch.setattr(tenant_module, "before_delete_flow", _before_flow)
    monkeypatch.setattr(tenant_module, "remove_tenant_skills", _remove_skills)
    return records


def _doc_row(doc_id, key, bucket):  # noqa: ANN001
    return (doc_id, key, bucket)


async def test_purge_clears_kb_documents_and_blobs(patched):
    tenant = uuid4()
    kb_id, doc_id = uuid4(), uuid4()
    doc = SimpleNamespace(id=doc_id)
    db = _FakeDB(
        rows={
            (KnowledgeBase, ("id",)): [(kb_id,)],
            (Document, ("id", "object_key", "object_bucket")): [_doc_row(doc_id, "t/kb/d/a.pdf", "bucket-a")],
        },
        gets={
            (Document, doc_id): doc,
            (KnowledgeBase, kb_id): SimpleNamespace(id=kb_id),
        },
    )

    await tenant_module.purge_tenant_data(db, tenant)

    assert patched.documents == [doc_id]
    assert patched.kbs == [kb_id]
    assert patched.storage.calls == [("t/kb/d/a.pdf", "bucket-a")]
    # 文档行与其衍生数据都得落到 db.delete
    assert doc in [obj for _, obj in db.deletes]


async def test_purge_skips_pending_and_empty_document_keys(patched):
    tenant, kb_id = uuid4(), uuid4()
    pending_id, empty_id = uuid4(), uuid4()
    db = _FakeDB(
        rows={
            (KnowledgeBase, ("id",)): [(kb_id,)],
            (Document, ("id", "object_key", "object_bucket")): [
                _doc_row(pending_id, "pending", "b"),
                _doc_row(empty_id, "", "b"),
            ],
        },
        gets={(KnowledgeBase, kb_id): SimpleNamespace(id=kb_id)},
    )

    await tenant_module.purge_tenant_data(db, tenant)

    assert patched.storage.calls == []


async def test_purge_cover_attachment_lookup_is_tenant_scoped(patched):
    """封面附件是逻辑引用；无租户过滤就会删到别家的 blob。"""
    tenant = uuid4()
    db = _FakeDB(rows={(MediaAsset, ("cover_attachment_id",)): [(uuid4(),)]})

    await tenant_module.purge_tenant_data(db, tenant)

    attachment_sql = db.select_sql(Attachment)
    cover_lookup = [sql for sql in attachment_sql if "agt_media_attachments.id IN" in sql or "IN (" in sql]
    assert cover_lookup, attachment_sql
    assert all("tenant_id" in sql for sql in cover_lookup)


async def test_purge_deduplicates_attachment_and_cover_blobs(patched):
    tenant = uuid4()
    cover_id = uuid4()
    db = _FakeDB(
        rows={
            (Attachment, ("object_bucket", "object_key")): [("b", "t/a.png"), ("b", "t/a.png")],
            (MediaAsset, ("cover_attachment_id",)): [(cover_id,)],
        },
    )

    await tenant_module.purge_tenant_data(db, tenant)

    # 两次 select 各回同一 key；去重后只下发一次
    assert patched.storage.calls == [("t/a.png", "b")]


async def test_purge_survives_object_storage_failure(patched, caplog):
    """blob 删失败不得让清库回滚 —— 否则该租户会永远删不掉。"""
    tenant, kb_id, doc_id = uuid4(), uuid4(), uuid4()
    patched.storage = _FakeStorage(fail_keys={"boom"})
    db = _FakeDB(
        rows={
            (KnowledgeBase, ("id",)): [(kb_id,)],
            (Document, ("id", "object_key", "object_bucket")): [_doc_row(doc_id, "boom", "b")],
        },
        gets={(KnowledgeBase, kb_id): SimpleNamespace(id=kb_id)},
    )

    with caplog.at_level("WARNING"):
        await tenant_module.purge_tenant_data(db, tenant)

    assert "可能残留 OSS blob" in caplog.text


async def test_purge_still_processes_remaining_blobs_after_one_failure(patched):
    tenant = uuid4()
    db = _FakeDB(rows={(Attachment, ("object_bucket", "object_key")): [("b", "bad"), ("b", "good")]})
    patched.storage = _FakeStorage(fail_keys={"bad"})

    await tenant_module.purge_tenant_data(db, tenant)

    assert [key for key, _ in patched.storage.calls] == ["bad", "good"]


async def test_purge_unlinks_a2a_refs_before_deleting_peers(patched):
    """A2A 引用表没有 tenant_id，别的租户可能引用本租户 Peer，必须先按 peer_id 清。"""
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    order = db.deleted_tables()
    peer_at = order.index("agt_a2a_peers")
    assert order.index("agt_agent_a2a_peer_refs") < peer_at
    assert order.index("agt_a2a_peer_bindings") < peer_at


async def test_purge_a2a_unlink_statement_filters_by_peer_subquery(patched):
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    deletes = {name: stmt for name, stmt in db.deletes if isinstance(stmt, Delete)}
    refs_sql = str(deletes["agt_agent_a2a_peer_refs"])
    assert "agt_a2a_peers.tenant_id" in refs_sql


async def test_purge_runs_cascade_hooks_per_resource(patched):
    tenant = uuid4()
    agent_id, flow_id = uuid4(), uuid4()
    db = _FakeDB(
        rows={
            (Agent, ("id",)): [(agent_id,)],
            (Flow, ("id",)): [(flow_id,)],
        },
        gets={(Agent, agent_id): SimpleNamespace(id=agent_id), (Flow, flow_id): SimpleNamespace(id=flow_id)},
    )

    await tenant_module.purge_tenant_data(db, tenant)

    assert patched.agents == [agent_id]
    assert patched.flows == [flow_id]
    assert patched.skills == [tenant]


async def test_purge_deletes_media_assets_before_attachments(patched):
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    order = db.deleted_tables()
    assert order.index("media_assets") < order.index("sys_attachments")
    assert order.index("media_assets") < order.index("sys_attachments")


async def test_purge_deletes_eval_children_before_parents(patched):
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    order = db.deleted_tables()
    assert order.index("eval_run_items") < order.index("eval_runs")
    assert order.index("eval_runs") < order.index("eval_cases")
    assert order.index("eval_cases") < order.index("eval_datasets")


async def test_purge_deletes_tag_bindings_before_tag_definitions(patched):
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    order = db.deleted_tables()
    assert order.index("tnt_entity_tag_bindings") < order.index("tnt_tags")


async def test_purge_clears_user_role_links_only_when_users_exist(patched):
    tenant = uuid4()
    user_id = uuid4()
    db = _FakeDB(
        rows={(User, ("id",)): [(user_id,)]},
        gets={(User, user_id): SimpleNamespace(id=user_id)},
    )

    await tenant_module.purge_tenant_data(db, tenant)

    assert "sys_user_roles" in db.deleted_tables()
    assert user_id in [getattr(obj, "id", None) for _, obj in db.deletes]


async def test_purge_skips_user_role_links_when_tenant_has_no_users(patched):
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    assert "sys_user_roles" not in db.deleted_tables()
    assert "sys_role_permissions" not in db.deleted_tables()


async def test_purge_clears_role_permissions_before_roles(patched):
    tenant = uuid4()
    role_id = uuid4()
    db = _FakeDB(rows={(Role, ("id",)): [(role_id,)]})

    await tenant_module.purge_tenant_data(db, tenant)

    order = db.deleted_tables()
    assert order.index("sys_role_permissions") < len(order) - 1 - order[::-1].index("sys_roles")


async def test_purge_never_touches_global_category_table(patched):
    """``sys_categories`` 是全平台字典，删租户不能连带清掉。"""
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    assert not any("categor" in name for name in db.deleted_tables())


async def test_purge_handles_missing_rows_gracefully(patched):
    """select 到 id 但 db.get 回 None（并发删除）：跳过而不是抛 AttributeError。"""
    tenant = uuid4()
    kb_id, agent_id, flow_id, doc_id = uuid4(), uuid4(), uuid4(), uuid4()
    db = _FakeDB(
        rows={
            (KnowledgeBase, ("id",)): [(kb_id,)],
            (Document, ("id", "object_key", "object_bucket")): [_doc_row(doc_id, None, None)],
            (Agent, ("id",)): [(agent_id,)],
            (Flow, ("id",)): [(flow_id,)],
        },
        gets={},
    )

    await tenant_module.purge_tenant_data(db, tenant)

    assert patched.documents == [doc_id]
    assert not any(name in {"Document", "KnowledgeBase", "Agent", "Flow"} for name in db.deleted_tables())


def test_object_refs_keeps_bucket_alongside_key():
    assert tenant_module._object_refs([("b1", "k")], [("b1", "k"), ("b2", "k")]) == {("b1", "k"), ("b2", "k")}


async def test_purge_does_not_delete_peer_refs_of_other_tables(patched):
    """守卫：清理面覆盖 Peer/绑定，但不该顺手删 Agent 表本身以外的图谱边。"""
    tenant = uuid4()
    db = _FakeDB(rows={})

    await tenant_module.purge_tenant_data(db, tenant)

    # A2aPeer 实例删除走 delete(Model) 批量，不应出现实例级 db.delete(A2aPeer)
    assert A2aPeer not in [type(obj) for _, obj in db.deletes]
    assert A2aPeerBinding not in [type(obj) for _, obj in db.deletes]
    assert AgentA2aPeerRef not in [type(obj) for _, obj in db.deletes]


def test_user_roles_and_role_permissions_tables_are_association_tables():
    """断言用到的两处关联表名，避免改名后 testing 静默失效。"""
    assert user_roles.name == "sys_user_roles"
    assert role_permissions.name == "sys_role_permissions"
