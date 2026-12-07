"""分类接口的 domain → 权限映射必须覆盖全部枚举值。

守卫理由：``/api/v1/categories`` 按 ``domain`` 路由到不同模块的读权限（拉 agent 分类要
``agent:read``，拉 skill 分类要 ``skill:read``）。这张映射表是手写的，新增一个
``CategoryDomain`` 枚举值而忘了补映射时，请求会落到 ``_DOMAIN_READ_PERM[_check_domain(...)]``
的 KeyError 或被 400 拒掉 —— 前者是 500，后者是「接口默默不认识新分类」。

两条断言：映射键集合 == 枚举值集合；非法 domain 报 400 而不是 500。
"""

from __future__ import annotations

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.categories.schemas.enums import CategoryDomain
from miles_portal.tenant.categories.views.categories import _DOMAIN_READ_PERM, _check_domain


def test_every_category_domain_has_a_read_permission():
    """每个 ``CategoryDomain`` 都必须有对应读权限，否则新域的分类接口不可用。"""
    mapped = set(_DOMAIN_READ_PERM)
    declared = {domain.value for domain in CategoryDomain}
    assert mapped - declared == set(), f"映射里有枚举中不存在的 domain（改名后忘了同步）：{sorted(mapped - declared)}"
    assert declared - mapped == set(), f"以下 domain 没有登记读权限（新增枚举值后必须补 _DOMAIN_READ_PERM）：{sorted(declared - mapped)}"


def test_read_permissions_are_module_scoped():
    """各 domain 的读权限必须互不相同：共用一条会让「有 A 权限」顺带看到 B 的分类。"""
    by_permission: dict[str, list[str]] = {}
    for domain, permission in _DOMAIN_READ_PERM.items():
        by_permission.setdefault(permission, []).append(domain)
    shared = {permission: domains for permission, domains in by_permission.items() if len(domains) > 1}
    assert not shared, f"多个 domain 共用同一读权限（彼此越权可见）：{shared}"


@pytest.mark.parametrize("domain", ["", "  ", "unknown", "AGENT_", "agentt"])
def test_unknown_domain_is_rejected_as_bad_request(domain: str):
    """非法 domain 必须是 400 —— 不能变成 KeyError（500），也不能静默放行。"""
    with pytest.raises(BadRequestError):
        _check_domain(domain)


def test_domain_is_normalized_before_lookup():
    """大小写与空白要先归一，否则前端多传一个空格就 400。"""
    assert _check_domain("  AGENT ") == CategoryDomain.AGENT.value
