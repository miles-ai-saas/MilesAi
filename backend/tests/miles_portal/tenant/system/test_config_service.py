"""系统配置服务（``system/services/config.py``）：定义合并、写入校验与运行时预览。

两类真实缺陷的回归：
1. ``runtime_info`` 用 ``getattr(settings, "embedding_model", None)`` 取了一个**不存在的
   字段**（实际叫 ``embedding_model_name``），运行时信息里默认向量模型恒为空且无任何
   报错。
2. ``upsert_config`` 直接把用户输入的 ``key`` / ``description`` 写进 ``String(128)`` /
   ``String(255)`` 列，超长由 DB 抛 DataError → 500；空 key 也无校验。
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.system.services import config as config_mod
from miles_portal.tenant.system.services.config import (
    CONFIG_DEFINITIONS,
    SystemConfigService,
    _format_component_status,
)

TENANT = uuid4()


class _Ctx:
    tenant_id = TENANT
    user_id = uuid4()
    is_superuser = True


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _Row:
    def __init__(self, key, value, description=None, is_encrypted=False):
        self.key = key
        self.value = value
        self.description = description
        self.is_encrypted = is_encrypted


class _DB:
    def __init__(self, *, rows=None, scalar_row=None):
        self.rows = rows or []
        self.scalar_row = scalar_row
        self.added = []
        self.flushes = 0
        self.refreshes = 0
        self.last_stmt = None

    async def execute(self, stmt):
        self.last_stmt = stmt
        return _Result(self.rows)

    async def scalar(self, stmt):
        self.last_stmt = stmt
        return self.scalar_row

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        # 真实 ORM 的列默认值（is_encrypted=False）在 flush 时落库
        for row in self.added:
            if getattr(row, "is_encrypted", None) is None:
                row.is_encrypted = False
        self.flushes += 1

    async def refresh(self, _row):
        self.refreshes += 1


# ------------------------------------------------------------ _format_component_status


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "ok"),
        (False, "unavailable"),
        ({"status": "degraded"}, "degraded"),
        ({"latency_ms": 5}, "{'latency_ms': 5}"),  # dict 无 status 时保持原样可读
        ("ok", "ok"),
    ],
)
def test_format_component_status(value, expected):
    assert _format_component_status(value) == expected


# --------------------------------------------------------------- list_definitions


@pytest.mark.asyncio
async def test_list_definitions_merges_defaults_and_stored_values():
    stored_num = _Row("rag.default_chunk_size", {"value": 1024})
    stored_dict = _Row("ingest.max_file_mb", {"limit": 10})  # 无 "value" 包裹
    svc = SystemConfigService(_DB(rows=[stored_num, stored_dict]), _Ctx())  # type: ignore[arg-type]

    out = await svc.list_definitions()

    by_key = {d.key: d for d in out}
    assert [d.key for d in out] == [d["key"] for d in CONFIG_DEFINITIONS]
    assert by_key["rag.default_chunk_size"].default_value == 1024
    assert by_key["rag.default_chunk_size"].value_type == "number"
    assert by_key["ingest.max_file_mb"].default_value == {"limit": 10}
    assert by_key["ingest.max_file_mb"].value_type == "string"
    # 未入库项回落定义默认值
    overlap = by_key["rag.default_chunk_overlap"]
    assert overlap.default_value == 50 and overlap.value_type == "number"
    assert overlap.label and overlap.category and overlap.description


@pytest.mark.asyncio
async def test_list_definitions_bool_is_not_reported_as_number(monkeypatch):
    """``bool`` 是 ``int`` 子类；开关值曾被判成 number。"""
    monkeypatch.setattr(
        config_mod,
        "CONFIG_DEFINITIONS",
        [{"key": "feature.x", "label": "开关", "category": "特性", "description": "", "default_value": True}],
    )
    svc = SystemConfigService(_DB(), _Ctx())  # type: ignore[arg-type]

    out = await svc.list_definitions()

    assert out[0].default_value is True
    assert out[0].value_type == "string"


# ------------------------------------------------------------------- list_configs


@pytest.mark.asyncio
async def test_list_configs_maps_rows():
    rows = [
        _Row("a.key", {"value": 1}, description="d1", is_encrypted=False),
        _Row("b.key", {"value": "x"}, description=None, is_encrypted=True),
    ]
    svc = SystemConfigService(_DB(rows=rows), _Ctx())  # type: ignore[arg-type]

    out = await svc.list_configs()

    assert [c.key for c in out] == ["a.key", "b.key"]
    assert out[1].is_encrypted is True
    assert out[1].description is None


# ------------------------------------------------------------------ upsert_config


@pytest.mark.asyncio
async def test_upsert_updates_existing_row():
    row = _Row("rag.default_chunk_size", {"value": 500}, description="旧说明")
    db = _DB(scalar_row=row)
    svc = SystemConfigService(db, _Ctx())  # type: ignore[arg-type]
    body = SimpleNamespace(value={"value": 800}, description="新说明")

    out = await svc.upsert_config("  rag.default_chunk_size  ", body)

    assert row.value == {"value": 800}
    assert row.description == "新说明"
    assert out.key == "rag.default_chunk_size"
    assert not db.added
    assert db.flushes == 1 and db.refreshes == 1


@pytest.mark.asyncio
async def test_upsert_keeps_description_when_not_provided():
    row = _Row("k", {"value": 1}, description="保留")
    svc = SystemConfigService(_DB(scalar_row=row), _Ctx())  # type: ignore[arg-type]

    await svc.upsert_config("k", SimpleNamespace(value={"value": 2}, description=None))

    assert row.description == "保留"


@pytest.mark.asyncio
async def test_upsert_creates_row_with_wrapped_non_dict_value():
    """``value`` 非 dict 时包装成 ``{"value": ...}``（保留历史契约，防已存数据丢失）。"""
    db = _DB(scalar_row=None)
    svc = SystemConfigService(db, _Ctx())  # type: ignore[arg-type]

    out = await svc.upsert_config("plain.key", SimpleNamespace(value=42, description="说明"))

    assert len(db.added) == 1
    created = db.added[0]
    assert created.key == "plain.key"
    assert created.value == {"value": 42}
    assert created.description == "说明"
    assert out.value == {"value": 42}
    assert db.flushes == 1 and db.refreshes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_key", ["", "   ", "k" * 129])
async def test_upsert_rejects_invalid_key(bad_key):
    """列宽 String(128)，空 key 也非法 —— 应在写入前 400。"""
    db = _DB(rows=[])

    with pytest.raises(BadRequestError):
        await SystemConfigService(db, _Ctx()).upsert_config(  # type: ignore[arg-type]
            bad_key, SimpleNamespace(value={"value": 1}, description=None)
        )
    assert db.last_stmt is None, "非法 key 不应触达数据库"


@pytest.mark.asyncio
async def test_upsert_accepts_max_length_key():
    db = _DB(scalar_row=None)
    key = "k" * 128

    out = await SystemConfigService(db, _Ctx()).upsert_config(  # type: ignore[arg-type]
        key, SimpleNamespace(value={"value": 1}, description=None)
    )

    assert out.key == key


@pytest.mark.asyncio
async def test_upsert_rejects_oversized_description():
    db = _DB(scalar_row=None)

    with pytest.raises(BadRequestError, match="配置说明"):
        await SystemConfigService(db, _Ctx()).upsert_config(  # type: ignore[arg-type]
            "k", SimpleNamespace(value={"value": 1}, description="d" * 256)
        )
    assert db.last_stmt is None


@pytest.mark.asyncio
async def test_upsert_accepts_max_length_description():
    db = _DB(scalar_row=None)
    desc = "d" * 255

    out = await SystemConfigService(db, _Ctx()).upsert_config(  # type: ignore[arg-type]
        "k", SimpleNamespace(value={"value": 1}, description=desc)
    )

    assert out.description == desc


# ------------------------------------------------------------------ runtime_info


def _settings():
    return SimpleNamespace(
        database_url="postgresql://u:p@h/db",
        redis_url="redis://h/0",
        object_storage_backend="s3",
        object_storage_endpoint="minio:9000",
        object_storage_bucket="bkt",
        vector_store_backend="weaviate",
        weaviate_url="http://weaviate",
        celery_broker_url="redis://h/1",
        embedding_model_name="BAAI/bge-base-zh-v1.5",
    )


@pytest.mark.asyncio
async def test_runtime_info_masks_endpoints_and_reports_embedding(monkeypatch):
    async def _health():
        return {"components": {"postgres": True, "redis": False, "object_storage": {"status": "skipped"}}}

    monkeypatch.setattr(config_mod, "collect_health_status", _health)
    monkeypatch.setattr(config_mod, "get_settings", _settings)

    out = await SystemConfigService(_DB(), _Ctx()).runtime_info()  # type: ignore[arg-type]

    assert out.components == {"postgres": "ok", "redis": "unavailable", "object_storage": "skipped"}
    assert out.settings_preview["database_url"] == "***"
    assert out.settings_preview["redis_url"] == "***"
    assert out.settings_preview["celery_broker"] == "***"
    assert out.settings_preview["object_storage_bucket"] == "bkt"
    assert out.settings_preview["weaviate_url"] == "http://weaviate"
    # 回归：字段名是 embedding_model_name，不是 embedding_model
    assert out.settings_preview["default_embedding"] == "BAAI/bge-base-zh-v1.5"


@pytest.mark.asyncio
async def test_runtime_info_missing_urls_are_none(monkeypatch):
    async def _health():
        return {"components": {}}

    settings = _settings()
    settings.database_url = ""
    settings.redis_url = None
    settings.celery_broker_url = None
    settings.embedding_model_name = None
    monkeypatch.setattr(config_mod, "collect_health_status", _health)
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

    out = await SystemConfigService(_DB(), _Ctx()).runtime_info()  # type: ignore[arg-type]

    assert out.settings_preview["database_url"] is None
    assert out.settings_preview["redis_url"] is None
    assert out.settings_preview["celery_broker"] is None
    assert out.settings_preview["default_embedding"] is None
    assert out.components == {}
