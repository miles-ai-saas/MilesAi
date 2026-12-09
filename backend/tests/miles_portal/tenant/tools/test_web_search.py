"""内置 web_search：DuckDuckGo 返回结构归一 + 上限收口 + 不阻塞事件循环。

回归背景：

1. DuckDuckGo 的 ``RelatedTopics`` 可能是「分组」形态（``{"Name":..., "Topics":[...]}``），
   也可能整体返回非对象 JSON。历史实现直接 ``data.get(...)`` / ``topic.get(...)``，
   抛出的 ``AttributeError`` 不属于 ``httpx`` 异常族，绕过 ``except`` 直接 500；
2. ``handle_web_search`` 用 ``int(params["max_results"])``，传 ``"abc"`` 就 500；
3. ``search`` 是同步 ``httpx``（超时 10s），在 ``async def`` 里直调会卡住整个事件循环。
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.tools.handlers import handlers as handlers_mod
from miles_portal.tenant.tools.handlers import web_search as mod
from miles_portal.tenant.tools.handlers.web_search import (
    MAX_RESULTS_LIMIT,
    clamp_max_results,
    search,
)


class _Resp:
    def __init__(self, payload, *, status: int = 200, exc: Exception | None = None):
        self._payload = payload
        self._exc = exc
        self.status_code = status

    def raise_for_status(self) -> None:
        if self._exc is not None:
            raise self._exc
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("boom", request=None, response=None)  # type: ignore[arg-type]

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def run_search(payload, *, query="退款政策", max_results=5):
    with (
        patch.object(mod, "validate_outbound_url"),
        patch.object(mod.httpx, "get", return_value=_Resp(payload)) as get,
    ):
        out = search(query, max_results=max_results)
    return out, get


# ── 正常形态 ───────────────────────────────────────────────────


def test_search_collects_abstract_topics_and_infobox():
    out, get = run_search(
        {
            "AbstractText": "  退款需在 7 天内申请  ",
            "AbstractURL": "https://example.com/refund",
            "Heading": "退款",
            "RelatedTopics": [
                {"Text": "  其它主题  ", "FirstURL": "https://example.com/a"},
                {"Name": "分组主题", "FirstURL": "https://example.com/b"},
            ],
            "Infobox": {"meta": {"value": "摘要"}, "content": [{"label": "时效", "value": "7 天"}]},
        }
    )

    assert out["results"] == [
        {"title": "退款", "snippet": "退款需在 7 天内申请", "url": "https://example.com/refund"},
        {"title": "", "snippet": "其它主题", "url": "https://example.com/a"},
        {"title": "", "snippet": "分组主题", "url": "https://example.com/b"},
        {"title": "摘要", "snippet": "时效: 7 天", "url": ""},
    ]
    assert get.call_args.kwargs["params"]["q"] == "退款政策"


def test_search_uses_query_as_fallback_title():
    out, _ = run_search({"AbstractText": "说明"})
    assert out["results"][0]["title"] == "退款政策"


def test_search_flattens_nested_topic_groups():
    out, _ = run_search({"RelatedTopics": [{"Name": "组", "Topics": [{"Text": "子主题一", "FirstURL": "u1"}, {"Text": "子主题二", "FirstURL": "u2"}]}]})
    assert [r["snippet"] for r in out["results"]] == ["子主题一", "子主题二"]


def test_search_stops_at_depth_limit():
    """三层嵌套不再下钻：超出深度的分组被当作普通项丢掉，不会无限递归。"""
    payload = {"RelatedTopics": [{"Topics": [{"Topics": [{"Text": "深层", "FirstURL": "u"}]}]}]}
    out, _ = run_search(payload)
    assert out["results"] == []


# ── 异常形态：不得 500 ──────────────────────────────────────────


def test_search_tolerates_non_object_json():
    out, _ = run_search(["不是对象"])
    assert out == {"results": []}


def test_search_tolerates_null_json():
    out, _ = run_search(None)
    assert out == {"results": []}


def test_search_skips_non_dict_topics_and_infobox():
    out, _ = run_search(
        {
            "RelatedTopics": ["字符串", 1, None, {"Text": "有效项", "FirstURL": "u"}],
            "Infobox": "不是对象",
        }
    )
    assert [r["snippet"] for r in out["results"]] == ["有效项"]


def test_search_skips_infobox_items_without_label_or_value():
    out, _ = run_search(
        {
            "Infobox": {
                "meta": "不是对象",
                "content": [{"label": "只有标签"}, {"value": "只有值"}, "字符串", {"label": "a", "value": "b"}],
            }
        }
    )
    assert out["results"] == [{"title": "", "snippet": "a: b", "url": ""}]


def test_search_returns_error_envelope_on_http_failure():
    with (
        patch.object(mod, "validate_outbound_url"),
        patch.object(mod.httpx, "get", side_effect=httpx.ConnectError("refused")),
    ):
        out = search("退款")
    assert out["results"] == []
    assert out["error"].startswith("搜索请求失败")


def test_search_returns_error_envelope_on_non_json_body():
    with (
        patch.object(mod, "validate_outbound_url"),
        patch.object(mod.httpx, "get", return_value=_Resp(ValueError("not json"))),
    ):
        out = search("退款")
    assert "搜索请求失败" in out["error"]


def test_search_returns_error_envelope_on_http_status():
    with (
        patch.object(mod, "validate_outbound_url"),
        patch.object(mod.httpx, "get", return_value=_Resp({}, status=429)),
    ):
        out = search("退款")
    assert out["results"] == []
    assert "搜索请求失败" in out["error"]


# ── 上限收口 ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (5, 5),
        ("7", 7),
        (None, 5),
        ("abc", 5),
        (0, 1),
        (-3, 1),
        (10**6, MAX_RESULTS_LIMIT),
        (1.9, 1),
    ],
)
def test_clamp_max_results(raw, expected):
    assert clamp_max_results(raw) == expected


def test_search_respects_max_results():
    payload = {"RelatedTopics": [{"Text": f"t{i}", "FirstURL": f"u{i}"} for i in range(10)]}
    out, _ = run_search(payload, max_results=3)
    assert len(out["results"]) == 3


def test_search_abstract_counts_toward_limit():
    out, _ = run_search({"AbstractText": "说明", "RelatedTopics": [{"Text": "主题"}]}, max_results=1)
    assert out["results"] == [{"title": "退款政策", "snippet": "说明", "url": ""}]


# ── handler ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handler_requires_query():
    with pytest.raises(BadRequestError, match="需要 query 参数"):
        await handlers_mod.handle_web_search({})


@pytest.mark.asyncio
async def test_handler_accepts_q_alias_and_clamps_max_results():
    seen: dict = {}

    def fake_search(query: str, max_results: int = 5):
        seen["args"] = (query, max_results)
        return {"results": []}

    with patch.object(handlers_mod, "search", fake_search):
        out = await handlers_mod.handle_web_search({"q": "退款", "max_results": "abc"})

    assert out == {"results": []}
    assert seen["args"] == ("退款", 5)


@pytest.mark.asyncio
async def test_handler_coerces_non_string_query():
    seen: dict = {}

    def fake_search(query: str, max_results: int = 5):
        seen["query"] = query
        return {"results": []}

    with patch.object(handlers_mod, "search", fake_search):
        await handlers_mod.handle_web_search({"query": 2026, "max_results": 2})

    assert seen["query"] == "2026"
