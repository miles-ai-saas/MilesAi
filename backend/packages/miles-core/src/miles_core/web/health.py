"""容器编排探针端点：``/healthz``（存活）与 ``/readyz``（就绪）。

与业务健康页 ``/api/v1/health`` 的分工：

- ``/healthz``：只证明「进程还能接请求」，不碰任何外部依赖；依赖故障时不应被重启，
  否则数据库抖动会触发全量容器重启，把小故障放大成雪崩。
- ``/readyz``：探测「缺了就无法服务」的关键依赖（PostgreSQL / Redis），失败返回 503，
  让编排系统摘掉流量而不是杀掉容器。

两者都在 OpenAPI schema 之外、不鉴权，并由风控中间件按路径跳过（见
``miles_core.web.middlewares.platform_risk``）。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from miles_core.utils.health_checks import probe_components

#: readiness 只查「缺了就无法服务」的依赖。向量库 / 对象存储故障属于功能降级，
#: 仍在业务健康页 ``/api/v1/health`` 展示，但不参与摘流量判定。
READINESS_COMPONENTS = ("postgres", "redis")


def register_health_routes(app: FastAPI) -> None:
    """在装配根挂载探针路由。

    由 ``miles_server.apps.application.create_app`` 调用；不在 ``miles_server`` 内自建
    ``APIRouter``（装配根零域端点的约束）。
    """

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """存活探针：进程能响应即为健康，不触碰数据库 / 缓存。"""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        """就绪探针：关键依赖全部可用返回 200，任一不可用返回 503。"""
        probed = await probe_components(list(READINESS_COMPONENTS))
        checks = {item["id"]: item["status"] == "ok" for item in probed}
        healthy = all(checks.values())
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={"status": "ok" if healthy else "unavailable", "checks": checks},
        )
