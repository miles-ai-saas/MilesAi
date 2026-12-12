"""应用安装与安装记录。

安装链路：manifest.resources → 创建 KB / Flow / Agent → 写入 AppInstall 并递增 install_count。
Flow 默认 auto_publish；Agent 可按 manifest 绑定 kb_ids / published_flow_id。
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from miles_common.exceptions import BadRequestError, ConflictError
from miles_common.schema import PageParams, PageResult
from miles_common.schemas.marketplace import (
    AppInstallOut,
    AppInstallResult,
)
from miles_common.values import as_bool, as_config
from miles_core.models.marketplace.models import AppInstall, MarketplaceAppStatus, MarketplaceAppVisibility
from miles_core.tenant import tenant_filters
from miles_portal.tenant.agents.schemas.agent import AgentCreate
from miles_portal.tenant.agents.services.agent import AgentService
from miles_portal.tenant.flows.schemas.flow import FlowCreate
from miles_portal.tenant.flows.services.flow import FlowService
from miles_portal.tenant.kb.schemas.kb import KnowledgeBaseCreate
from miles_portal.tenant.kb.services.kb import KnowledgeBaseService
from miles_portal.tenant.marketplace.util import load_flow_template_graph, manifest_resources, spec_of


def _spec_text(spec: dict, key: str, default: str | None) -> str | None:
    """取 manifest 里的文本字段；``None`` / 空白 / 非字符串一律回落默认值。

    manifest 是发布方手写/模型生成的自由 JSON：``"name": null`` 直接进
    ``KnowledgeBaseCreate(name=None)`` 会 Pydantic 校验失败，冒成 500。
    """
    value = spec.get(key)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


class MarketplaceInstallMixin:
    """已发布应用安装到租户与安装记录。"""

    def _install_out(self, install: AppInstall, app_name: str, app_version: str | None = None) -> AppInstallOut:
        """AppInstall ORM → API 响应。"""
        return AppInstallOut(
            id=install.id,
            app_id=install.app_id,
            app_name=app_name,
            tenant_id=install.tenant_id,
            installed_version=install.installed_version,
            app_version=app_version,
            flow_id=install.flow_id,
            agent_id=install.agent_id,
            kb_id=install.kb_id,
            created_at=install.created_at,
        )

    async def install_app(self, app_id: UUID) -> AppInstallResult:
        """将已发布应用快照复制到当前租户（KB、流程、智能体等）。"""
        app = await self.get_app_or_raise(app_id)
        if app.status != MarketplaceAppStatus.PUBLISHED:
            raise BadRequestError("应用未发布，无法安装")
        if app.visibility == MarketplaceAppVisibility.TENANT_ONLY.value and app.publisher_tenant_id != self.ctx.tenant_id:
            raise BadRequestError("应用不可安装")

        existing = await self.db.scalar(
            select(AppInstall).where(
                AppInstall.tenant_id == self.ctx.tenant_id,
                AppInstall.app_id == app_id,
            )
        )
        if existing:
            raise ConflictError("该应用已安装，可在「我的安装」中查看")

        resources = manifest_resources(app.manifest)
        flow_id: UUID | None = None
        agent_id: UUID | None = None
        kb_id: UUID | None = None

        kb_svc = KnowledgeBaseService(self.db, self.ctx)
        flow_svc = FlowService(self.db, self.ctx)
        agent_svc = AgentService(self.db, self.ctx)

        kb_spec = spec_of(resources, "knowledge_base")
        if kb_spec:
            kb = await kb_svc.create_kb(
                KnowledgeBaseCreate(
                    name=_spec_text(kb_spec, "name", f"{app.name} 知识库"),
                    description=_spec_text(kb_spec, "description", f"来自应用市场：{app.name}"),
                )
            )
            kb_id = kb.id

        flow_spec = spec_of(resources, "flow")
        if flow_spec:
            raw_graph = flow_spec.get("graph_json")
            # manifest 由发布方提供：graph_json 非 dict 时回落到模板，避免 FlowCreate 校验抛 500
            graph = raw_graph if isinstance(raw_graph, dict) and raw_graph else load_flow_template_graph("rag")
            flow = await flow_svc.create_flow(
                FlowCreate(
                    name=_spec_text(flow_spec, "name", f"{app.name} 流程"),
                    description=_spec_text(flow_spec, "description", None),
                    graph_json=graph,
                )
            )
            flow_id = flow.id
            if as_bool(flow_spec.get("auto_publish"), True):
                await flow_svc.publish(flow_id)

        agent_spec = spec_of(resources, "agent")
        if agent_spec:
            bind_kb = as_bool(agent_spec.get("bind_kb"), True) and kb_id is not None
            bind_flow = as_bool(agent_spec.get("bind_flow"), True) and flow_id is not None
            agent = await agent_svc.create_agent(
                AgentCreate(
                    name=_spec_text(agent_spec, "name", f"{app.name} 助手"),
                    description=_spec_text(agent_spec, "description", app.description),
                    system_prompt=_spec_text(
                        agent_spec,
                        "system_prompt",
                        "你是企业知识库助手，请基于检索内容准确回答用户问题。",
                    ),
                    published_flow_id=flow_id if bind_flow else None,
                    kb_ids=[kb_id] if bind_kb else [],
                    config=as_config(agent_spec.get("config")),
                )
            )
            agent_id = agent.id

        if not any([flow_id, agent_id, kb_id]):
            raise BadRequestError("应用模板未定义可安装资源（flow/agent/knowledge_base）")

        install = AppInstall(
            tenant_id=self.ctx.tenant_id,
            app_id=app.id,
            installed_by=self.ctx.user_id,
            installed_version=app.version,
            flow_id=flow_id,
            agent_id=agent_id,
            kb_id=kb_id,
        )
        self.db.add(install)
        app.install_count += 1
        try:
            await self.db.flush()
        except IntegrityError as exc:
            # 并发双击安装：预检与 flush 之间有窗口，唯一约束 (tenant_id, app_id) 兜底。
            # session 已失效，整条请求的写入都会被回滚，这里只负责给出 409 而不是 500。
            await self.db.rollback()
            raise ConflictError("该应用已安装，可在「我的安装」中查看") from exc
        await self.db.refresh(install)

        install_out = self._install_out(install, app.name, app.version)
        return AppInstallResult(
            install=install_out,
            flow_id=flow_id,
            agent_id=agent_id,
            kb_id=kb_id,
            message="安装成功，已创建关联资源",
        )

    async def trial_app(self, app_id: UUID) -> AppInstallResult:
        """试用安装：与正式安装同一链路，已安装时直接返回现有记录。

        注：当前实现不设过期时间（创建出来的是正式资源），因此「试用」等同
        「安装」；保留独立入口是为了后续可挂沙箱策略。
        """
        app = await self.get_app_or_raise(app_id)
        if app.status != MarketplaceAppStatus.PUBLISHED:
            raise BadRequestError("应用未发布，无法试用")

        existing = await self.db.scalar(
            select(AppInstall).where(
                AppInstall.tenant_id == self.ctx.tenant_id,
                AppInstall.app_id == app_id,
            )
        )
        if existing:
            return AppInstallResult(
                install=self._install_out(existing, app.name, app.version),
                message="已安装，无需重复试用",
            )
        return await self.install_app(app_id)

    async def list_installs(self, params: PageParams) -> PageResult[AppInstallOut]:
        """分页列出本租户安装记录。"""
        filters = tenant_filters(self.ctx, AppInstall.tenant_id)
        stmt = select(AppInstall).where(*filters).options(selectinload(AppInstall.app)).order_by(AppInstall.created_at.desc())
        count_stmt = select(func.count(AppInstall.id)).where(*filters)
        total = await self.db.scalar(count_stmt)
        stmt = stmt.offset((params.page - 1) * params.size).limit(params.size)
        rows = (await self.db.execute(stmt)).scalars().all()
        items = [
            self._install_out(
                r,
                r.app.name if r.app else "",
                r.app.version if r.app else None,
            )
            for r in rows
        ]
        return PageResult(items=items, total=total or 0, page=params.page, size=params.size)
