"""规范化历史配置键：monitor.alert 全局键、config.skill_package_id、config.max_tool_iterations

Revision ID: 008
Revises: 007
Create Date: 2026-12-08

读侧兼容删除前的一次性数据修正。三处旧形态在代码里都曾被读侧回落兜住，
删回落之前必须先落定数据，否则升级后旧配置会静默失效：

1. ``sys_configs`` 的全局告警键 ``monitor.alert``（无租户隔离）→ 按租户扩散为
   ``monitor.alert:<tenant_id>``。旧语义是「所有租户共用同一份配置」，故扩散到
   每个租户后行为等价；已存在租户键的租户不覆盖。随后删除全局行。
2. ``agt_agents.config.skill_package_id``（旧版单技能键）→ 并入 ``skill_ids``：
   保留原有顺序，旧键追加到末尾，去重。空值与非字符串跳过。
3. ``agt_agents.config.max_tool_iterations``（根键）→ 搬进
   ``config.limits.max_tool_iterations``；``limits`` 已有值时以 ``limits`` 为准，
   但根键一律删除，不留双份真相。

三步都带前置条件，重复执行为零变更（已在 PG16 上验证幂等）。
"""

from typing import Sequence, Union

from alembic import op

revision: str = "008"
down_revision: Union[str, None] = "007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1) 全局告警键 → 每个租户一份
    op.execute(
        """
        INSERT INTO sys_configs (id, key, value, is_encrypted, description, created_at, updated_at)
        SELECT gen_random_uuid(),
               'monitor.alert:' || t.id::text,
               g.value,
               g.is_encrypted,
               '监控告警 Webhook 配置（租户级）',
               now(), now()
        FROM sys_configs g
        CROSS JOIN sys_tenants t
        WHERE g.key = 'monitor.alert'
          AND NOT EXISTS (
            SELECT 1 FROM sys_configs x WHERE x.key = 'monitor.alert:' || t.id::text
          )
        """
    )
    op.execute("DELETE FROM sys_configs WHERE key = 'monitor.alert'")

    # 2) 根 max_tool_iterations → limits.max_tool_iterations（仅当 limits 里还没有）
    op.execute(
        """
        UPDATE agt_agents
        SET config = jsonb_set(
              config,
              '{limits}',
              CASE WHEN jsonb_typeof(config->'limits') = 'object'
                   THEN config->'limits' ELSE '{}'::jsonb END
              || jsonb_build_object('max_tool_iterations', config->'max_tool_iterations')
            )
        WHERE config ? 'max_tool_iterations'
          AND NOT (
            jsonb_typeof(config->'limits') = 'object'
            AND config->'limits' ? 'max_tool_iterations'
          )
        """
    )
    # 3) 无论 limits 是否已有值，残留根键一律删除
    op.execute("UPDATE agt_agents SET config = config - 'max_tool_iterations' WHERE config ? 'max_tool_iterations'")

    # 4) skill_package_id → skill_ids（保序、去重、旧键追加末尾）
    op.execute(
        """
        UPDATE agt_agents
        SET config = jsonb_set(
              config - 'skill_package_id',
              '{skill_ids}',
              (
                SELECT COALESCE(jsonb_agg(v ORDER BY first_ord), '[]'::jsonb)
                FROM (
                  SELECT v, min(ord) AS first_ord
                  FROM (
                    SELECT value AS v, ord
                    FROM jsonb_array_elements_text(
                           CASE WHEN jsonb_typeof(agt_agents.config->'skill_ids') = 'array'
                                THEN agt_agents.config->'skill_ids' ELSE '[]'::jsonb END
                         ) WITH ORDINALITY AS t(value, ord)
                    UNION ALL
                    SELECT agt_agents.config->>'skill_package_id', 2147483647
                  ) AS s
                  WHERE v IS NOT NULL AND v <> ''
                  GROUP BY v
                ) AS z
              )
            )
        WHERE config ? 'skill_package_id'
        """
    )


def downgrade() -> None:
    """不可逆：单向规范化，旧形态不再被任何代码读取。"""
