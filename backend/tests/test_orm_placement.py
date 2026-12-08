"""守「ORM 定义只在 ``miles_core`` / ``miles_admin``」。

失败模式：有人图省事在 ``miles_portal/tenant/<域>/models.py`` 里新写一个
``class Foo(Base)``。此时 import 照常成功、测试照常通过、``create_all`` 也照样建表，
只有 Alembic autogenerate 会把这张表判成「metadata 里有、数据库里该建」的差异，
而 ``miles_server.registry`` 并不会 import 这个模块 → 漏表被静默掩盖。

租户域此前有 8 个 ``models.py`` 直接持有 18 张表的定义。迁移分两步：先把定义搬到
``miles_core.models.<域>`` 并留 re-export shim；shim 已在这一轮全部删除，租户域不再有
``models.py``。本测试锁住这个不变式：

1. ``miles_portal`` 内不得出现 ``__tablename__`` / ``Table("...", Base.metadata)`` 声明；
2. 也不得出现继承 ``Base`` 的类定义（换皮绕过第 1 条时兜住）；
3. ``miles_server.registry._ORM_MODULES`` 不得再登记 ``miles_portal`` 模块。
"""

from __future__ import annotations

import ast
from pathlib import Path

from miles_server.registry import _ORM_MODULES
from tests.paths import PACKAGES

_PORTAL = PACKAGES / "miles-portal" / "src" / "miles_portal"


def _portal_sources() -> list[Path]:
    paths = [p for p in sorted(_PORTAL.rglob("*.py")) if "__pycache__" not in p.parts]
    assert paths, f"未扫到任何源码文件，扫描面已失效（目录改名？）：{_PORTAL}"
    return paths


def _is_literal_table_call(node: ast.AST) -> bool:
    """``Table("<字面量>", ...)``；非字面量首参一律视为不可判定，保守报错。"""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name == "Table"


def _orm_declarations(path: Path) -> list[tuple[int, str]]:
    """返回 ``(行号, 证据)``：该文件里出现的表定义痕迹。"""
    found: list[tuple[int, str]] = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in node.targets):
            found.append((node.lineno, "__tablename__ = ..."))
        elif _is_literal_table_call(node):
            found.append((node.lineno, "Table(...) 建表"))
        elif isinstance(node, ast.ClassDef):
            for base in node.bases:
                base_name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)
                if base_name == "Base":
                    found.append((node.lineno, f"class {node.name}(Base)"))
    return found


def test_portal_declares_no_orm() -> None:
    """租户域不得持有 ORM 定义 —— 定义一律在 ``miles_core.models``。"""
    offenders: list[str] = []
    for path in _portal_sources():
        for lineno, evidence in _orm_declarations(path):
            offenders.append(f"  {path.relative_to(PACKAGES)}:{lineno}  {evidence}")
    assert not offenders, "以下位置在租户域声明了 ORM（应移到 miles_core.models.<域>.models，调用方直连该路径）：\n" + "\n".join(offenders)


def test_registry_registers_no_portal_modules() -> None:
    """``_ORM_MODULES`` 不该再登记租户域模块：ORM 全在 core/admin，登记 portal 说明定义回流了。"""
    stale = sorted(module for module in _ORM_MODULES if module == "miles_portal" or module.startswith("miles_portal."))
    assert not stale, "_ORM_MODULES 仍在登记租户域模块（ORM 定义应已上移 miles_core.models）：\n" + "\n".join(f"  - {module}" for module in stale)
