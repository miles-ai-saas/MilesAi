"""守 ``miles_portal/tenant/`` 的域结构：域放哪、是不是真包、有没有接线、有没有测试。

``tenant/`` 是一个 24 个域、约 450 个源文件的扁平命名空间。它没有 ``domain/`` /
``staff/`` 那样的分层，因此「结构漂移」只能靠下面几条判据显式锁住：

1. **顶层白名单**：``tenant/`` 顶层只允许 ``__init__.py``、``router.py`` 与登记过的域目录。
   新增的顶层模块/目录会落在所有契约之外 —— 名字里带 ``_utils`` 的工具模块尤其容易这样长出来。
2. **域目录必须是真包**（有 ``__init__.py``）。缺它时 Python 3 仍按 namespace package 正常
   import，但 import-linter 依赖的 ``grimp`` 只在 ``__init__.py`` 处展开子包，整棵子树不进图：
   ``api-layer-no-orm`` 对它零覆盖（本仓 ``generative/views`` 曾长期如此）。
3. **有 views 就必须接线**：域内写了 ``views/`` 但没被 ``tenant/router.py`` 引用，等于
   端点静默不可达 —— 这类死代码在 OpenAPI 快照里同样看不见（快照也是装配产物）。
4. **域必须有镜像测试**：无测试的域改了没人知道。存量缺口登记在
   ``_UNMIRRORED_DOMAINS``，**只允许缩小不允许扩大**。

「域之间能怎么连」由 ``tests/test_tenant_domain_coupling.py`` 管，两者互补。
"""

from __future__ import annotations

import re

from tests.paths import PACKAGES

_TENANT = PACKAGES / "miles-portal" / "src" / "miles_portal" / "tenant"
_TENANT_TESTS = PACKAGES.parent / "tests" / "miles_portal" / "tenant"
_ROUTER = _TENANT / "router.py"

#: ``tenant/`` 顶层允许的条目：包文件 + 装配 router + 域目录。
_TOP_LEVEL_FILES = frozenset({"__init__.py", "router.py"})

#: 域清单。**新增域必须同时加这里**，并在镜像测试目录补一处用例（见最后一条断言）。
_DOMAINS = frozenset(
    {
        "a2a",
        "agents",
        "attachments",
        "audit_log",
        "auth",
        "categories",
        "compliance",
        "eval",
        "flows",
        "generative",
        "hooks",
        "kb",
        "marketplace",
        "mcp",
        "media_assets",
        "models",
        "monitor",
        "prompts",
        "skills",
        "system",
        "tags",
        "tasks",
        "tools",
        "workbench",
    }
)

#: 尚无镜像测试的域：存量缺口，**只减不增**。补测后把它从这里删掉。
#: 当前为空 —— 四个曾经的空档（``audit_log`` / ``categories`` / ``tags`` / ``workbench``）
#: 已各自补上行为测试，故这条判据现在对**所有**域生效。
_UNMIRRORED_DOMAINS: frozenset[str] = frozenset()


def _domain_dirs() -> set[str]:
    assert _TENANT.is_dir(), f"tenant/ 不存在，扫描面已失效：{_TENANT}"
    return {child.name for child in _TENANT.iterdir() if child.is_dir() and child.name != "__pycache__"}


def test_scan_surface_is_intact() -> None:
    """守卫自身防呆：扫描面退化时后几条断言会**静默通过**。"""
    assert len(_domain_dirs()) >= 20, f"只扫到 {len(_domain_dirs())} 个域目录，扫描面疑似失效：{_TENANT}"
    assert _ROUTER.is_file(), f"缺少装配 router：{_ROUTER}"


def test_top_level_matches_declared_domains() -> None:
    """``tenant/`` 顶层 = 包文件 + router + 域目录，双向精确一致。"""
    top = {child.name for child in _TENANT.iterdir() if child.name != "__pycache__"}
    files = {name for name in top if (_TENANT / name).is_file()}
    dirs = {name for name in top if (_TENANT / name).is_dir()}

    lines: list[str] = []
    unexpected_files = sorted(files - _TOP_LEVEL_FILES)
    if unexpected_files:
        lines.append("顶层出现未登记的文件（域内代码请放进对应域目录，装配逻辑进 router.py）：")
        lines.extend(f"  {name}" for name in unexpected_files)
    if dirs - _DOMAINS:
        lines.append("顶层出现未登记的域目录（新增域请同步本条测试与 layering.md）：")
        lines.extend(f"  {name}" for name in sorted(dirs - _DOMAINS))
    if _DOMAINS - dirs:
        lines.append("域清单里有、磁盘上没有（改名或删除后忘了同步）：")
        lines.extend(f"  {name}" for name in sorted(_DOMAINS - dirs))
    assert not lines, "\n".join(lines)


def test_every_domain_is_a_real_package() -> None:
    """域目录必须带 ``__init__.py``，否则 grimp 不展开子树、import-linter 静默失去覆盖。"""
    missing = sorted(name for name in _domain_dirs() if not (_TENANT / name / "__init__.py").is_file())
    assert not missing, "以下域目录缺 __init__.py（namespace package 会被 import-linter 静默跳过，api-layer-no-orm 零覆盖）：\n" + "\n".join(
        f"  tenant/{name}/" for name in missing
    )


def test_every_domain_with_views_is_wired_into_the_router() -> None:
    """域内有 ``views/`` 就必须出现在 ``tenant/router.py`` 里，否则端点是死代码。"""
    wiring = _ROUTER.read_text(encoding="utf-8")
    wired = set(re.findall(r"miles_portal\.tenant\.([a-z0-9_]+)\.views", wiring))
    with_views = {name for name in _domain_dirs() if (_TENANT / name / "views").is_dir()}
    assert with_views, f"没有任何域带 views/，扫描面疑似失效：{_TENANT}"

    unwired = sorted(with_views - wired)
    assert not unwired, (
        "以下域有 views/ 却没被 tenant/router.py 装配（端点不可达）：\n"
        + "\n".join(f"  {name}" for name in unwired)
        + "\n要么补 include_router，要么删掉没人用的视图。"
    )
    stale = sorted(wired - with_views)
    assert not stale, f"router.py 引用了不存在的域视图（改名或删除后忘了改装配）：{stale}"


def test_every_domain_has_mirrored_tests() -> None:
    """域必须至少有一处镜像测试 —— 这条只判存在性，不判覆盖率。

    这是低保线：新域若不带测试会直接失败，避免「先合进去、以后再补」。
    存量缺口见 ``_UNMIRRORED_DOMAINS``，补测后请同步删条目。
    """
    missing: list[str] = []
    for name in sorted(_domain_dirs() - _UNMIRRORED_DOMAINS):
        mirror = _TENANT_TESTS / name
        if not (mirror.is_dir() and any(mirror.rglob("test_*.py"))):
            missing.append(f"  {name} → 期望 {mirror.relative_to(PACKAGES.parent)}/test_*.py")
    assert not missing, "以下域没有任何镜像测试文件（新域必须自带测试）：\n" + "\n".join(missing)


def test_unmirrored_allowlist_has_no_stale_entries() -> None:
    """反向：补了测试却忘了从缺口清单里删，会让这条判据看起来比实际更松。"""
    stale = sorted(name for name in _UNMIRRORED_DOMAINS if (_TENANT_TESTS / name).is_dir() and any((_TENANT_TESTS / name).rglob("test_*.py")))
    assert not stale, f"以下域已有镜像测试，请从 _UNMIRRORED_DOMAINS 删除（缺口清单只减不增）：{stale}"
