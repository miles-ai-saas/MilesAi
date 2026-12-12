"""已安装市场应用资源快照：采集与写回 KB / Flow / Agent。"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from miles_core.models.agent import Agent
from miles_core.models.flow import Flow
from miles_core.models.kb import KnowledgeBase
from miles_core.models.marketplace.models import AppInstall
from miles_core.tenant import TenantContext
from miles_portal.tenant.agents.schemas.agent import AgentUpdate
from miles_portal.tenant.agents.services.agent import AgentService
from miles_portal.tenant.flows.schemas.flow import FlowSaveGraph, FlowUpdate
from miles_portal.tenant.flows.services.flow import FlowService
from miles_portal.tenant.kb.schemas.kb import KnowledgeBaseUpdate
from miles_portal.tenant.kb.services.kb import KnowledgeBaseService
from miles_portal.tenant.marketplace.util import load_flow_template_graph, spec_of


async def capture_install_resources(
    db: AsyncSession,
    ctx: TenantContext,
    install: AppInstall,
) -> dict:
    """采集当前安装关联资源的 manifest 形态快照。"""
    resources: dict = {}
    flow_svc = FlowService(db, ctx)

    if install.kb_id:
        kb = await db.get(KnowledgeBase, install.kb_id)
        if kb:
            resources["knowledge_base"] = {
                "name": kb.name,
                "description": kb.description,
            }

    if install.flow_id:
        flow = await db.get(Flow, install.flow_id)
        graph_json = None
        if flow and flow.current_version > 0:
            version = await flow_svc.repo.get_version(flow.id, flow.current_version)
            graph_json = version.graph_json if version else None
        if flow:
            resources["flow"] = {
                "name": flow.name,
                "description": flow.description,
                "graph_json": graph_json or load_flow_template_graph("rag"),
            }

    if install.agent_id:
        agent = await db.get(Agent, install.agent_id)
        if agent:
            resources["agent"] = {
                "name": agent.name,
                "description": agent.description,
                "system_prompt": agent.system_prompt,
            }

    return resources


async def apply_resources_to_install(
    db: AsyncSession,
    ctx: TenantContext,
    install: AppInstall,
    resources: dict,
    *,
    remark: str = "市场资源同步",
) -> None:
    """将 resources 写回 install 关联的 KB / Flow / Agent。

    只写 **spec 里显式出现的字段**。manifest 由发布方上传，一次升级往往只改其中
    一两项：把缺省键当作 ``None`` 传给 Update 模型会绕过 ``exclude_unset``，
    轻则 400（KB 名称不能为空），重则把 NOT NULL 列写成 NULL 冒 500；
    Flow 更危险 —— 缺 ``graph_json`` 时套模板会把租户已改好的画布整块覆盖掉。
    """
    kb_svc = KnowledgeBaseService(db, ctx)
    flow_svc = FlowService(db, ctx)
    agent_svc = AgentService(db, ctx)

    kb_spec = spec_of(resources, "knowledge_base")
    if kb_spec and install.kb_id:
        kb_fields = _pick(kb_spec, "name", "description")
        if kb_fields:
            await kb_svc.update_kb(install.kb_id, KnowledgeBaseUpdate(**kb_fields))

    flow_spec = spec_of(resources, "flow")
    if flow_spec and install.flow_id:
        flow_fields = _pick(flow_spec, "name", "description")
        if flow_fields:
            await flow_svc.update_flow(install.flow_id, FlowUpdate(**flow_fields))
        if "graph_json" in flow_spec:
            raw_graph = flow_spec.get("graph_json")
            # manifest 由发布方上传：非 dict / 空画布回落到模板，避免 FlowSaveGraph 校验抛 500
            graph = raw_graph if isinstance(raw_graph, dict) and raw_graph else load_flow_template_graph("rag")
            await flow_svc.save_graph(
                install.flow_id,
                FlowSaveGraph(graph_json=graph, remark=remark),
            )

    agent_spec = spec_of(resources, "agent")
    if agent_spec and install.agent_id:
        agent_fields = _pick(agent_spec, "name", "description", "system_prompt")
        if agent_fields:
            await agent_svc.update_agent(install.agent_id, AgentUpdate(**agent_fields))


def _pick(spec: dict, *keys: str) -> dict[str, Any]:
    """取出 spec 中显式出现的键（缺省键留给 Update 模型的 exclude_unset 语义）。"""
    return {k: spec[k] for k in keys if k in spec}
