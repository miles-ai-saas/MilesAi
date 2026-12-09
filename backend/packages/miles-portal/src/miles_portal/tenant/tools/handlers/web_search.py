"""内置 web_search 工具：DuckDuckGo Instant Answer API。

免 API Key，适合企业内部知识/百科查询场景。
返回三部分：摘要（Abstract）、相关主题（RelatedTopics）、信息框（Infobox）。

DuckDuckGo 的返回结构并不稳定：
- ``RelatedTopics`` 既可能是词条列表，也可能是「分组」（``{"Name": ..., "Topics": [...]}``）；
- 整个响应偶尔是空列表 / 非对象，``Infobox.content`` 也可能不是对象列表。

历史实现直接 ``data.get(...)`` + ``topic.get(...)``，遇到上述形态会抛
``AttributeError``（非 ``httpx`` 异常，绕过 ``except``）直接 500 掉整个工具调用。
本模块统一做结构归一，任何「不是字典就当空」的降级都在这里收口。
"""

import httpx

from miles_core.url_security import validate_outbound_url

_DDG_API = "https://api.duckduckgo.com/"

#: 单次结果上限：防止调用方传 ``max_results=100000`` 把响应体撑爆。
MAX_RESULTS_LIMIT = 20


def _as_dict(value: object) -> dict:
    """非 dict 一律降级为空 dict（DDG 结构与文档不符时的唯一安全出口）。"""
    return value if isinstance(value, dict) else {}


def _iter_topic_entries(topics: object, *, depth: int = 0) -> list[dict]:
    """展平 ``RelatedTopics``：分组项递归下钻一层，非 dict 项跳过。"""
    if not isinstance(topics, list):
        return []
    out: list[dict] = []
    for topic in topics:
        item = _as_dict(topic)
        if not item:
            continue
        nested = item.get("Topics")
        if nested is not None and depth < 1:
            out.extend(_iter_topic_entries(nested, depth=depth + 1))
            continue
        out.append(item)
    return out


def clamp_max_results(value: object, *, default: int = 5) -> int:
    """把 ``max_results`` 收进 ``[1, MAX_RESULTS_LIMIT]``；非法输入退回默认值。"""
    try:
        n = int(value) if isinstance(value, (int, float, str)) else int(str(value))
    except (TypeError, ValueError):
        return default
    return max(1, min(n, MAX_RESULTS_LIMIT))


def search(query: str, max_results: int = 5) -> dict:
    """调用 DuckDuckGo Instant Answer API，返回摘要与相关主题。"""
    limit = clamp_max_results(max_results)
    validate_outbound_url(_DDG_API)
    try:
        resp = httpx.get(
            _DDG_API,
            params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        return {"error": f"搜索请求失败: {exc}", "results": []}

    if not isinstance(data, dict):
        # 合法 JSON 但形态不是对象：没有可用字段，按空结果返回而不是炸 500。
        return {"results": []}

    results: list[dict] = []

    abstract = str(data.get("AbstractText") or "").strip()
    if abstract:
        source = str(data.get("AbstractURL") or "")
        results.append({"title": str(data.get("Heading") or query), "snippet": abstract, "url": source})

    for topic in _iter_topic_entries(data.get("RelatedTopics")):
        if len(results) >= limit:
            break
        # 词条通常只有 ``Text``；纯分组项（``{"Name": ...}``）降级用 Name，避免整条丢失。
        text = str(topic.get("Text") or topic.get("Name") or "").strip()
        if text:
            results.append({"title": "", "snippet": text, "url": str(topic.get("FirstURL") or "")})

    infobox = _as_dict(data.get("Infobox"))
    if infobox and len(results) < limit:
        content_parts = []
        for raw_item in infobox.get("content") or []:
            item = _as_dict(raw_item)
            label = str(item.get("label") or "")
            value = str(item.get("value") or "")
            if label and value:
                content_parts.append(f"{label}: {value}")
        if content_parts:
            results.append(
                {
                    "title": str(_as_dict(infobox.get("meta")).get("value") or ""),
                    "snippet": "; ".join(content_parts),
                    "url": "",
                }
            )

    return {"results": results[:limit]}
