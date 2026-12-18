"""健康检查服务（``system/services/health.py``）healthy/degraded 分支测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from miles_portal.tenant.system.services.health import HealthService


@pytest.mark.asyncio
async def test_health_returns_ok_when_all_components_healthy():
    status = {
        "status": "healthy",
        "healthy": True,
        "components": {"postgres": "ok", "redis": "ok"},
    }

    with patch(
        "miles_portal.tenant.system.services.health.collect_health_status",
        AsyncMock(return_value=status),
    ):
        resp = await HealthService.check()

    assert resp.code == 0
    assert resp.data == {"status": "healthy", "components": {"postgres": "ok", "redis": "ok"}}


@pytest.mark.asyncio
async def test_health_returns_degraded_fail_envelope_with_components():
    status = {
        "status": "degraded",
        "healthy": False,
        "components": {"postgres": "ok", "redis": "error: down"},
    }

    with patch(
        "miles_portal.tenant.system.services.health.collect_health_status",
        AsyncMock(return_value=status),
    ):
        resp = await HealthService.check()

    assert resp.code == 1
    assert resp.message == "degraded"
    assert resp.data["components"]["redis"] == "error: down"
