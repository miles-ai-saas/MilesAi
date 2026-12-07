"""守 ``.importlinter`` 的目录级契约不会静默缩水。

背景：``api-layer-no-orm``（views/schemas 不得 import ORM）是按**模块 glob** 声明的，
新开一层目录而忘了加进 ``source_modules``，契约照样「KEPT」——它只是没再看那些文件。
这种失败**静默**：CI 全绿，边界已经失守。

本项目里同时存在第二种更隐蔽的漏网：目录**缺 ``__init__.py``**。此时 Python 3 仍按
namespace package 正常 import，但 import-linter 依赖的 ``grimp`` 只在 ``__init__.py``
处展开子包，整棵子树不进图 —— glob 匹配不到、契约也看不见它。实测
``miles_portal/tenant/generative/{views,schemas}`` 与 ``tenant/eval/schemas`` 三处长期
处于这种状态（含 5 个真实模块），``api-layer-no-orm`` 对它们零覆盖。

故这里锁三件事：
1. 每个声明层目录必须是被 import-linter 认得的真包；
2. 磁盘上每层 ``views`` / ``schemas`` 都必须落在契约 ``source_modules`` 里；
3. 反向：契约里的每条 glob 必须能在磁盘上匹配到目录（死 glob 也是静默失效）。
"""

from __future__ import annotations

import re

from tests.paths import BACKEND_ROOT, PACKAGES

_IMPORTLINTER = BACKEND_ROOT / ".importlinter"
_PORTAL = PACKAGES / "miles-portal" / "src" / "miles_portal"
_ADMIN = PACKAGES / "miles-admin" / "src" / "miles_admin"
_OPENAPI = PACKAGES / "miles-openapi" / "src" / "miles_openapi"

_CONTRACT = "api-layer-no-orm"

#: 只有这些子目录算 API 声明层。
_DECL_DIRS = ("views", "schemas")


def _contract_option_lines(contract: str, option: str) -> list[str]:
    """从 ``.importlinter`` 里抠出某契约某选项的**原始行**（保留缩进，便于识别注释）。"""
    text = _IMPORTLINTER.read_text(encoding="utf-8")
    block = re.search(rf"^\[importlinter:contract:{re.escape(contract)}\]$(.*?)(?=^\[|\Z)", text, re.MULTILINE | re.DOTALL)
    assert block, f".importlinter 里找不到契约 {contract}"
    option_match = re.search(rf"^{option}\s*=\s*$\n((?:[ \t]+\S.*\n)+)", block.group(1), re.MULTILINE)
    assert option_match, f"契约 {contract} 里找不到 {option}（或该选项为空）"
    return [line.strip() for line in option_match.group(1).splitlines() if line.strip() and not line.strip().startswith("#")]


def _contract_modules(contract: str, option: str) -> set[str]:
    return set(_contract_option_lines(contract, option))


def _portal_decl_layers() -> set[str]:
    """磁盘上 ``miles_portal/tenant/<域>/{views,schemas}`` 的模块 glob 形态。"""
    found: set[str] = set()
    tenant = _PORTAL / "tenant"
    for child in tenant.iterdir():
        if not child.is_dir() or child.name == "__pycache__":
            continue
        for decl in _DECL_DIRS:
            if (child / decl).is_dir():
                found.add(f"miles_portal.tenant.{child.name}.{decl}")
    return found


def _admin_decl_layers() -> set[str]:
    """磁盘上 ``miles_admin/<面>/{views,schemas}`` 的模块路径。"""
    found: set[str] = set()
    for face in _ADMIN.iterdir():
        if not face.is_dir() or face.name == "__pycache__":
            continue
        for decl in _DECL_DIRS:
            if (face / decl).is_dir():
                found.add(f"miles_admin.{face.name}.{decl}")
    return found


def _openapi_decl_layers() -> set[str]:
    return {f"miles_openapi.{decl}" for decl in _DECL_DIRS if (_OPENAPI / decl).is_dir()}


def _decl_layer_glob(layer: str) -> str:
    """把具体声明层折叠成契约里应有的 glob 形态（域名位置用 ``*``）。"""
    if layer.startswith("miles_portal.tenant."):
        head, _, _ = layer.partition(".views") if ".views" in layer else layer.partition(".schemas")
        domain = head.rsplit(".", 1)[-1]
        return layer.replace(f".{domain}.", ".*.")
    return layer


def _all_decl_layers_on_disk() -> set[str]:
    return _portal_decl_layers() | _admin_decl_layers() | _openapi_decl_layers()


def test_declaration_layers_are_real_packages() -> None:
    """声明层目录必须带 ``__init__.py``。

    缺它时 Python 仍能 import（namespace package），但 grimp 不展开子树，
    ``api-layer-no-orm`` 会静默失去覆盖 —— 这正是本仓 ``generative`` / ``eval`` 曾经的坑。
    """
    missing: list[str] = []
    for layer in sorted(_all_decl_layers_on_disk()):
        parts = layer.split(".")
        root = {"miles_portal": _PORTAL, "miles_admin": _ADMIN, "miles_openapi": _OPENAPI}[parts[0]]
        directory = root.joinpath(*parts[1:])
        if not (directory / "__init__.py").is_file():
            missing.append(f"{layer}（{directory.relative_to(BACKEND_ROOT)}）")
    assert not missing, "以下 API 声明层缺 __init__.py（import-linter 会静默跳过整棵子树）：\n" + "\n".join(f"  - {item}" for item in missing)


def test_api_layer_contract_covers_every_declaration_layer() -> None:
    """磁盘上每层 ``views`` / ``schemas`` 都必须落在 ``api-layer-no-orm`` 的 source 里。"""
    declared = _contract_modules(_CONTRACT, "source_modules")
    on_disk = _all_decl_layers_on_disk()
    assert on_disk, f"未扫到任何声明层目录，扫描面已失效：{_PORTAL}"
    uncovered = sorted(layer for layer in on_disk if _decl_layer_glob(layer) not in declared)
    assert not uncovered, "以下声明层不在 `api-layer-no-orm` 契约覆盖内（新增域或新面后要补 glob）：\n" + "\n".join(f"  - {item}" for item in uncovered)


def test_contract_globs_point_to_existing_directories() -> None:
    """反向守卫：契约里的每条 glob 必须能在磁盘上匹配到东西。

    没有这条时，``.importlinter`` 会留着指向已删除目录的 glob ——
    它永远不会报错，只是**不再检查任何文件**（域整体删除/改名后最易出现）。
    """
    declared = _contract_modules(_CONTRACT, "source_modules")
    resolved = {_decl_layer_glob(layer) for layer in _all_decl_layers_on_disk()}
    dead = sorted(glob for glob in declared - resolved)
    assert not dead, (
        "以下契约 glob 在磁盘上匹配不到任何声明层（死契约，静默失效）：\n"
        + "\n".join(f"  - {item}" for item in dead)
        + "\n目录删除/改名后必须同步清理，否则契约看起来还在、实际什么都没检查。"
    )


def test_forbidden_covers_every_portal_orm_module() -> None:
    """``forbidden_modules`` 要逐域补 ``<域>.models``，否则该域的 views 能直接摸 ORM。"""
    forbidden = _contract_modules(_CONTRACT, "forbidden_modules")
    tenant = _PORTAL / "tenant"
    expected: set[str] = set()
    for child in tenant.iterdir():
        if not child.is_dir() or child.name == "__pycache__":
            continue
        if (child / "models.py").is_file() or (child / "models").is_dir():
            expected.add(f"miles_portal.tenant.{child.name}.models")
    expected |= {f"miles_admin.{decl}" for decl in _DECL_DIRS if decl == "models" and (_ADMIN / "models").is_dir()}
    uncovered = sorted(expected - forbidden)
    assert not uncovered, "以下域层的 ORM 模块未被禁（views/schemas 可直接 import）：\n" + "\n".join(f"  - {item}" for item in uncovered)


def test_contract_roots_are_declared_packages() -> None:
    """契约涉及的三个根包必须在 ``[importlinter] root_packages`` 里。

    import-linter 只对显式声明的根包建图；根包漏登记时整条契约匹配不到任何模块，
    输出仍是「KEPT」——与死 glob 同一种静默。
    """
    text = _IMPORTLINTER.read_text(encoding="utf-8")
    block = re.search(r"^\[importlinter\]$(.*?)(?=^\[|\Z)", text, re.MULTILINE | re.DOTALL)
    assert block, ".importlinter 缺少 [importlinter] 段"
    roots = {line.strip() for line in re.findall(r"^[ \t]+([A-Za-z_][\w.]*)$", block.group(1), re.MULTILINE)}
    missing = sorted({"miles_portal", "miles_admin", "miles_openapi"} - roots)
    assert not missing, f"以下根包未登记在 [importlinter] root_packages（契约对它们零覆盖）：{missing}"
