"""自定义 HTTP 工具的执行护栏（``invoke/custom.py``）。

工具 ``config`` 是运营台/画布/LLM 写进 JSONB 的自由结构：
``timeout`` 可能是 ``"15s"``、``headers`` 可能是列表、``body_exclude`` 可能是字符串、
``method`` 可能是 ``"GET /x"``。历史实现逐项裸转换/裸迭代，一个写错的字段就让整个
工具调用 500；目标不可达时 httpx 原文也会直接冒成 500。本文件钉住收敛契约。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from miles_common.exceptions import AppError, BadRequestError
from miles_portal.tenant.tools.invoke import custom as mod

URL = "https://api.example.com/hook"
_SCHEMA = [
    {"name": "q", "type": "string", "required": False},
    {"name": "keep", "type": "string", "required": False},
]
#: ``validate_tool_params`` 只保留 schema 声明的键，故 body 断言需同时声明 ``keep``。


def _tool(config: dict | None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), slug="my-http", parameters=_SCHEMA, config=config)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        text: str = "ok",
        content_type: str = "application/json",
        json_data: object = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = {"content-type": content_type}
        self._json = json_data

    def json(self) -> object:
        if isinstance(self._json, Exception):
            raise self._json
        return self._json


class _FakeClient:
    def __init__(self, *, error: Exception | None = None, response: _FakeResponse | None = None) -> None:
        self.init_kwargs: dict = {}
        self.error = error
        self.response = response or _FakeResponse()
        self.calls: list[dict] = []

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, url: str, **kwargs) -> _FakeResponse:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        if self.error is not None:
            raise self.error
        return self.response

    async def request(self, method: str, url: str, **kwargs) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.error is not None:
            raise self.error
        return self.response


def _patch_client(monkeypatch, client: _FakeClient) -> _FakeClient:  # noqa: ANN001
    def factory(**kwargs: object) -> _FakeClient:
        client.init_kwargs = dict(kwargs)
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", factory)
    return client


# --------------------------------------------------------------------------- #
# 配置收敛（纯函数）
# --------------------------------------------------------------------------- #


def test_render_headers_tolerates_non_mapping_config() -> None:
    """``headers`` 写成列表时 ``.items()`` 会直接 AttributeError。"""
    assert mod._render_headers({"headers": ["x"]}, {}) == {}


def test_render_headers_skips_empty_bearer_and_applies_template() -> None:
    out = mod._render_headers(
        {"headers": {"Authorization": "Bearer {{token}}", "X-Empty": " ", "X-Id": "{{token}}"}},
        {"token": ""},
    )
    assert out == {}

    out = mod._render_headers({"headers": {"Authorization": "Bearer {{token}}", "X-Id": "{{id}}"}}, {"token": "t", "id": 7})
    assert out == {"Authorization": "Bearer t", "X-Id": "7"}


def test_body_exclude_string_does_not_split_into_chars() -> None:
    """字符串曾被 ``set()`` 逐字符展开，导致 ``q`` 被意外排除。"""
    assert mod._json_body({"body_exclude": "secret"}, {"q": "1", "secret": "x"}) == {"q": "1"}
    assert mod._json_body({"body_exclude": ["secret"]}, {"q": "1"}) == {"q": "1"}


def test_body_exclude_dirty_values_are_ignored() -> None:
    assert mod._json_body({"body_exclude": {"a": 1}}, {"a": 1}) == {"a": 1}
    assert mod._json_body({"body_exclude": 42}, {"a": 1}) == {"a": 1}


def test_query_params_supports_string_and_disabled_switch() -> None:
    assert mod._query_params({"send_query_params": False}, {"q": "1"}) is None
    assert mod._query_params({"send_query_params": "false"}, {"q": "1"}) is None
    assert mod._query_params({"query_include": "q"}, {"q": "1", "x": "2"}) == {"q": "1"}
    assert mod._query_params({"query_include": ["q"]}, {"q": "1", "x": "2"}) == {"q": "1"}
    assert mod._query_params({}, {"q": "1"}) == {"q": "1"}


# --------------------------------------------------------------------------- #
# invoke_custom_http
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_missing_url_is_400() -> None:
    with pytest.raises(BadRequestError, match="未配置 url"):
        await mod.invoke_custom_http(_tool({"url": ""}), {})


@pytest.mark.asyncio
async def test_dirty_method_is_400(monkeypatch) -> None:  # noqa: ANN001
    client = _patch_client(monkeypatch, _FakeClient())

    with pytest.raises(BadRequestError, match="method"):
        await mod.invoke_custom_http(_tool({"url": URL, "method": "GET /etc/passwd"}), {})
    assert client.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected"), [("15s", 15.0), (0, 1.0), (9999, 60.0), ("3.5", 3.5)])
async def test_timeout_is_coerced_and_clamped(monkeypatch, raw: object, expected: float) -> None:  # noqa: ANN001
    client = _patch_client(monkeypatch, _FakeClient())

    await mod.invoke_custom_http(_tool({"url": URL, "timeout_sec": raw}), {})

    assert client.init_kwargs["timeout"] == expected


@pytest.mark.asyncio
async def test_timeout_falls_back_to_legacy_key(monkeypatch) -> None:  # noqa: ANN001
    client = _patch_client(monkeypatch, _FakeClient())

    await mod.invoke_custom_http(_tool({"url": URL, "timeout": 7}), {})

    assert client.init_kwargs["timeout"] == 7.0


@pytest.mark.asyncio
async def test_get_uses_query_params(monkeypatch) -> None:  # noqa: ANN001
    client = _patch_client(monkeypatch, _FakeClient())

    out = await mod.invoke_custom_http(_tool({"url": URL, "method": "get"}), {"q": "hi"})

    assert out == {"status_code": 200, "body": "ok"}
    call = client.calls[0]
    assert call["method"] == "GET"
    assert call["params"] == {"q": "hi"}
    assert "json" not in call


@pytest.mark.asyncio
async def test_post_sends_json_body_with_exclusions(monkeypatch) -> None:  # noqa: ANN001
    client = _patch_client(monkeypatch, _FakeClient())

    await mod.invoke_custom_http(_tool({"url": URL, "body_exclude": "q"}), {"q": "1", "keep": "2"})

    call = client.calls[0]
    assert call["method"] == "POST"
    assert call["json"] == {"keep": "2"}


@pytest.mark.asyncio
async def test_non_json_body_mode_sends_no_body(monkeypatch) -> None:  # noqa: ANN001
    client = _patch_client(monkeypatch, _FakeClient())

    await mod.invoke_custom_http(_tool({"url": URL, "body_mode": "raw"}), {"q": "1"})

    assert "json" not in client.calls[0]


@pytest.mark.asyncio
async def test_outbound_failure_maps_to_502(monkeypatch) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient(error=httpx.ConnectError("boom")))

    with pytest.raises(AppError) as excinfo:
        await mod.invoke_custom_http(_tool({"url": URL}), {})

    assert excinfo.value.status_code == 502
    assert "连接失败" in excinfo.value.message


@pytest.mark.asyncio
async def test_response_path_extracts_json(monkeypatch) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient(response=_FakeResponse(json_data={"data": {"items": [1, 2]}})))

    out = await mod.invoke_custom_http(_tool({"url": URL, "response_path": "data.items"}), {})

    assert out["extracted"] == [1, 2]


@pytest.mark.asyncio
async def test_response_path_failure_keeps_body_and_warns(monkeypatch, caplog) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient(response=_FakeResponse(json_data={"data": {}})))

    out = await mod.invoke_custom_http(_tool({"url": URL, "response_path": "data.missing"}), {})

    assert out["body"] == "ok"
    assert "extracted" not in out
    assert "response_path" in caplog.text


@pytest.mark.asyncio
async def test_response_path_ignored_for_non_json(monkeypatch) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient(response=_FakeResponse(content_type="text/html", json_data={"a": 1})))

    out = await mod.invoke_custom_http(_tool({"url": URL, "response_path": "a"}), {})

    assert "extracted" not in out


@pytest.mark.asyncio
async def test_response_body_is_truncated(monkeypatch) -> None:  # noqa: ANN001
    _patch_client(monkeypatch, _FakeClient(response=_FakeResponse(text="x" * 9000)))

    out = await mod.invoke_custom_http(_tool({"url": URL}), {})

    assert len(out["body"]) == mod.MAX_RESPONSE_CHARS


@pytest.mark.asyncio
async def test_non_dict_config_is_treated_as_empty() -> None:
    """``config`` 被写成列表时 ``.get`` 会 AttributeError。"""
    with pytest.raises(BadRequestError, match="未配置 url"):
        await mod.invoke_custom_http(_tool(["url"]), {})  # type: ignore[arg-type]
