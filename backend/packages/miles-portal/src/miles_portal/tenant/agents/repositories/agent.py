"""
智能体仓储（L3）。

``replace_kb_bindings`` 在绑定前校验 KB 归属当前租户；``get_detail`` 预加载
knowledge_bases / model_config / published_flow，供 ``AgentService.chat`` 使用
（租户归属由调用方 ``assert_tenant_access`` 校验）。
"""

from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from miles_common.exceptions import NotFoundError
from miles_core.models.agent import Agent, AgentSubAgentBinding, agent_kb_bindings
from miles_core.models.kb import KnowledgeBase
from miles_core.repository import BaseRepository
from miles_core.soft_delete import not_deleted
from miles_portal.deletion.cascade import unlink_agent_kb_bindings


class AgentRepository(BaseRepository[Agent]):
    """智能体表仓储（含 KB、子 Agent、模型、流程预加载）。"""

    def __init__(self, db: AsyncSession) -> None:
        super().__init__(db, Agent)

    _eager = [
        selectinload(Agent.knowledge_bases),
        selectinload(Agent.model_config),
        selectinload(Agent.published_flow),
        selectinload(Agent.sub_agent_bindings).selectinload(AgentSubAgentBinding.child_agent),
    ]

    async def get_detail(self, agent_id: UUID) -> Agent | None:
        """加载对话编排所需的关联实体。"""
        stmt = select(Agent).where(Agent.id == agent_id, not_deleted(Agent)).options(*self._eager)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def replace_kb_bindings(
        self,
        agent_id: UUID,
        kb_ids: list[UUID],
        *,
        tenant_id: UUID,
    ) -> None:
        """全量替换 Agent↔KB 关联（直接写关联表，避免 async 下 ORM 懒加载）。

        先校验再解绑：校验失败时原有绑定保持不动。``kb_ids`` 需去重 —— 关联表主键是
        ``(agent_id, kb_id)``，重复 id 会让 INSERT 撞主键变 500。
        """
        unique_ids = list(dict.fromkeys(kb_ids))
        if unique_ids:
            rows = (
                (
                    await self.db.execute(
                        select(KnowledgeBase.id).where(
                            KnowledgeBase.id.in_(unique_ids),
                            KnowledgeBase.tenant_id == tenant_id,
                            not_deleted(KnowledgeBase),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if len(set(rows)) != len(unique_ids):
                raise NotFoundError("知识库不存在或无权访问")
        await unlink_agent_kb_bindings(self.db, agent_id=agent_id)
        if not unique_ids:
            return
        await self.db.execute(
            insert(agent_kb_bindings),
            [{"agent_id": agent_id, "kb_id": kb_id} for kb_id in unique_ids],
        )
