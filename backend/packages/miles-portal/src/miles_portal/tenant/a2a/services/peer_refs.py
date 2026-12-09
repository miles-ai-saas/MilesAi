"""
CUSTOM 智能体 ↔ 外部 A2A Peer 引用（表 ``agt_agent_a2a_peer_refs``）。

字段
----
- ``trigger_keywords``：规则层强制调用（``invoke.evaluate_rule_triggered_peers``）
- ``role_hint``：规划 LLM 选 Peer 时的说明
- 每 Agent 最多 ``MAX_A2A_PEER_REFS``（4）个

对话：``list_agent_a2a_peer_refs`` 仅返回 enabled；与本地 KB 绑定（``agt_kb_bindings``）独立。
"""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_core.models.a2a.models import A2aInvokePolicy, A2aPeer, A2aPeerStatus, AgentA2aPeerRef
from miles_core.models.agent import Agent, AgentType
from miles_core.soft_delete import is_marked_deleted
from miles_core.tenant import TenantContext

MAX_A2A_PEER_REFS = 4

#: 字符串布尔里视为「关闭」的取值（前端表单常把 checkbox 序列化成字符串）。
_FALSEY_STRINGS = frozenset({"", "0", "false", "no", "off", "null", "none"})


def _as_bool(value: object, *, default: bool = True) -> bool:
    """按 JSON / 表单两种来源解析布尔；``None`` 取默认值，字符串 "false"/"0" 为假。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in _FALSEY_STRINGS
    return bool(value)


def _parse_peer_id(value: object) -> UUID | None:
    """非法 UUID 归为 400（``UUID()`` 直接抛 ValueError 会漏成 500）。"""
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise BadRequestError(f"外部 A2A Agent ID 格式非法: {value}") from exc


def normalize_peer_refs(
    raw: list[dict] | None,
    *,
    max_refs: int = MAX_A2A_PEER_REFS,
    limit_message: str | None = None,
) -> list[tuple[UUID, str | None, list[str], int, bool]]:
    """解析 API 入参：peer_id、role_hint、trigger_keywords、enabled。

    ``max_refs`` 默认按 CUSTOM 智能体上限（4）校验；A2A 宿主上限不同（8），
    由 ``normalize_host_peers`` 传参覆盖——否则宿主侧上限永远比引用侧先触发，
    8 个的上限形同虚设且报错文案会误导用户。
    """
    if not raw:
        return []
    seen: set[UUID] = set()
    out: list[tuple[UUID, str | None, list[str], int, bool]] = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            pid = item.get("peer_id")
            hint = item.get("role_hint")
            kw = item.get("trigger_keywords") or []
            enabled = item.get("enabled", True)
        else:
            continue
        if not pid:
            continue
        peer_id = _parse_peer_id(pid)
        if peer_id is None or peer_id in seen:
            continue
        seen.add(peer_id)
        keywords: list[str] = []
        if isinstance(kw, list):
            keywords = [str(k).strip() for k in kw if str(k).strip()][:20]
        elif isinstance(kw, str) and kw.strip():
            keywords = [p.strip() for p in kw.replace("，", ",").split(",") if p.strip()][:20]
        rh = (str(hint).strip()[:64] if hint else None) or None
        out.append((peer_id, rh, keywords, i, _as_bool(enabled)))
    if len(out) > max_refs:
        raise BadRequestError(limit_message or f"外部 A2A 引用最多 {max_refs} 个")
    return out


async def list_agent_a2a_peer_refs(
    db: AsyncSession,
    agent_id: UUID,
) -> list[AgentA2aPeerRef]:
    """仅 enabled 的引用（对话编排用）。"""
    stmt = (
        select(AgentA2aPeerRef)
        .where(AgentA2aPeerRef.agent_id == agent_id, AgentA2aPeerRef.enabled.is_(True))
        .options(selectinload(AgentA2aPeerRef.peer))
        .order_by(AgentA2aPeerRef.sort_order.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def list_all_agent_a2a_peer_refs(
    db: AsyncSession,
    agent_id: UUID,
) -> list[AgentA2aPeerRef]:
    """含 disabled 的引用（管理页展示）。"""
    stmt = (
        select(AgentA2aPeerRef)
        .where(AgentA2aPeerRef.agent_id == agent_id)
        .options(selectinload(AgentA2aPeerRef.peer))
        .order_by(AgentA2aPeerRef.sort_order.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


def apply_a2a_config(config: dict | None, *, has_a2a_refs: bool) -> dict:
    """有 A2A 引用时写入默认 invoke 策略到 agent.config。"""
    cfg = dict(config or {})
    if has_a2a_refs:
        cfg.setdefault("a2a_invoke_policy", A2aInvokePolicy.RULES_THEN_PLAN.value)
        cfg.setdefault("max_a2a_calls_per_turn", 2)
    else:
        for key in ("a2a_invoke_policy", "max_a2a_calls_per_turn", "a2a_peer_count"):
            cfg.pop(key, None)
    return cfg


async def _load_active_peers(
    db: AsyncSession,
    ctx: TenantContext,
    peer_ids: list[UUID],
) -> dict[UUID, A2aPeer]:
    """一次性取出本租户未删的 peer；避免逐条 ``db.get`` 的 N+1。"""
    rows = (await db.execute(select(A2aPeer).where(A2aPeer.id.in_(peer_ids)))).scalars().all()
    return {p.id: p for p in rows if p and not is_marked_deleted(p) and p.tenant_id == ctx.tenant_id}


async def validate_and_sync_agent_a2a_peer_refs(
    db: AsyncSession,
    ctx: TenantContext,
    agent: Agent,
    refs: list[tuple[UUID, str | None, list[str], int, bool]],
) -> None:
    """全量替换自定义智能体的 A2A peer 引用行。"""
    if agent.agent_type != AgentType.CUSTOM:
        raise BadRequestError("仅自定义智能体可引用外部 A2A Agent")
    if len(refs) > MAX_A2A_PEER_REFS:
        raise BadRequestError(f"外部 A2A 引用最多 {MAX_A2A_PEER_REFS} 个")

    if not refs:
        await db.execute(delete(AgentA2aPeerRef).where(AgentA2aPeerRef.agent_id == agent.id))
        agent.config = apply_a2a_config(agent.config, has_a2a_refs=False)
        return

    # 先校验后落库：历史实现先 delete 再逐条校验，任一条非法就留下中间态（依赖上层回滚兜底）。
    peers = await _load_active_peers(db, ctx, [peer_id for peer_id, *_ in refs])
    for peer_id, *_ in refs:
        peer = peers.get(peer_id)
        if peer is None:
            raise NotFoundError("外部 A2A Agent 不存在")
        if peer.status != A2aPeerStatus.ACTIVE:
            raise BadRequestError(f"外部 Agent「{peer.name}」未同步 Card（请先同步并确保状态为已连通）")

    await db.execute(delete(AgentA2aPeerRef).where(AgentA2aPeerRef.agent_id == agent.id))
    for peer_id, role_hint, keywords, sort_order, enabled in refs:
        db.add(
            AgentA2aPeerRef(
                agent_id=agent.id,
                peer_id=peer_id,
                role_hint=role_hint,
                trigger_keywords=keywords,
                sort_order=sort_order,
                enabled=enabled,
            )
        )
    cfg = apply_a2a_config(agent.config, has_a2a_refs=True)
    cfg["a2a_peer_count"] = len(refs)
    agent.config = cfg
