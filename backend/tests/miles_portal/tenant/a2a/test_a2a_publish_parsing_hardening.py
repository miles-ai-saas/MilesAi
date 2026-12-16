"""A2A 发布技能条目与入站 parts 解析的边界加固测试。

修复回归：
1. ``server_publish._bound_skill_entries`` 对 ``UUID(raw)`` 仅捕获 ``ValueError``；
   config 里混入非字符串项（如数字 / dict）时 ``UUID(...)`` 抛 ``TypeError`` → 500。
2. ``inbound_parts._decode_data_uri`` 注释声称对无 ``;base64`` 的 data URL 做百分号
   解码，实际却把 payload 原样按 UTF-8 返回（``hello%20world`` 不解码）。
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.a2a import inbound_parts as pure
from miles_portal.tenant.a2a.services import server as server_facade
from miles_portal.tenant.a2a.services import server_publish as publish

PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")


# ------------------------------------------------- _bound_skill_entries


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return list(self._rows)


class _DB:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.execute_calls = []

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _Result(self.rows)


def _agent(**over):
    cfg = over.pop("config", {})
    data = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        name="Agent",
        description="D",
        config=cfg,
        agent_type=None,
        status=None,
        deleted_at=None,
    )
    for k, v in over.items():
        setattr(data, k, v)
    return data


@pytest.mark.asyncio
async def test_bound_skill_entries_empty_config_skips_query():
    db = _DB()
    assert await publish._bound_skill_entries(db, _agent()) == []
    assert db.execute_calls == []


@pytest.mark.asyncio
async def test_bound_skill_entries_skips_invalid_ids_including_non_string():
    """修复前：config 中同含合法 UUID 与数字/对象时，UUID(raw) 抛 TypeError → 500。"""
    sid = uuid4()
    db = _DB(
        rows=[
            SimpleNamespace(slug="faq", name="FAQ", description=None),
            SimpleNamespace(slug="ops", name="Ops", description="运维"),
        ]
    )
    agent = _agent(config={"skill_ids": [str(sid), 123, {"bad": True}]})

    out = await publish._bound_skill_entries(db, agent)

    assert [row["id"] for row in out] == ["skill:faq", "skill:ops"]
    assert out[0]["description"] == ""
    assert out[1]["description"] == "运维"
    assert out[0]["tags"] == []


@pytest.mark.asyncio
async def test_bound_skill_entries_all_invalid_skips_query():
    db = _DB()
    agent = _agent(config={"skill_ids": ["not-a-uuid", 42]})

    assert await publish._bound_skill_entries(db, agent) == []
    assert db.execute_calls == []


@pytest.mark.asyncio
async def test_bound_skill_entries_queries_only_tenant_active_non_deleted():
    sid = uuid4()
    db = _DB(rows=[])
    agent = _agent(config={"skill_ids": [str(sid)]})

    await publish._bound_skill_entries(db, agent)

    sql = str(db.execute_calls[0])
    assert "skill_packages.tenant_id =" in sql
    assert "skill_packages.is_active IS true" in sql
    assert "deleted_at IS NULL" in sql


@pytest.mark.asyncio
async def test_build_public_agent_card_includes_bound_skills(monkeypatch):
    agent = _agent(id=uuid4(), name="客服", description="D")
    monkeypatch.setattr(
        server_facade,
        "_bound_skill_entries",
        AsyncMock(return_value=[{"id": "skill:faq", "name": "FAQ", "description": "", "tags": []}]),
    )

    card = await publish.build_public_agent_card(_DB(), agent, base_url="https://x")

    assert [s["id"] for s in card["skills"]] == ["skill:faq"]


# ----------------------------------------------------- _decode_base64_payload


def test_decode_base64_payload_rejects_empty():
    with pytest.raises(BadRequestError, match="为空"):
        pure._decode_base64_payload("   ", where="where")


def test_decode_base64_payload_rejects_too_large_string(monkeypatch):
    monkeypatch.setattr(pure, "MAX_INBOUND_FILE_BYTES", 8)
    with pytest.raises(BadRequestError, match="过大"):
        pure._decode_base64_payload("A" * 100, where="where")


def test_decode_base64_payload_rejects_invalid_base64():
    with pytest.raises(BadRequestError, match="不是合法的 base64"):
        pure._decode_base64_payload("a", where="where")


def test_decode_base64_payload_rejects_decoded_too_large(monkeypatch):
    monkeypatch.setattr(pure, "MAX_INBOUND_FILE_BYTES", 4)
    payload = base64.b64encode(b"123456").decode("ascii")
    with pytest.raises(BadRequestError, match="过大"):
        pure._decode_base64_payload(payload, where="where")


def test_decode_base64_payload_rejects_decoded_empty():
    with pytest.raises(BadRequestError, match="解码后为空"):
        pure._decode_base64_payload("====", where="where")


# ---------------------------------------------------------- _decode_data_uri


def test_decode_data_uri_rejects_malformed():
    with pytest.raises(BadRequestError, match="格式非法"):
        pure._decode_data_uri("data:image/png;base64")


def test_decode_data_uri_percent_decodes_non_base64_payload():
    """修复回归：此前 ``hello%20world`` 原样返回。"""
    data, mime = pure._decode_data_uri("data:text/plain,hello%20world")

    assert data == b"hello world"
    assert mime == "text/plain"


def test_decode_data_uri_base64_marker_decodes():
    data, mime = pure._decode_data_uri(f"data:image/png;base64,{PNG_B64}")
    assert data.startswith(b"\x89PNG")
    assert mime == "image/png"


def test_decode_data_uri_without_mime_returns_none():
    data, mime = pure._decode_data_uri("data:,%20hi")
    assert data == b" hi"
    assert mime is None


def test_decode_data_uri_percent_oversize(monkeypatch):
    monkeypatch.setattr(pure, "MAX_INBOUND_FILE_BYTES", 4)
    with pytest.raises(BadRequestError, match=r"file.uri 过大"):
        pure._decode_data_uri("data:text/plain,hello")


def test_decode_data_uri_percent_empty():
    with pytest.raises(BadRequestError, match=r"file.uri data URL 为空"):
        pure._decode_data_uri("data:text/plain,")


# ------------------------------------------------------------ _parse_file_part


def test_parse_file_part_requires_object():
    with pytest.raises(BadRequestError, match="必须是对象"):
        pure._parse_file_part({"kind": "file", "file": "x"}, index=0)


def test_parse_file_part_defaults_name_and_mime_and_accepts_mime_type_snake():
    part = {
        "file": {
            "mime_type": "image/png",
            "bytes": PNG_B64,
        }
    }
    out = pure._parse_file_part(part, index=3)

    assert out.filename == "a2a-part-3"
    assert out.mime_type == "image/png"
    assert out.content.startswith(b"\x89PNG")


def test_parse_file_part_data_uri_mime_overrides_declared():
    part = {
        "kind": "file",
        "file": {
            "name": "a.png",
            "mimeType": "application/octet-stream",
            "uri": f"data:image/png;base64,{PNG_B64}",
        },
    }
    out = pure._parse_file_part(part, index=0)

    assert out.mime_type == "image/png"


def test_parse_file_part_requires_bytes_or_uri():
    with pytest.raises(BadRequestError, match="须提供 bytes 或 data: uri"):
        pure._parse_file_part({"kind": "file", "file": {"name": "a.png", "mimeType": "image/png"}}, index=0)


def test_parse_file_part_rejects_disallowed_type():
    part = {
        "kind": "file",
        "file": {
            "name": "evil.exe",
            "mimeType": "application/x-msdownload",
            "bytes": base64.b64encode(b"MZ").decode("ascii"),
        },
    }
    with pytest.raises(BadRequestError, match="不支持的文件类型"):
        pure._parse_file_part(part, index=1)


# ---------------------------------------------------------- _serialize_data_part


def test_serialize_data_part_handles_str_and_truncates(monkeypatch):
    assert pure._serialize_data_part("  hi  ", index=0) == "hi"

    monkeypatch.setattr(pure, "MAX_DATA_PART_CHARS", 5)
    assert pure._serialize_data_part("abcdefgh", index=0) == "abcd…"


def test_serialize_data_part_serializes_non_string():
    assert pure._serialize_data_part({"a": 1}, index=0) == '{"a": 1}'
    assert pure._serialize_data_part(None, index=0) == "null"


def test_serialize_data_part_rejects_empty_and_unserializable():
    with pytest.raises(BadRequestError, match="为空"):
        pure._serialize_data_part("   ", index=0)

    circular: dict = {}
    circular["self"] = circular
    with pytest.raises(BadRequestError, match="无法序列化"):
        pure._serialize_data_part(circular, index=0)


# ------------------------------------------------------------ parse_inbound_parts


def test_parse_inbound_parts_requires_message_and_parts_list():
    with pytest.raises(BadRequestError, match="缺少 message"):
        pure.parse_inbound_parts({})

    with pytest.raises(BadRequestError, match="必须是数组"):
        pure.parse_inbound_parts({"message": {"parts": "nope"}})


def test_parse_inbound_parts_skips_non_dict_and_unknown_kind():
    parsed = pure.parse_inbound_parts({"message": {"parts": [123, {"kind": "text", "text": "hi"}, {"foo": "bar"}]}})
    assert parsed.texts == ["hi"]


def test_parse_inbound_parts_infers_kind_from_fields():
    parsed = pure.parse_inbound_parts(
        {
            "message": {
                "parts": [
                    {"text": "推断文本"},
                    {"data": "推断数据"},
                    {"file": {"name": "a.png", "mimeType": "image/png", "bytes": PNG_B64}},
                ]
            }
        }
    )
    assert parsed.texts == ["推断文本"]
    assert parsed.data_texts == ["推断数据"]
    assert len(parsed.files) == 1


def test_parse_inbound_parts_data_part_without_data_key_rejected():
    with pytest.raises(BadRequestError, match="缺少 data 字段"):
        pure.parse_inbound_parts({"message": {"parts": [{"kind": "data"}]}})


def test_parse_inbound_parts_limits_file_count(monkeypatch):
    monkeypatch.setattr(pure, "MAX_INBOUND_FILES", 1)
    file_part = {"kind": "file", "file": {"name": "a.png", "mimeType": "image/png", "bytes": PNG_B64}}
    with pytest.raises(BadRequestError, match="file parts 过多"):
        pure.parse_inbound_parts({"message": {"parts": [file_part, file_part]}})


def test_parse_inbound_parts_ignores_blank_text_only():
    with pytest.raises(BadRequestError, match="没有可用"):
        pure.parse_inbound_parts({"message": {"parts": [{"kind": "text", "text": "   "}]}})


def test_compose_inbound_query_appends_non_image_notes():
    parsed = pure.ParsedInboundParts(
        texts=["看"],
        data_texts=["{}"],
        files=[pure.InboundFileBytes("a.pdf", "application/pdf", b"x")],
    )

    query = pure.compose_inbound_query(parsed, non_image_notes=["[附件] a.pdf"])

    assert query == "看\n[结构化数据]\n{}\n[附件] a.pdf"
