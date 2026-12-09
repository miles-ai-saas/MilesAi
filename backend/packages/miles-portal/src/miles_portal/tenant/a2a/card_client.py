"""
拉取 A2A Agent Card（``/.well-known/agent-card.json``）。

流程
----
``A2aPeerService.sync`` → ``resolve_agent_card_url`` → ``fetch_agent_card``
→ 写入 ``A2aPeer.agent_card_json``，供 ``invoke_a2a_peer`` 解析 RPC 端点。

``additionalInterfaces``（0.3）/ ``supportedInterfaces``（v1.0）里的 ``url`` / ``base_url`` 决定
``client._pick_rpc_url`` 能否真实 HTTP 调用。
"""

from urllib.parse import urljoin, urlparse

import httpx

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.a2a.client import build_auth_headers

WELL_KNOWN_CARD = "/.well-known/agent-card.json"


def resolve_agent_card_url(base_or_card_url: str) -> str:
    """把用户填写的根地址或 Card URL 规范化为标准 Agent Card 地址。

    缺协议时补 ``https://``；已是 ``agent-card.json`` 或 ``/.well-known/`` 路径时
    原样返回（去除 query），否则拼接 ``WELL_KNOWN_CARD``。空或非法地址抛
    ``BadRequestError``。
    """
    raw = (base_or_card_url or "").strip()
    if not raw:
        raise BadRequestError("请填写外部 Agent 根地址或 Agent Card URL")
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        raise BadRequestError("无效的 URL")
    path = parsed.path.rstrip("/")
    if path.endswith("agent-card.json"):
        return raw.split("?")[0]
    if "/.well-known/" in path:
        return raw.split("?")[0]
    base = f"{parsed.scheme}://{parsed.netloc}"
    return urljoin(base + "/", WELL_KNOWN_CARD.lstrip("/"))


def card_display_name(card: dict) -> str | None:
    """从 Card JSON 提取展示名称。"""
    for key in ("name", "agentName", "title"):
        val = card.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:256]
    return None


def count_card_skills(card: dict) -> int:
    """统计 Card 中 skills 数组长度。"""
    skills = card.get("skills")
    if isinstance(skills, list):
        return len(skills)
    return 0


async def fetch_agent_card(
    base_or_card_url: str,
    *,
    auth_config: dict | None = None,
) -> tuple[dict, str]:
    """HTTP GET Agent Card，返回 (card_json, 最终 card_url)。

    ``auth_config`` 同 ``client.build_auth_headers``：部分外部 Agent 的 Card 也受保护，
    已登记 Peer 的凭证须在此带上，否则 sync-card 会在 401 处失败。
    """
    card_url = resolve_agent_card_url(base_or_card_url)
    headers = {"Accept": "application/json", **build_auth_headers(auth_config)}
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(card_url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as e:
        raise BadRequestError(f"拉取 Agent Card 失败 HTTP {e.response.status_code}: {card_url}") from e
    except httpx.InvalidURL as e:
        # InvalidURL 不是 RequestError 的子类：不单独接住会冒到上层变 500。
        raise BadRequestError(f"Agent Card 地址非法: {card_url}") from e
    except httpx.RequestError as e:
        raise BadRequestError(f"无法连接外部 Agent: {e}") from e
    except ValueError as e:
        raise BadRequestError(f"Agent Card 响应不是合法 JSON: {card_url}") from e

    if not isinstance(data, dict):
        raise BadRequestError("Agent Card 必须为 JSON 对象")
    return data, card_url
