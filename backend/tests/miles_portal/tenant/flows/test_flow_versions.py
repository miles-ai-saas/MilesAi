"""流程版本服务（``flows/services/flow/versions.py``）：保存、恢复与发布。

覆盖点：
- 备注去空白 / 超列宽 400（``flow_versions.remark`` 为 String(255)，此前直接写库 → 500）
- 恢复历史版本是**拷贝另存**：不共享 ``graph_json`` 引用、不改指针、不删历史
- 恢复并发布只对草稿生效；不存在可达的「先保存」死分支
- 无版本时发布/取画布的可读错误
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.flow import FlowStatus
from miles_portal.tenant.flows.schemas.flow import FlowRestoreVersion, FlowSaveGraph
from miles_portal.tenant.flows.services.flow import versions as versions_mod
from miles_portal.tenant.flows.services.flow.versions import FlowVersionsMixin, _normalize_remark

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Version:
    def __init__(self, *, flow_id, version, graph_json, editor_id=None, remark=None):
        self.id = uuid4()
        self.flow_id = flow_id
        self.version = version
        self.graph_json = graph_json
        self.editor_id = editor_id
        self.remark = remark
        self.created_at = NOW


class _VersionRepo:
    def __init__(self, versions=None):
        self.rows = list(versions or [])
        self.create_calls = []

    async def create(self, **kwargs):
        self.create_calls.append(dict(kwargs))
        row = _Version(**kwargs)
        self.rows.append(row)
        return row

    async def get_version(self, flow_id, version):
        for row in self.rows:
            if row.flow_id == flow_id and row.version == version:
                return row
        return None

    async def list_versions(self, flow_id):
        return sorted([r for r in self.rows if r.flow_id == flow_id], key=lambda r: r.version, reverse=True)


class _Repo:
    def __init__(self, versions):
        self.versions = versions

    async def get_version(self, flow_id, version):
        return await self.versions.get_version(flow_id, version)

    async def list_versions(self, flow_id):
        return await self.versions.list_versions(flow_id)


class _DB:
    def __init__(self):
        self.flushes = 0
        self.refreshes = 0

    async def flush(self):
        self.flushes += 1

    async def refresh(self, _row):
        self.refreshes += 1


class _Ctx:
    def __init__(self):
        self.user_id = uuid4()
        self.tenant_id = uuid4()


class _Svc(FlowVersionsMixin):
    def __init__(self, flow):
        self._flow = flow
        self.db = _DB()
        self.ctx = _Ctx()
        self.version_repo = _VersionRepo()
        self.repo = _Repo(self.version_repo)

    async def _get_flow_or_raise(self, flow_id):
        if self._flow is None or flow_id != self._flow.id:
            raise NotFoundError("流程不存在")
        return self._flow

    def _to_out(self, flow, tags):
        return {"flow": flow, "tags": tags}


def _flow(*, current_version=0, status=FlowStatus.DRAFT):
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        name="流程",
        description=None,
        status=status,
        current_version=current_version,
        created_at=NOW,
    )


def _seed(svc, version, graph_json):
    row = _Version(flow_id=svc._flow.id, version=version, graph_json=graph_json)
    svc.version_repo.rows.append(row)
    return row


# ---------------------------------------------------------------- _normalize_remark


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("   ", None), ("  备注  ", "备注"), ("r" * 255, "r" * 255)],
)
def test_normalize_remark(raw, expected):
    assert _normalize_remark(raw) == expected


def test_normalize_remark_rejects_oversized():
    with pytest.raises(BadRequestError, match="255"):
        _normalize_remark("r" * 256)


# -------------------------------------------------------------------- save_graph


@pytest.mark.asyncio
async def test_save_graph_increments_version_and_records_editor():
    flow = _flow(current_version=0)
    svc = _Svc(flow)

    out = await svc.save_graph(flow.id, FlowSaveGraph(graph_json={"nodes": []}, remark="  初始  "))

    assert out.version == 1
    assert flow.current_version == 1
    assert svc.version_repo.create_calls[0] == {
        "flow_id": flow.id,
        "version": 1,
        "graph_json": {"nodes": []},
        "editor_id": svc.ctx.user_id,
        "remark": "初始",
    }


@pytest.mark.asyncio
async def test_save_graph_blank_remark_is_none():
    flow = _flow(current_version=3)
    svc = _Svc(flow)

    await svc.save_graph(flow.id, FlowSaveGraph(graph_json={}, remark="   "))

    assert svc.version_repo.create_calls[0]["remark"] is None
    assert flow.current_version == 4


@pytest.mark.asyncio
async def test_save_graph_rejects_oversized_remark_without_side_effects():
    flow = _flow(current_version=2)
    svc = _Svc(flow)

    with pytest.raises(BadRequestError, match="255"):
        await svc.save_graph(flow.id, FlowSaveGraph(graph_json={}, remark="r" * 256))

    assert svc.version_repo.create_calls == []
    assert flow.current_version == 2
    assert svc.db.flushes == 0


@pytest.mark.asyncio
async def test_save_graph_missing_flow_raises():
    svc = _Svc(_flow())

    with pytest.raises(NotFoundError, match="流程不存在"):
        await svc.save_graph(uuid4(), FlowSaveGraph(graph_json={}))


# ---------------------------------------------------------------- get / list


@pytest.mark.asyncio
async def test_get_current_graph_returns_current_version():
    flow = _flow(current_version=2)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})

    out = await svc.get_current_graph(flow.id)

    assert out.version == 2 and out.graph_json == {"v": 2}


@pytest.mark.asyncio
async def test_get_current_graph_without_version_raises():
    flow = _flow(current_version=0)
    svc = _Svc(flow)

    with pytest.raises(NotFoundError, match="尚无版本"):
        await svc.get_current_graph(flow.id)


@pytest.mark.asyncio
async def test_get_current_graph_missing_row_raises():
    flow = _flow(current_version=5)
    svc = _Svc(flow)

    with pytest.raises(NotFoundError, match="流程版本不存在"):
        await svc.get_current_graph(flow.id)


@pytest.mark.asyncio
async def test_list_versions_returns_desc_summaries():
    flow = _flow(current_version=2)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})

    out = await svc.list_versions(flow.id)

    assert [v.version for v in out] == [2, 1]
    assert out[0].created_at == NOW


@pytest.mark.asyncio
async def test_get_version_graph_returns_row_or_raises():
    flow = _flow(current_version=1)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})

    out = await svc.get_version_graph(flow.id, 1)
    assert out.graph_json == {"v": 1}

    with pytest.raises(NotFoundError, match="流程版本不存在"):
        await svc.get_version_graph(flow.id, 99)


# ---------------------------------------------------------------- restore_version


@pytest.mark.asyncio
async def test_restore_current_version_rejected():
    flow = _flow(current_version=2)
    svc = _Svc(flow)
    _seed(svc, 2, {"v": 2})

    with pytest.raises(BadRequestError, match="已是当前版本"):
        await svc.restore_version(flow.id, 2)

    assert svc.version_repo.create_calls == []


@pytest.mark.asyncio
async def test_restore_missing_version_raises():
    flow = _flow(current_version=1)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})

    with pytest.raises(NotFoundError, match="流程版本不存在"):
        await svc.restore_version(flow.id, 9)

    assert svc.version_repo.create_calls == []
    assert flow.current_version == 1


@pytest.mark.asyncio
async def test_restore_copies_graph_without_sharing_reference():
    """恢复是「拷贝另存」：新版本必须持有独立对象，否则后续编辑会污染历史版本。"""
    flow = _flow(current_version=2)
    svc = _Svc(flow)
    original = {"nodes": [{"id": "n1"}]}
    old = _seed(svc, 1, original)
    _seed(svc, 2, {"nodes": []})

    out = await svc.restore_version(flow.id, 1, None)

    assert out.version == 3
    assert flow.current_version == 3
    assert out.graph_json == original
    assert out.graph_json is not old.graph_json
    assert out.graph_json["nodes"] is not old.graph_json["nodes"]
    # 历史版本未被改动
    assert old.graph_json == {"nodes": [{"id": "n1"}]}
    # 默认备注
    assert svc.version_repo.create_calls[0]["remark"] == "恢复自 v1"


@pytest.mark.asyncio
async def test_restore_uses_custom_trimmed_remark_or_fallback_for_blank():
    flow = _flow(current_version=2)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})

    await svc.restore_version(flow.id, 1, FlowRestoreVersion(remark="  手动回滚  "))
    await svc.restore_version(flow.id, 1, FlowRestoreVersion(remark="   "))

    assert svc.version_repo.create_calls[0]["remark"] == "手动回滚"
    assert svc.version_repo.create_calls[1]["remark"] == "恢复自 v1"


@pytest.mark.asyncio
async def test_restore_publish_true_publishes_draft():
    flow = _flow(current_version=2, status=FlowStatus.DRAFT)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})

    await svc.restore_version(flow.id, 1, FlowRestoreVersion(publish=True))

    assert flow.status == FlowStatus.PUBLISHED
    assert flow.current_version == 3


@pytest.mark.asyncio
async def test_restore_publish_true_leaves_already_published():
    flow = _flow(current_version=2, status=FlowStatus.PUBLISHED)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})
    flushes_before = 0

    await svc.restore_version(flow.id, 1, FlowRestoreVersion(publish=True))

    assert flow.status == FlowStatus.PUBLISHED
    # 只有 _save_version 的那次 flush；不再额外改状态
    assert svc.db.flushes == flushes_before + 1


@pytest.mark.asyncio
async def test_restore_without_publish_keeps_draft():
    flow = _flow(current_version=2, status=FlowStatus.DRAFT)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})

    await svc.restore_version(flow.id, 1, FlowRestoreVersion(publish=False))

    assert flow.status == FlowStatus.DRAFT


@pytest.mark.asyncio
async def test_restore_oversized_remark_fails_before_state_change():
    flow = _flow(current_version=2, status=FlowStatus.DRAFT)
    svc = _Svc(flow)
    _seed(svc, 1, {"v": 1})
    _seed(svc, 2, {"v": 2})

    with pytest.raises(BadRequestError, match="255"):
        await svc.restore_version(flow.id, 1, FlowRestoreVersion(remark="r" * 256, publish=True))

    assert flow.current_version == 2
    assert flow.status == FlowStatus.DRAFT
    assert svc.version_repo.create_calls == []


# ------------------------------------------------------------------------ publish


@pytest.mark.asyncio
async def test_publish_without_version_rejected():
    flow = _flow(current_version=0, status=FlowStatus.DRAFT)
    svc = _Svc(flow)

    with pytest.raises(BadRequestError, match="请先保存流程图"):
        await svc.publish(flow.id)

    assert flow.status == FlowStatus.DRAFT


@pytest.mark.asyncio
async def test_publish_sets_status_and_loads_tags(monkeypatch):
    flow = _flow(current_version=1, status=FlowStatus.DRAFT)
    svc = _Svc(flow)
    tag_calls = {}

    async def _get_refs_map(db, ctx, entity_type, ids):
        tag_calls["args"] = (db, ctx, entity_type, ids)
        return {flow.id: [{"id": "t1", "name": "标签"}]}

    monkeypatch.setattr(versions_mod, "get_refs_map", _get_refs_map)

    out = await svc.publish(flow.id)

    assert flow.status == FlowStatus.PUBLISHED
    assert svc.db.flushes == 1 and svc.db.refreshes == 1
    assert tag_calls["args"][3] == {flow.id}
    assert out == {"flow": flow, "tags": [{"id": "t1", "name": "标签"}]}


@pytest.mark.asyncio
async def test_publish_without_tags_passes_empty_list(monkeypatch):
    flow = _flow(current_version=1, status=FlowStatus.DRAFT)
    svc = _Svc(flow)

    async def _get_refs_map(db, ctx, entity_type, ids):
        return {}

    monkeypatch.setattr(versions_mod, "get_refs_map", _get_refs_map)

    out = await svc.publish(flow.id)

    assert out["tags"] == []
