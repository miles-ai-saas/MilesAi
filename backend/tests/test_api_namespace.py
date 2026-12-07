"""守卫：HTTP 路由必须落在声明过的面内，且面级准入守卫不得缺失。

背景：本仓有三类面 —— 租户工作台 ``/api/v1``、对外开放 ``/api/v1/open``、运营后台
``/api/admin/v1``。**准入完全依赖每个 include / 每个视图是否记得挂守卫**：

- 新增一条租户端点忘了 ``Depends(get_current_user)``（或经 ``require_permissions``
  间接依赖它），该端点就成了匿名可调；
- 新增一条运营端点忘了 ``Depends(get_platform_admin)``，租户侧的普通 Token 就能打进来
  （运营面用的是独立的 ``admin_access`` 令牌类型，但校验由该依赖完成，漏挂即无校验）。

这类越权是**静默**的：路由照常注册、OpenAPI 照常生成、测试照常绿，只有被人打进来
那一刻才显形。故把「面 = 准入边界」变成可执行约束，而不是靠 code review 记忆。

守卫读的是**装配后的 app.routes**，不是源码文本 —— 面级依赖会被 FastAPI 展开进每条
路由的 dependant 树，因此能真实反映「这条路由受什么准入约束」。

另锁三条结构性不变式：路由必须属于声明过的面、同一 ``(method, path)`` 不得重复注册
（OpenAPI 会静默覆盖，快照因此看不出丢失）、路径不得出现重复段
（``/x/x`` 几乎总是装配层多写了一层 prefix）。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest
from fastapi.routing import APIRoute

from miles_server.apps.application import create_app

#: 三个业务面前缀。未版本化的探针 / 协议路径单独登记，不走前缀匹配。
ADMIN_PREFIX = "/api/admin/v1"
OPEN_PREFIX = "/api/v1/open"
TENANT_PREFIX = "/api/v1"

#: 未版本化但有意暴露的路径：探针（不鉴权）、A2A 协议约定的发现端点（公开元数据）。
_UNVERSIONED_ALLOWLIST = frozenset({"/healthz", "/readyz", "/.well-known/agent-card.json"})

#: 租户面的登录态守卫。``require_agent_chat_auth`` 是 chat 专用：优先 ``X-API-Key``、
#: 否则回退 JWT（见 ``tenant/agents/deps_api_auth.py``），同样要求身份。
_TENANT_GUARDS = ("get_current_user", "get_tenant_context", "require_agent_chat_auth")

#: 运营面的准入守卫。
_ADMIN_GUARDS = ("get_platform_admin",)

#: 开放面的准入守卫（``X-API-Key``）。
_OPEN_GUARDS = ("require_agent_api_key",)

#: 有意匿名的端点。新增一条必须在这里写明「为什么不需要身份」。
_ANONYMOUS_ALLOWLIST = {
    "/api/v1/health": "存活/依赖自检，不返回任何业务数据",
    "/api/v1/auth/login": "登录入口：登录前必然没有身份",
    "/api/v1/auth/refresh": "凭 refresh token 换 access token，身份来自令牌本身",
    "/api/admin/v1/auth/login": "运营后台登录入口",
    "/api/v1/open/a2a/agents/{agent_id}/.well-known/agent-card.json": ("A2A 协议约定的 Agent Card 发现端点；未发布与不存在同样 404，只暴露有意公开的能力清单"),
}


def _routes() -> list[APIRoute]:
    return [route for route in create_app().routes if isinstance(route, APIRoute)]


def _dep_qualnames(route: APIRoute) -> set[str]:
    """收集路由依赖链上所有可调用对象的 ``__qualname__``（递归展开）。"""
    found: set[str] = set()
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        if dep.call is not None:
            found.add(getattr(dep.call, "__qualname__", getattr(dep.call, "__name__", "")))
        stack.extend(dep.dependencies)
    return found


def _guarded_by(qualnames: set[str], guards: tuple[str, ...]) -> bool:
    """``Depends(require_superuser())`` 之类工厂展开后形如 ``require_superuser.<locals>.checker``。"""
    return any(name == guard or name.startswith(guard + ".") for name in qualnames for guard in guards)


def _surface(path: str) -> str | None:
    if path.startswith(ADMIN_PREFIX):
        return "admin"
    if path.startswith(OPEN_PREFIX):
        return "open"
    if path.startswith(TENANT_PREFIX):
        return "tenant"
    return None


@pytest.fixture(scope="module")
def routes() -> list[APIRoute]:
    listed = _routes()
    assert len(listed) >= 200, f"只装配出 {len(listed)} 条路由，扫描面疑似失效（装配失败？）"
    return listed


def test_every_route_belongs_to_a_declared_surface(routes: list[APIRoute]) -> None:
    stray = sorted({route.path for route in routes if _surface(route.path) is None and route.path not in _UNVERSIONED_ALLOWLIST})
    assert not stray, f"路由未落在任何业务面内（{ADMIN_PREFIX} / {OPEN_PREFIX} / {TENANT_PREFIX}）：{stray}"


def test_admin_surface_requires_platform_admin(routes: list[APIRoute]) -> None:
    """运营面每条路由都必须经 ``get_platform_admin`` —— 否则租户 Token 也能打进来。"""
    missing = sorted(
        f"{sorted(route.methods)} {route.path}"
        for route in routes
        if _surface(route.path) == "admin" and route.path not in _ANONYMOUS_ALLOWLIST and not _guarded_by(_dep_qualnames(route), _ADMIN_GUARDS)
    )
    assert not missing, f"运营面路由缺少 get_platform_admin（面级准入被绕过）：{missing}"


def test_open_surface_requires_api_key(routes: list[APIRoute]) -> None:
    """开放面每条路由都必须经 ``require_agent_api_key``（除已登记的公开元数据端点）。"""
    missing = sorted(
        f"{sorted(route.methods)} {route.path}"
        for route in routes
        if _surface(route.path) == "open" and route.path not in _ANONYMOUS_ALLOWLIST and not _guarded_by(_dep_qualnames(route), _OPEN_GUARDS)
    )
    assert not missing, f"开放面路由缺少 require_agent_api_key（匿名可调）：{missing}"


def test_tenant_surface_requires_authentication(routes: list[APIRoute]) -> None:
    """租户面每条路由都必须能追溯到登录态（``get_current_user`` / ``get_tenant_context`` / chat 专用守卫）。"""
    missing = sorted(
        f"{sorted(route.methods)} {route.path}"
        for route in routes
        if _surface(route.path) == "tenant" and route.path not in _ANONYMOUS_ALLOWLIST and not _guarded_by(_dep_qualnames(route), _TENANT_GUARDS)
    )
    assert not missing, f"租户面路由缺少登录态守卫（匿名可调）：{missing}"


def test_anonymous_allowlist_has_no_stale_entries(routes: list[APIRoute]) -> None:
    """反向：白名单里不能留已经不存在的路径，否则它会成为日后新增端点的隐形豁免。"""
    published = {route.path for route in routes}
    stale = sorted(path for path in _ANONYMOUS_ALLOWLIST if path not in published)
    assert not stale, f"匿名白名单里的端点已不存在（删除后要同步清理，否则留下隐形豁免）：{stale}"


def test_surfaces_do_not_leak_into_each_other(routes: list[APIRoute]) -> None:
    """面与代码归属必须一致：运营面不得挂租户视图，租户面不得挂运营视图。

    真实风险：把 ``miles_admin`` 的视图 ``include_router`` 进租户 router 后，它继承的是
    租户面的鉴权语义 —— 运营端点会因为「少挂一个依赖」而变成租户可调。
    """
    offenders: list[str] = []
    for route in routes:
        module = getattr(route.endpoint, "__module__", "") or ""
        surface = _surface(route.path)
        if surface == "admin" and module.startswith("miles_portal."):
            offenders.append(f"{route.path} 挂的是租户视图（{module}）")
        elif surface in ("tenant", "open") and module.startswith("miles_admin."):
            offenders.append(f"{route.path} 挂的是运营视图（{module}）")
    assert not offenders, "面与视图归属交叉：\n" + "\n".join(f"  {item}" for item in offenders)


def test_no_duplicate_method_path(routes: list[APIRoute]) -> None:
    """同一 ``(method, path)`` 重复注册会被 OpenAPI 静默覆盖，只剩后注册的那条。"""
    pairs = Counter((method, route.path) for route in routes for method in route.methods)
    duplicated = sorted(f"{method} {path}" for (method, path), count in pairs.items() if count > 1)
    assert not duplicated, f"同一 method+path 被重复注册（OpenAPI 会静默覆盖）：{duplicated}"


def test_no_repeated_path_segment(routes: list[APIRoute]) -> None:
    """``/x/x`` 这类重复段几乎总是装配层多写了一层 prefix。"""
    offenders = set()
    for route in routes:
        segments = [segment for segment in route.path.split("/") if segment]
        if any(segments[index] == segments[index + 1] for index in range(len(segments) - 1)):
            offenders.add(route.path)
    assert not offenders, f"路径出现重复段：{sorted(offenders)}"


def test_openapi_operation_ids_are_unique() -> None:
    """operationId 重复会让生成的客户端在同一方法名上互相覆盖。"""
    schema: dict[str, Any] = create_app().openapi()
    ids = Counter(op["operationId"] for operations in schema["paths"].values() for op in operations.values() if isinstance(op, dict) and "operationId" in op)
    duplicated = sorted(name for name, count in ids.items() if count > 1)
    assert not duplicated, f"operationId 重复：{duplicated}"


def test_route_count_per_surface_is_stable() -> None:
    """各面路由数的下界：整面装配被误删（漏 include）时这里先响，而不是等前端 404。"""
    counts = Counter(_surface(route.path) or "unversioned" for route in _routes())
    assert counts["tenant"] >= 250, f"租户面只有 {counts['tenant']} 条路由，装配疑似缺面"
    assert counts["admin"] >= 50, f"运营面只有 {counts['admin']} 条路由，装配疑似缺面"
    assert counts["open"] >= 4, f"开放面只有 {counts['open']} 条路由，装配疑似缺面"
