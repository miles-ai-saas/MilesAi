"""Celery 侧：从本轮对话抽取/更新长期记忆。"""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from miles_core.infra.db import AsyncSessionLocal
from miles_core.logging import get_logger
from miles_core.models.agent import Agent
from miles_core.soft_delete import is_marked_deleted
from miles_core.tenant import TenantContext
from miles_integrations.langchain.chat_models import ainvoke_chat
from miles_portal.tenant.agents.services.user_memory import MEMORY_KINDS, UserMemoryService, user_memory_enabled
from miles_portal.tenant.models.services.model_resolve import resolve_model_for_invoke
from miles_portal.tenant.models.services.usage import ChatUsageSink

logger = get_logger(__name__)

#: 单条记忆值的上限（与抽取提示里的「完整新值」口径一致）。
MEMORY_VALUE_MAX_LEN = 4000
#: 拼进提示的现有记忆总长度上限；超长会把本轮对话挤出上下文窗口。
EXISTING_MEMORY_MAX_CHARS = 1500

_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)```")


def parse_memory_json(raw: Any) -> dict[str, str]:
    """解析抽取 JSON；仅返回出现的 kind→content（空串表示清除）。

    ``raw`` 是模型输出，可能是 ``None``、非字符串或空串（厂商超时/被截断时会返回
    这些）；此前直接 ``raw.strip()`` 会抛 AttributeError，让 Celery 任务失败并重试
    —— 而重试的是一次性时间窗内的对话，重试也拿不到同样的结果。
    """
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text:
        return {}
    fence = _FENCE.search(text)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for kind in MEMORY_KINDS:
        if kind not in data:
            continue
        val = data.get(kind)
        if val is None:
            out[kind] = ""
        elif isinstance(val, str):
            out[kind] = val.strip()[:MEMORY_VALUE_MAX_LEN]
    return out


def _format_existing(rows: list[Any]) -> str:
    """现有记忆 → 提示片段；按总长截断，避免把本轮对话挤出上下文。"""
    lines = [f"{row.kind}: {row.content}" for row in rows if (row.content or "").strip()]
    if not lines:
        return "（无）"
    text = "\n".join(lines)
    if len(text) <= EXISTING_MEMORY_MAX_CHARS:
        return text
    return text[:EXISTING_MEMORY_MAX_CHARS] + "…"


async def extract_user_memory_async(
    *,
    tenant_id: str,
    user_id: str,
    agent_id: str,
    user_text: str,
    assistant_text: str,
    trace_id: str | None = None,
) -> str:
    """根据本轮快照更新 summary / preference；未启用或无模型则跳过。"""
    # 空对话不足以判断「稳定信息」，却足以让模型把所有字段输出空串 —— 那会把已有
    # 记忆整条清掉。宁可跳过。
    if not (user_text or "").strip() and not (assistant_text or "").strip():
        return "skipped"
    tid = UUID(tenant_id)
    uid = UUID(user_id)
    aid = UUID(agent_id)

    async with AsyncSessionLocal() as db:
        agent = (await db.execute(select(Agent).options(selectinload(Agent.model_config)).where(Agent.id == aid, Agent.tenant_id == tid))).scalar_one_or_none()
        if not agent or is_marked_deleted(agent) or not user_memory_enabled(agent):
            return "skipped"
        if not agent.model_config:
            return "no_model"

        ctx = TenantContext(
            user_id=uid,
            tenant_id=tid,
            username="memory-worker",
            is_superuser=True,
            permissions=frozenset(),
        )
        svc = UserMemoryService(db, ctx)
        existing = await svc.list_for_user(agent_id=aid, user_id=uid)
        existing_txt = _format_existing(existing)

        prompt = (
            "你是用户记忆整理器。根据本轮对话，更新该用户在此智能体下的长期记忆。\n"
            "只保留稳定、可复用的信息；忽略一次性问题与敏感密钥。\n"
            '输出 JSON：{"summary":"...","preference":"..."}。\n'
            "两个字段都必须出现；无需保留的字段输出空串（表示清除）；有内容则写完整新值（覆盖）。\n"
            f"现有记忆：\n{existing_txt}\n\n"
            f"用户：{(user_text or '')[:2000]}\n助手：{(assistant_text or '')[:2000]}"
        )
        model = await resolve_model_for_invoke(db, agent.model_config, tid)
        usage_sink = ChatUsageSink(tenant_id=tid, model=model, source_id=aid)
        await db.commit()
        raw = await ainvoke_chat(
            model,
            [{"role": "user", "content": prompt}],
            temperature=0.1,
            usage_sink=usage_sink,
        )
        parsed = parse_memory_json(raw)
        if not parsed:
            # 模型返回非 JSON / 空串：此前照样 commit 并返回 "ok"，于是「记忆没更新」
            # 在监控上与「更新成功」完全一样，无从排查。
            logger.warning(
                "user_memory_extract 未解析出任何字段 agent=%s user=%s raw_preview=%.200s",
                agent_id,
                user_id,
                raw if isinstance(raw, str) else repr(raw),
            )
            return "no_content"
        for kind, content in parsed.items():
            await svc.upsert(
                tenant_id=tid,
                user_id=uid,
                agent_id=aid,
                kind=kind,
                content=content,
                source_trace_id=trace_id,
            )
        await db.commit()
        logger.info(
            "user_memory_extract done agent=%s user=%s kinds=%s",
            agent_id,
            user_id,
            list(parsed.keys()),
        )
        return "ok"
