"""编排探针语义：存活不碰依赖，就绪只查关键依赖并以 503 摘流量。"""

from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from miles_core.web import health as health_module
from miles_core.web.health import READINESS_COMPONENTS, register_health_routes


def _app() -> FastAPI:
    app = FastAPI()
    register_health_routes(app)
    return app


async def test_healthz_never_touches_dependencies(monkeypatch):
    probe = AsyncMock(side_effect=AssertionError("存活探针不得探测外部依赖"))
    monkeypatch.setattr(health_module, "probe_components", probe)

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    probe.assert_not_awaited()


async def test_readyz_ok_when_key_dependencies_healthy(monkeypatch):
    monkeypatch.setattr(
        health_module,
        "probe_components",
        AsyncMock(return_value=[{"id": cid, "status": "ok"} for cid in READINESS_COMPONENTS]),
    )

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {cid: True for cid in READINESS_COMPONENTS}}


async def test_readyz_returns_503_when_any_key_dependency_down(monkeypatch):
    monkeypatch.setattr(
        health_module,
        "probe_components",
        AsyncMock(
            return_value=[
                {"id": "postgres", "status": "ok"},
                {"id": "redis", "status": "unavailable"},
            ]
        ),
    )

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "checks": {"postgres": True, "redis": False}}


def test_readiness_ignores_degradable_components():
    """向量库 / 对象存储故障属功能降级，不应导致摘流量。"""
    assert "vector_store" not in READINESS_COMPONENTS
    assert "object_storage" not in READINESS_COMPONENTS
    assert "celery" not in READINESS_COMPONENTS
