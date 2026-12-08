"""监控告警配置键（按租户隔离）。"""

from __future__ import annotations

from uuid import UUID

_ALERT_CONFIG_PREFIX = "monitor.alert"


def alert_config_key(tenant_id: UUID) -> str:
    """租户级告警配置键。"""
    return f"{_ALERT_CONFIG_PREFIX}:{tenant_id}"
