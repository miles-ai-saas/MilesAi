"""画布平台工具节点（含技能包 skill_* 工具）。

调用链：``platform_tool`` → ``ctx.invoke_platform_tool``（L1 注入）→
``invoke_tool_with_context`` → ``handlers.BUILTIN_HANDLERS``。
节点 ``data.tool_slug`` 指定工具；``param_from_input`` / ``merge_input`` 合并上游 inputs。
"""

from __future__ import annotations

from typing import Any

from miles_ai.flow_runtime.nodes.coerce import as_bool, as_dict, as_key
from miles_ai.flow_runtime.types import RunContext
from miles_common.exceptions import BadRequestError


def _build_invoke_params(
    node_data: dict[str, Any],
    inputs: dict[str, Any],
    ctx: RunContext,
) -> dict[str, Any]:
    """合并节点固定 params、param_from_input 映射与上游 inputs；按 slug 注入默认值。"""
    raw_params = node_data.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        # 早先先 ``dict(raw_params)`` 再判类型：params 写成字符串/数组时 ``dict()``
        # 自己就抛 ValueError，那句校验永远走不到。
        raise BadRequestError("params 须为对象")
    params = dict(as_dict(raw_params))

    param_map = as_dict(node_data.get("param_from_input"))
    if param_map:
        for param_name, input_key in param_map.items():
            # input_key 写成数组/对象时 ``in`` 会抛 TypeError: unhashable。
            key = as_key(input_key, "")
            if key and key in inputs:
                params[param_name] = inputs[key]

    if as_bool(node_data.get("merge_input"), True):
        for key, val in inputs.items():
            if key in ("input", "true", "false"):
                continue
            if key not in params and val is not None:
                params.setdefault(key, val)

    slug = str(node_data.get("tool_slug") or "").strip()
    if slug == "knowledge_search" and "kb_id" not in params and ctx.kb_ids:
        params.setdefault("kb_id", ctx.kb_ids[0])
    if slug == "skill_run_script" and "params" not in params and "hits" in inputs:
        params["params"] = {"hits": inputs["hits"]}
    return params


async def platform_tool(
    node_data: dict[str, Any],
    inputs: dict[str, Any],
    ctx: RunContext,
) -> dict[str, Any]:
    """执行内置或租户工具；绑定智能体时可用 skill_read_reference / skill_run_script。"""
    slug = str(node_data.get("tool_slug") or node_data.get("slug") or "").strip()
    if not slug:
        raise BadRequestError("平台工具节点须配置 tool_slug")

    params = _build_invoke_params(node_data, inputs, ctx)
    invoker = ctx.invoke_platform_tool
    if invoker is None:
        raise BadRequestError("平台工具执行回调未装配（RunContext.invoke_platform_tool）")
    confirmed = as_bool(node_data.get("confirmed"), True)
    output = await invoker(slug, params, ctx, confirmed=confirmed)
    return {"output": output, "tool_slug": slug}
