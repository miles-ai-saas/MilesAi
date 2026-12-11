"""内置工具 slug → handler 分发层。

``BUILTIN_HANDLERS`` 由 ``invoke_tool_with_context`` 按 slug 查找并调用。
各 handler 签名统一为 ``(params, *, db, ctx, ...) -> dict``，具体实现委托至
``code_exec`` / ``web_search`` / ``generative`` 等子模块。
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from miles_ai.rag.generate import retrieve_hits
from miles_common.exceptions import BadRequestError
from miles_common.values import as_float, as_int
from miles_core.models.compliance.pipeline import CompliancePipeline
from miles_core.tenant import TenantContext
from miles_core.url_security import validate_outbound_url
from miles_portal.tenant.compliance.services.word_resolve import load_tenant_scan_words
from miles_portal.tenant.kb.services.embeddings import build_kb_retrieval_bindings
from miles_portal.tenant.skills.runtime import skill_read_reference, skill_run_script
from miles_portal.tenant.tools.errors import outbound_error
from miles_portal.tenant.tools.handlers.code_exec import DEFAULT_MAX_MEMORY_MB, DEFAULT_TIMEOUT_SEC, execute_code
from miles_portal.tenant.tools.handlers.generative import handle_generate_image, handle_generate_speech, handle_generate_video
from miles_portal.tenant.tools.handlers.web_search import clamp_max_results, search
from miles_portal.tenant.tools.primitives import safe_calculate

BuiltinHandler = Callable[..., Awaitable[dict]]

#: ``http_request`` 允许的 method。模型会写出 ``"GET /etc/passwd"`` 这类脏值，
#: 交给 httpx 会抛 ``LocalProtocolError`` → 500，故先做白名单。
_ALLOWED_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
#: 出站请求超时上下限（秒）。``0`` 会让 httpx 立即超时，超大值会长期占用连接。
MIN_HTTP_TIMEOUT_SEC = 1.0
MAX_HTTP_TIMEOUT_SEC = 60.0
#: ``knowledge_search`` 单次检索条数上限，防止模型传 999999 打爆向量库。
MAX_KNOWLEDGE_TOP_K = 50


async def handle_calculator(params: dict, **_: Any) -> dict:
    """安全计算数学表达式；委托 ``primitives.safe_calculate``。"""
    expr = params.get("expression") or params.get("expr") or params.get("query", "")
    if not expr:
        raise BadRequestError("calculator 需要 expression 参数")
    try:
        return {"result": safe_calculate(str(expr))}
    except (SyntaxError, ValueError, TypeError, ZeroDivisionError, OverflowError) as exc:
        # ``1+``（语法错）、``10 % 3``（未收录运算符）、``1/0`` 都是参数问题，
        # 必须回 400 让模型改参数重试，而不是冒成 500 中断整轮对话。
        raise BadRequestError(f"calculator 表达式无效: {str(expr)[:100]}") from exc


async def handle_http_request(params: dict, **_: Any) -> dict:
    """发起出站 HTTP 请求；URL 经 ``validate_outbound_url`` 校验。"""
    url = params.get("url")
    if not url:
        raise BadRequestError("http_request 需要 url 参数")
    url_text = str(url).strip()
    validate_outbound_url(url_text)
    method = str(params.get("method") or "GET").strip().upper()
    if method not in _ALLOWED_HTTP_METHODS:
        raise BadRequestError(f"http_request 不支持 method: {method[:20]}")
    timeout = as_float(params.get("timeout"), 10.0, minimum=MIN_HTTP_TIMEOUT_SEC, maximum=MAX_HTTP_TIMEOUT_SEC)
    query = params.get("params")
    if query is not None and not isinstance(query, dict):
        raise BadRequestError("http_request 的 params 须为对象")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(method, url_text, json=params.get("json"), params=query)
    except httpx.HTTPError as exc:
        # 目标不可达属上游故障：转 502 可读错误，别把 httpx 原文冒成 500。
        raise outbound_error("http_request ", exc) from exc
    return {"status_code": resp.status_code, "body": resp.text[:4000]}


async def handle_knowledge_search(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    agent_id: UUID | None = None,
    **_: Any,
) -> dict:
    """知识库语义检索（多库）。

    知识库来源优先级：``kb_ids`` 列表 → 单个 ``kb_id`` → 智能体已绑定知识库
    （由对话装配注入 ``agent.config._bound_kb_ids``）。检索按各 KB 自身
    vector/hybrid/rerank 配置执行并全局排序，与线性 RAG / LangGraph 路径一致。
    """
    query = params.get("query") or params.get("q", "")
    if not query:
        raise BadRequestError("knowledge_search 需要 query 参数")

    bound_ids, bound_top_k = await _bound_kb_config(db, agent_id)
    kb_ids = _resolve_kb_ids(params) or bound_ids
    if not kb_ids:
        raise BadRequestError("knowledge_search 需要 kb_id / kb_ids，或智能体需绑定知识库")

    default_top_k = as_int(bound_top_k, 5, minimum=1, maximum=MAX_KNOWLEDGE_TOP_K)
    top_k = as_int(params.get("limit"), default_top_k, minimum=1, maximum=MAX_KNOWLEDGE_TOP_K)
    hits = await retrieve_hits(
        str(query),
        tenant_id=ctx.tenant_id,
        kb_ids=kb_ids,
        db=db,
        top_k=top_k,
        bindings=build_kb_retrieval_bindings(),
    )
    return {"hits": hits, "kb_ids": kb_ids, "hit_count": len(hits)}


def _resolve_kb_ids(params: dict) -> list[str]:
    """解析 ``kb_ids`` / ``kb_id`` 参数为字符串列表（去重、保序）。"""
    raw = params.get("kb_ids")
    if isinstance(raw, str):
        candidates: list[Any] = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        candidates = list(raw)
    else:
        candidates = []
    single = params.get("kb_id")
    if single:
        candidates.append(single)
    out: list[str] = []
    for item in candidates:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


async def _bound_kb_config(db: AsyncSession, agent_id: UUID | None) -> tuple[list[str], int | None]:
    """读取智能体绑定知识库与默认条数。

    优先使用对话装配注入的 ``agent.config._bound_kb_*``；缺失（如子智能体、
    A2A 等跨会话调用）时回退到 DB 中智能体实际绑定的知识库。
    """
    if not agent_id:
        return [], None
    from sqlalchemy.orm import selectinload

    from miles_core.models.agent import Agent

    agent = await db.get(Agent, agent_id, options=[selectinload(Agent.knowledge_bases)])
    if not agent:
        return [], None
    cfg = agent.config if isinstance(agent.config, dict) else {}
    raw = cfg.get("_bound_kb_ids") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raw = []
    kb_ids = [str(i) for i in raw if str(i).strip()]
    if not kb_ids:
        kb_ids = [str(kb.id) for kb in agent.knowledge_bases]
    # ``0`` 表示「未设置」，不能当成条数传给向量库。
    top_k = as_int(cfg.get("_bound_kb_top_k"), 0, minimum=0, maximum=MAX_KNOWLEDGE_TOP_K) or None
    return kb_ids, top_k


async def handle_get_current_datetime(params: dict, **_: Any) -> dict:
    """返回指定 IANA 时区的当前 ISO 8601 时间。"""
    tz_name = params.get("timezone") or params.get("tz") or "UTC"
    try:
        tz = ZoneInfo(str(tz_name))
    except Exception as exc:
        raise BadRequestError(f"无效时区: {tz_name}") from exc
    now = datetime.now(tz)
    return {"datetime": now.isoformat(), "timezone": tz_name}


async def handle_skill_read_reference(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    bound_skill_ids: list[UUID] | None = None,
    **_: Any,
) -> dict:
    """读取绑定技能包 references/assets 文本；委托 ``skill_read_reference``。"""
    return await skill_read_reference(db, ctx, params, bound_skill_ids=bound_skill_ids)


async def handle_web_search(params: dict, **_: Any) -> dict:
    """DuckDuckGo 网页搜索；委托 ``web_search.search``。

    ``search`` 用同步 ``httpx``（上游超时 10s），直接 ``await`` 之外调用会阻塞事件循环，
    故经 ``asyncio.to_thread`` 下线；``max_results`` 由 ``clamp_max_results`` 收口，
    避免 ``int("abc")`` 抛 ``ValueError`` 变成 500。
    """
    query = params.get("query") or params.get("q", "")
    if not query:
        raise BadRequestError("web_search 需要 query 参数")
    max_results = clamp_max_results(params.get("max_results", 5))
    return await asyncio.to_thread(search, str(query), max_results)


async def handle_compliance_check_text(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    **_: Any,
) -> dict:
    """租户敏感词检测（只读）。

    复用 Agent 对话同一套词库与 ``CompliancePipeline``，但**不写 InterceptLog**：
    本工具是 Agent 主动自检，不等同于入出站拦截，不应污染拦截审计。
    未绑定/未启用词库时返回 ``scanning_enabled=False``。
    """
    text = params.get("text")
    if text is None:
        text = params.get("content") or params.get("query") or ""
    if not isinstance(text, str) or not text.strip():
        raise BadRequestError("compliance_check_text 需要 text 参数")

    words = await load_tenant_scan_words(db, ctx.tenant_id)
    if not words:
        return {
            "scanning_enabled": False,
            "blocked": False,
            "warned": False,
            "worst_action": None,
            "matches": [],
            "match_count": 0,
        }

    result = CompliancePipeline(words).scan(text)
    matches = [{"word": m.word, "action": m.action.value} for m in result.matches]
    return {
        "scanning_enabled": True,
        "blocked": result.has_block,
        "warned": result.has_warn,
        "worst_action": result.worst_action.value if result.worst_action else None,
        "matches": matches,
        "match_count": len(matches),
    }


async def handle_code_execution(params: dict, **_: Any) -> dict:
    """Runner 沙箱执行 Python；委托 ``code_exec.execute_code``。"""
    # LLM 常把 ``timeout`` 写成 ``"30s"`` / ``"30秒"``；裸 int() 会 ValueError → 500。
    code = str(params.get("code") or "")
    timeout = as_int(params.get("timeout"), DEFAULT_TIMEOUT_SEC, minimum=1, maximum=120)
    memory = as_int(params.get("memory"), DEFAULT_MAX_MEMORY_MB, minimum=64, maximum=512)
    return await execute_code(code, timeout_sec=timeout, max_memory_mb=memory)


async def handle_run_flow_once(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    **_: Any,
) -> dict:
    """触发本租户已发布流程一次；委托 ``flow_once.run_published_flow_once``。"""
    from miles_portal.tenant.tools.services.flow_once import run_published_flow_once

    inputs = params.get("inputs")
    if not isinstance(inputs, dict):
        inputs = {}
    query = params.get("query")
    if query and "query" not in inputs:
        inputs["query"] = query
    return await run_published_flow_once(
        db,
        ctx,
        flow_id=params.get("flow_id"),
        inputs=inputs,
        timeout_sec=params.get("timeout_sec"),
    )


async def handle_invoke_tenant_hook(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    **_: Any,
) -> dict:
    """手动触发本租户已注册的 HTTP 钩子；委托 ``hook_once.run_registered_http_hooks``。"""
    from miles_portal.tenant.tools.services.hook_once import run_registered_http_hooks

    payload = params.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    query = params.get("query")
    if query and "query" not in payload:
        payload["query"] = query
    return await run_registered_http_hooks(
        db,
        ctx,
        trigger=params.get("trigger"),
        scope=params.get("scope"),
        target_id=params.get("target_id"),
        payload=payload,
    )


async def handle_list_attachments(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    agent_id: UUID | None = None,
    **_: Any,
) -> dict:
    """按资源范围列出附件元数据；委托 ``list_attachments.list_scoped_attachments``。"""
    from miles_portal.tenant.tools.services.list_attachments import list_scoped_attachments

    return await list_scoped_attachments(db, ctx, params, agent_id=agent_id)


async def handle_redis_kv(
    params: dict,
    *,
    ctx: TenantContext,
    **_: Any,
) -> dict:
    """租户隔离 Redis KV；委托 ``redis_kv.run_redis_kv``。"""
    from miles_portal.tenant.tools.services.redis_kv import run_redis_kv

    return await run_redis_kv(ctx.tenant_id, params)


async def handle_skill_run_script(
    params: dict,
    *,
    db: AsyncSession,
    ctx: TenantContext,
    bound_skill_ids: list[UUID] | None = None,
    actor_user_id: UUID | None = None,
    **_: Any,
) -> dict:
    """沙箱执行绑定技能包 scripts 脚本；委托 ``skill_run_script``。"""
    return await skill_run_script(
        db,
        ctx,
        params,
        bound_skill_ids=bound_skill_ids,
        actor_user_id=actor_user_id or ctx.user_id,
    )


BUILTIN_HANDLERS: dict[str, BuiltinHandler] = {
    "calculator": handle_calculator,
    "http_request": handle_http_request,
    "knowledge_search": handle_knowledge_search,
    "get_current_datetime": handle_get_current_datetime,
    # P2: 内置工具扩展
    "web_search": handle_web_search,  # DuckDuckGo
    "compliance_check_text": handle_compliance_check_text,  # 租户敏感词自检（只读）
    "code_execution": handle_code_execution,  # Runner 沙箱
    "run_flow_once": handle_run_flow_once,  # 触发已发布流程（需确认）
    "invoke_tenant_hook": handle_invoke_tenant_hook,  # 触发已注册 HTTP 钩子（需确认）
    "list_attachments": handle_list_attachments,  # 按资源范围列附件元数据（只读）
    "redis_kv": handle_redis_kv,  # 租户隔离 Redis KV
    "generate_speech": handle_generate_speech,  # P2: CosyVoice
    "generate_video": handle_generate_video,
    "generate_image": handle_generate_image,
    "skill_read_reference": handle_skill_read_reference,
    "skill_run_script": handle_skill_run_script,
}
