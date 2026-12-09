"""流程试运行、编译预览与子流程依赖。"""

from __future__ import annotations

import json
from uuid import UUID

from miles_ai.flow_runtime.compiler import validate_graph_for_compile
from miles_ai.flow_runtime.runtime_factory import get_flow_runtime
from miles_ai.flow_runtime.subflow.validate import validate_subflow_references
from miles_ai.flow_runtime.types import RunContext
from miles_common.exceptions import BadRequestError
from miles_core.logging import get_logger
from miles_core.models.compliance.constants import SCAN_MODULE_FLOW_RUN
from miles_core.models.flow import Flow
from miles_core.models.hook.models import HookScope, HookTrigger
from miles_portal.tenant.compliance.services.compliance import ComplianceService
from miles_portal.tenant.flows.schemas.flow import FlowRunRequest, FlowRunResponse
from miles_portal.tenant.flows.services.run_context import make_flow_model_resolver
from miles_portal.tenant.generative.services.job import GenerativeJobService
from miles_portal.tenant.generative.services.job_execution import (
    submit_generative_image_job,
    submit_generative_video_job,
)
from miles_portal.tenant.hooks.services.app_scope import resolve_install_app_id
from miles_portal.tenant.hooks.services.runner import HookRunner
from miles_portal.tenant.kb.services.embeddings import build_kb_retrieval_bindings
from miles_portal.tenant.models.services.generative_model_resolve import (
    resolve_image_gen_model,
    resolve_video_gen_model,
)
from miles_portal.tenant.models.services.usage import make_flow_usage_sink_factory

logger = get_logger(__name__)


def _graph_structure_errors(graph: object) -> list[str]:
    """画布结构自检：``nodes`` 为「含 ``id`` 的 dict」列表、``edges`` 为 dict 列表。

    编译校验（``validate_graph_for_compile``）假定节点/连线都是 dict，且节点带 ``id``；
    直接喂结构损坏的画布会抛 ``KeyError`` / ``AttributeError`` —— 而编译预览的用途
    恰恰是告诉用户画布哪里有问题，不能自己 500。
    """
    if not isinstance(graph, dict):
        return ["画布 graph_json 必须是对象"]
    errors: list[str] = []
    nodes = graph.get("nodes")
    if nodes is not None:
        if not isinstance(nodes, list):
            errors.append("画布 nodes 必须是数组")
        else:
            for idx, node in enumerate(nodes):
                if not isinstance(node, dict):
                    errors.append(f"第 {idx + 1} 个节点不是对象")
                elif not str(node.get("id") or "").strip():
                    errors.append(f"第 {idx + 1} 个节点缺少 id")
    edges = graph.get("edges")
    if edges is not None:
        if not isinstance(edges, list):
            errors.append("画布 edges 必须是数组")
        else:
            for idx, edge in enumerate(edges):
                if not isinstance(edge, dict):
                    errors.append(f"第 {idx + 1} 条连线不是对象")
    return errors


def _validate_graph_dict(graph: object) -> dict:
    """子流程依赖遍历前把画布收敛成合法 ``{"nodes": [dict...]}``。"""
    if not isinstance(graph, dict):
        return {"nodes": []}
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return {"nodes": []}
    return {"nodes": [n for n in nodes if isinstance(n, dict)]}


def _query_override(value: object, fallback: str) -> str:
    """钩子 modify 的 ``query`` 只接受非空字符串。

    ``MODIFY_ALLOWLIST`` 允许钩子改 ``query``，但值是钩子返回的任意 JSON
    （``null`` / 数字 / 列表）。早先 ``str(hook_payload.get("query"))`` 会把
    ``None`` 变成字面量 ``"None"`` 当成 query 去跑流程与合规扫描。
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


def _as_scan_text(output: object) -> str:
    """出站合规扫描只吃字符串：dict/list 输出序列化后再扫，避免结构化输出绕过审核。"""
    if isinstance(output, str):
        return output
    if output is None:
        return ""
    if isinstance(output, (dict, list)):
        try:
            return json.dumps(output, ensure_ascii=False)
        except (TypeError, ValueError):
            # 静默可接受：不可序列化的自定义对象退化为 repr，仍要过一遍扫描。
            return str(output)
    return str(output)


class FlowRunMixin:
    async def run(self, flow_id: UUID, body: FlowRunRequest) -> FlowRunResponse:
        """
        工作台调试运行：合规 + Hook + ``get_flow_runtime().run``。

        ``body.kb_ids`` 用于测试带 KnowledgeSearch 节点的画布。
        """
        from miles_core.media_reader import build_flow_media_reader
        from miles_portal.tenant.compliance.services.scan_words_loader import build_scan_words_loader
        from miles_portal.tenant.flows.services.subflow_loader import build_subflow_graph_loader
        from miles_portal.tenant.generative.services.orchestration import (
            generate_image_for_model,
            generate_video_for_model,
        )
        from miles_portal.tenant.prompts.services.template_loader import build_prompt_template_loader
        from miles_portal.tenant.tools.services.flow_invoker import build_flow_tool_invoker

        flow = await self._get_flow_or_raise(flow_id)
        version = await self.repo.get_version(flow.id, flow.current_version)
        if not version:
            raise BadRequestError("流程无可用版本")
        structure_errors = _graph_structure_errors(version.graph_json)
        if structure_errors:
            raise BadRequestError(f"画布结构非法：{structure_errors[0]}")

        query_text = str(body.inputs.get("query") or body.inputs.get("message") or body.inputs.get("input") or "").strip()
        if not query_text and body.media:
            query_text = "[附图]"
        compliance = ComplianceService(self.db, self.ctx)
        hooks = HookRunner(self.db, self.ctx.tenant_id)
        app_id = await resolve_install_app_id(self.db, self.ctx.tenant_id, flow_id=flow_id)
        hook_payload = {
            "module": SCAN_MODULE_FLOW_RUN,
            "flow_id": str(flow_id),
            "inputs": body.inputs,
            "media_count": len(body.media),
            "attachment_ids": [str(m.attachment_id) for m in body.media],
        }
        if app_id is not None:
            hook_payload["app_id"] = str(app_id)
        try:
            before = await hooks.run_resource(
                HookTrigger.BEFORE_CALL,
                HookScope.FLOW,
                flow_id,
                {**hook_payload, "direction": "in", "query": query_text},
                app_id=app_id,
                phase="before",
            )
            hooked = before.payload
            # 钩子 payload 合约是 dict；异常插件返回其它 JSON 时保留原载荷，别让流程 500。
            hook_payload = hooked if isinstance(hooked, dict) else hook_payload
            sent_query = query_text
            query_text = _query_override(hook_payload.get("query"), sent_query)
            if query_text == sent_query:
                # 顶层 query 未被改写 → 再看钩子是否只改了 inputs.query
                hooked_inputs = hook_payload.get("inputs")
                if isinstance(hooked_inputs, dict):
                    query_text = _query_override(hooked_inputs.get("query"), sent_query)
            if query_text:
                await compliance.check_input(query_text, module=SCAN_MODULE_FLOW_RUN)
            await compliance.check_media_input(body.media, module=SCAN_MODULE_FLOW_RUN)

            # BEFORE_CALL 白名单允许钩子改 inputs：早先这里始终用 body.inputs 重建，
            # 钩子改写被静默丢弃（如脱敏、补默认变量）。
            hooked_inputs = hook_payload.get("inputs")
            run_inputs = dict(hooked_inputs) if isinstance(hooked_inputs, dict) else dict(body.inputs)
            if query_text:
                run_inputs["query"] = query_text
            hook_payload["inputs"] = run_inputs

            ctx = RunContext(
                tenant_id=str(self.ctx.tenant_id),
                inputs=run_inputs,
                kb_ids=[str(k) for k in body.kb_ids],
                user_id=str(self.ctx.user_id),
                permissions=self.ctx.permissions,
                is_superuser=self.ctx.is_superuser,
                media=[m.model_dump(mode="json") for m in body.media],
                generative_video_async=body.async_generative,
                generative_image_async=body.async_generative,
                current_flow_id=str(flow_id),
                subflow_depth=0,
                resolve_model=make_flow_model_resolver(self.ctx.tenant_id),
                usage_sink_factory=make_flow_usage_sink_factory(self.ctx.tenant_id, source_id=flow.id),
                kb_retrieval=build_kb_retrieval_bindings(),
                resolve_generative_image=resolve_image_gen_model,
                resolve_generative_video=resolve_video_gen_model,
                # settings generative_*_async 关闭时不注入 ⇒ 节点落同步 resolver 兜底（不产生生成任务）
                submit_generative_image=submit_generative_image_job if GenerativeJobService.image_async_enabled() else None,
                submit_generative_video=submit_generative_video_job if GenerativeJobService.video_async_enabled() else None,
                invoke_platform_tool=build_flow_tool_invoker(),
                resolve_prompt_template=build_prompt_template_loader(),
                load_scan_words=build_scan_words_loader(),
                load_subflow_graph=build_subflow_graph_loader(),
                media_reader=build_flow_media_reader(tenant_id=str(self.ctx.tenant_id), user_id=self.ctx.user_id),
                generate_image_sync=generate_image_for_model,
                generate_video_sync=generate_video_for_model,
            )
            if "query" not in ctx.inputs and run_inputs:
                ctx.inputs.setdefault("query", run_inputs.get("message", ""))
            result = await get_flow_runtime().run(version.graph_json, ctx)
            output = result.output
            if not isinstance(output, (str, dict, list)):
                output = str(output)
            scan_text = _as_scan_text(output)
            if scan_text:
                await compliance.check_output(scan_text, module=SCAN_MODULE_FLOW_RUN)
            await hooks.run_resource(
                HookTrigger.AFTER_CALL,
                HookScope.FLOW,
                flow_id,
                {**hook_payload, "direction": "out", "output": output},
                app_id=app_id,
                phase="after",
            )
            return FlowRunResponse(output=output, steps=list(result.steps or []))
        except Exception as exc:
            try:
                await hooks.run_resource(
                    HookTrigger.ON_ERROR,
                    HookScope.FLOW,
                    flow_id,
                    {**hook_payload, "error": str(exc)},
                    app_id=app_id,
                    phase="error",
                )
            except Exception:
                # 静默可接受（已记日志）：错误钩子自身失败不能顶替原始异常返回，
                # 否则用户看到的是钩子报错，真正跑挂的流程错误被吞掉。
                logger.warning(
                    "流程错误钩子执行失败 flow_id=%s",
                    flow_id,
                    exc_info=True,
                )
            raise

    async def _compile_report_for_flow(self, flow: Flow) -> dict:
        version = await self.repo.get_version(flow.id, flow.current_version)
        if not version:
            raise BadRequestError("流程无可用版本")
        structure_errors = _graph_structure_errors(version.graph_json)
        if structure_errors:
            # 编译预览的职责是报告画布问题，结构损坏也走报告而不是抛 500。
            from miles_ai.flow_runtime.compiler import FlowCompileReport, _error_to_str

            details = [{"code": "invalid_graph_structure", "message": msg, "node_id": None} for msg in structure_errors]
            return FlowCompileReport(
                compilable=False,
                engine="builtin",
                node_order=[],
                node_types=[],
                execution_layers=[],
                parallel_groups=[],
                conditional_nodes=[],
                errors=[_error_to_str(d) for d in details],
                error_details=details,
            ).to_dict()
        report = validate_graph_for_compile(version.graph_json)
        sub_errors = await validate_subflow_references(
            self.repo,
            version.graph_json,
            tenant_id=self.ctx.tenant_id,
            current_flow_id=flow.id,
        )
        if sub_errors:
            from miles_ai.flow_runtime.compiler import FlowCompileReport, _error_to_str

            merged_details = list(report.error_details) + sub_errors
            merged_errors = report.errors + [_error_to_str(e) for e in sub_errors]
            report = FlowCompileReport(
                compilable=False,
                engine=report.engine,
                node_order=report.node_order,
                node_types=report.node_types,
                execution_layers=report.execution_layers,
                parallel_groups=report.parallel_groups,
                conditional_nodes=report.conditional_nodes,
                errors=merged_errors,
                error_details=merged_details,
            )
        return report.to_dict()

    async def subflow_deps(self, flow_id: UUID) -> dict:
        """返回当前流程直接引用的子流程 ID 列表。"""
        flow = await self._get_flow_or_raise(flow_id)
        version = await self.repo.get_version(flow.id, flow.current_version)
        if not version:
            return {"flow_id": str(flow_id), "depends_on": [], "depended_by": []}
        from miles_ai.flow_runtime.subflow.resolve import iter_subflow_nodes

        depends_on: list[str] = []
        for _nid, data in iter_subflow_nodes(_validate_graph_dict(version.graph_json)):
            raw = data.get("sub_flow_id")
            if raw:
                depends_on.append(str(raw))
        return {
            "flow_id": str(flow_id),
            "depends_on": sorted(set(depends_on)),
            "depended_by": [],
        }

    async def compile_preview(self, flow_id: UUID) -> dict:
        """
        校验当前版本 ``graph_json`` 能否被 LangGraph 编译（不执行）。

        返回 ``FlowCompileReport.to_dict()``：``compilable``、``errors``、``execution_layers`` 等。
        """
        flow = await self._get_flow_or_raise(flow_id)
        return await self._compile_report_for_flow(flow)
