"""自定义 HTTP / 脚本工具执行（``invoke_custom_http`` / ``invoke_custom_script``）。"""

from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError
from miles_common.values import as_config, as_float, as_int, cfg_bool
from miles_core.config import get_settings
from miles_core.logging import get_logger
from miles_core.models.tool.models import Tool
from miles_core.models.tool.parameters import validate_tool_params
from miles_core.tenant import TenantContext
from miles_core.url_security import validate_outbound_url
from miles_exec.sandbox.validate import validate_script_source
from miles_portal.tenant.mcp.runner.audit import record_runner_session, write_script_runner_session
from miles_portal.tenant.mcp.runner.client import RunnerClient
from miles_portal.tenant.tools.errors import outbound_error
from miles_portal.tenant.tools.primitives import apply_template

logger = get_logger(__name__)

SCRIPT_RUNNER_DISABLED = "脚本工具需要启用 MCP Runner（MCP_RUNNER_ENABLED=true），请联系管理员"

#: 出站超时上下限（秒）：``0`` 会被 httpx 判为立即超时，超大值长期占用连接。
MIN_HTTP_TIMEOUT_SEC = 1.0
MAX_HTTP_TIMEOUT_SEC = 60.0
#: 允许的 HTTP method 白名单；中文/带路径的脏值交给 httpx 会抛协议错误。
ALLOWED_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
#: 脚本工具超时与内存上下限（与 Runner 侧限制一致）。
MIN_SCRIPT_TIMEOUT_SEC = 1
MAX_SCRIPT_TIMEOUT_SEC = 120
MIN_SCRIPT_MEMORY_MB = 128
MAX_SCRIPT_MEMORY_MB = 2048
#: 响应体回填上限：工具输出会进 LLM 上下文与审计，过大既烧 token 也撑日志。
MAX_RESPONSE_CHARS = 4000


def _render_headers(cfg: dict, validated: dict) -> dict[str, str]:
    headers: dict[str, str] = {}
    # headers 在 JSON 里被写成列表/字符串都会让 ``.items()`` 直接 AttributeError。
    for key, raw in as_config(cfg.get("headers")).items():
        value = apply_template(str(raw), validated).strip()
        if not value or value in ("Bearer", "Bearer "):
            continue
        headers[str(key)] = value
    return headers


def _exclude_keys(cfg: dict) -> set[str]:
    """``body_exclude`` 归一化为键集合（写成字符串时曾退化成「逐字符排除」）。"""
    raw = cfg.get("body_exclude")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return set()
    return {str(k) for k in raw}


def _json_body(cfg: dict, validated: dict) -> dict:
    return {k: v for k, v in validated.items() if k not in _exclude_keys(cfg)}


def _query_params(cfg: dict, validated: dict) -> dict | None:
    if not cfg_bool(cfg, "send_query_params", True):
        return None
    include = cfg.get("query_include")
    if isinstance(include, str):
        include = [include]
    if isinstance(include, (list, tuple)):
        return {str(k): validated[str(k)] for k in include if str(k) in validated}
    return validated


async def invoke_custom_http(tool: Tool, params: dict) -> dict:
    """执行租户配置的 HTTP 工具。"""
    validated = validate_tool_params(tool.parameters or [], params)
    cfg = as_config(tool.config)
    url = apply_template(str(cfg.get("url", "")), validated).strip()
    if not url:
        raise BadRequestError("HTTP 工具未配置 url")
    validate_outbound_url(url)
    method = str(cfg.get("method") or "POST").strip().upper()
    if method not in ALLOWED_HTTP_METHODS:
        raise BadRequestError(f"HTTP 工具 method 不支持: {method[:20]}")
    headers = _render_headers(cfg, validated)
    # 键缺失时 ``cfg.get("timeout_sec", cfg.get("timeout"))`` 为 None，as_float 回退默认值；
    # 脏值（``"15s"``）与越界值同样收敛，不再让 float() 抛错冒成 500。
    timeout = as_float(
        cfg.get("timeout_sec", cfg.get("timeout")),
        15.0,
        minimum=MIN_HTTP_TIMEOUT_SEC,
        maximum=MAX_HTTP_TIMEOUT_SEC,
    )
    body_mode = str(cfg.get("body_mode") or "json").strip().lower()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if method == "GET":
                resp = await client.get(url, params=_query_params(cfg, validated), headers=headers)
            else:
                kwargs: dict = {"headers": headers}
                if body_mode == "json":
                    kwargs["json"] = _json_body(cfg, validated)
                resp = await client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise outbound_error("HTTP 工具", exc) from exc
    text = resp.text[:MAX_RESPONSE_CHARS]
    result: dict = {"status_code": resp.status_code, "body": text}
    path = cfg.get("response_path")
    if path and "application/json" in resp.headers.get("content-type", ""):
        try:
            data = resp.json()
            for part in str(path).split("."):
                data = data[part]
            result["extracted"] = data
        except Exception:
            # 已配置 response_path 却取不到值，属工具配置错误：返回体仍可用，
            # 但缺少 extracted 会静默影响下游，故留 warning 便于定位。
            logger.warning(
                "HTTP 工具 response_path 解析失败: tool_id=%s response_path=%s",
                getattr(tool, "id", None),
                path,
                exc_info=True,
            )
    return result


async def invoke_custom_script(
    db: AsyncSession,
    tool: Tool,
    params: dict,
    *,
    ctx: TenantContext,
    actor_user_id: UUID | None = None,
) -> dict:
    """经 MCP Runner 执行脚本工具。"""
    settings = get_settings()
    if not settings.mcp_runner_enabled:
        raise BadRequestError(SCRIPT_RUNNER_DISABLED)

    validated = validate_tool_params(tool.parameters or [], params)
    cfg = as_config(tool.config)
    source = validate_script_source(str(cfg.get("source") or ""))
    timeout_sec = as_int(
        cfg.get("timeout_sec"),
        30,
        minimum=MIN_SCRIPT_TIMEOUT_SEC,
        maximum=MAX_SCRIPT_TIMEOUT_SEC,
    )
    memory_mb = as_int(
        cfg.get("max_memory_mb"),
        512,
        minimum=MIN_SCRIPT_MEMORY_MB,
        maximum=MAX_SCRIPT_MEMORY_MB,
    )

    async with record_runner_session(
        write_script_runner_session,
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=actor_user_id,
        source=source,
        tool_name=tool.slug,
    ):
        output = await RunnerClient().exec_script(
            tenant_id=ctx.tenant_id,
            source=source,
            params=validated,
            tool_id=tool.id,
            actor_user_id=actor_user_id,
            max_runtime_sec=timeout_sec,
            max_memory_mb=memory_mb,
        )
    return output
