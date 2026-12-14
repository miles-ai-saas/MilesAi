"""按计划依次调用外部 A2A Peer。"""

from __future__ import annotations

from miles_core.logging import get_logger
from miles_core.models.a2a.models import A2aPeerBinding, A2aPlanTrigger, AgentA2aPeerRef
from miles_portal.tenant.a2a.client import invoke_a2a_peer

logger = get_logger(__name__)


async def execute_a2a_calls(
    refs: list[AgentA2aPeerRef] | list[A2aPeerBinding],
    plan_items: list[dict],
    *,
    steps: list[dict],
) -> list[str]:
    """
    按 plan 依次 ``invoke_a2a_peer``，收集外部回答文本块。

    失败项记入 ``steps``（``a2a_error``），不中断后续 peer；供 ``augment_response_with_a2a`` 综合。
    """
    blocks: list[str] = []
    ref_by_peer = {str(r.peer_id): r for r in refs if r.peer}

    for item in plan_items:
        pid = str(item.get("peer_id") or "")
        ref = ref_by_peer.get(pid)
        if not ref or not ref.peer:
            steps.append({"type": "a2a_skip", "reason": "非法 peer_id", "peer_id": pid})
            continue
        # 计划项可能来自 LLM JSON 或可被 Hook 改写的 step；``None`` 若直接 ``str()``
        # 会变成字面量 "None" 发给外部 Agent（用户看到莫名任务的根因）。
        task = str(item.get("task") or "").strip()
        if not task:
            steps.append({"type": "a2a_skip", "reason": "缺少 task", "peer_id": pid})
            continue
        try:
            answer = await invoke_a2a_peer(ref.peer, task)
            if not isinstance(answer, str):  # 协议实现变更/降级分支返回非文本
                answer = str(answer)
            name = ref.peer.card_display_name or ref.peer.name
            steps.append(
                {
                    "type": "a2a_peer",
                    "peer_id": pid,
                    "peer_name": name,
                    "role_hint": ref.role_hint,
                    "trigger": item.get("trigger", A2aPlanTrigger.PLAN.value),
                    "task": task[:300],
                    "output_preview": answer[:500],
                }
            )
            blocks.append(f"【外部 A2A · {name}】\n{answer}")
        except Exception as exc:
            # 单个 peer 失败不中断同轮其它 peer（已写入 steps 供前端展示），故不重抛；
            # 记 warning 让运维能从日志看到对端错误。
            logger.warning("A2A peer 调用失败 peer=%s task=%.80s: %s", pid, task, exc, exc_info=True)
            steps.append(
                {
                    "type": "a2a_error",
                    "peer_id": pid,
                    "peer_name": ref.peer.name,
                    "error": str(exc)[:300],
                }
            )
    return blocks
