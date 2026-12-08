"""守卫：硬删租户必须清空全部带 ``tenant_id`` 的表。

背景：库内没有外键约束（见 ``miles_portal/deletion/__init__.py`` 的说明），删 Agent /
知识库不会级联带走会话、附件、模型密钥等子表。``purge_tenant_data`` 是唯一清理入口，
漏一张表**不会报错**：租户行删掉后，那些数据（含 OSS blob 与租户凭据）永久留在库里。
这条路径只在运营真正删租户时走到，日常回归完全碰不到，故用静态比对把它变成可执行约定。

期望的「全部租户表」从 ORM 派生，与下列来源比对：

1. ``deletion/tenant.py`` 里 ``delete(Model)`` / ``db.delete(obj)`` 的模型；
2. ``deletion/document.py`` 按文档清理的衍生表（chunk / vector_ref）；
3. ``_RETAINED`` 里逐条写明理由的有意保留表。

新增租户级模型而忘记清理会直接失败，而不是等线上删租户时留下残骸。
"""

from __future__ import annotations

import ast
from pathlib import Path

from miles_core.infra.db import Base
from miles_portal.deletion.tenant import _object_refs
from miles_server.registry import load_all_models
from tests.paths import PACKAGES

_DELETION_DIR = PACKAGES / "miles-portal" / "src" / "miles_portal" / "deletion"

#: 带 ``tenant_id`` 但**有意不**在 purge 里清空的表 —— 每条都必须写清理由。
_RETAINED: dict[str, str] = {
    "adm_audit_logs": "运营侧审计留档；miles-portal 不依赖 miles-admin，无法在此清理",
    "adm_risk_events": "运营侧风险事件留档，同上",
    "adm_tenant_bills": "运营侧账单留档，同上",
}

#: 扫描面下限：明显偏低说明模型加载或 AST 解析失效，而非真的只剩几张表。
_MIN_TENANT_TABLES = 25


def _deleted_class_names(path: Path) -> set[str]:
    """收集模块内参与清理的模型名。

    清理有两种写法：批量 ``delete(Model)`` 与实例 ``db.delete(obj)`` / ``db.get(Model, id)``
    ／``select(Model.id)`` 后逐个删。取这几类调用首参的**根**名字（``Model.id`` → ``Model``），
    覆盖两种写法。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        leaf = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if leaf not in {"delete", "get", "select"} or not node.args:
            continue
        arg = node.args[0]
        while isinstance(arg, ast.Attribute):
            arg = arg.value
        if isinstance(arg, ast.Name):
            names.add(arg.id)
    return names


def _class_to_table() -> dict[str, str]:
    """ORM 类名 → 表名（用于把 AST 里的类名对齐到表）。"""
    load_all_models()
    mapping: dict[str, str] = {}
    for mapper in Base.registry.mappers:
        table_name = getattr(mapper.local_table, "name", None)
        if table_name:
            mapping[mapper.class_.__name__] = table_name
    return mapping


def _tenant_tables() -> set[str]:
    """全部声明了 ``tenant_id`` 列的表名。"""
    load_all_models()
    return {table.name for table in Base.metadata.tables.values() if "tenant_id" in table.columns}


def _covered_tables() -> set[str]:
    """purge 与文档清理实际覆盖的表。"""
    class_to_table = _class_to_table()
    classes = _deleted_class_names(_DELETION_DIR / "tenant.py") | _deleted_class_names(_DELETION_DIR / "document.py")
    return {class_to_table[name] for name in classes if name in class_to_table}


def test_purge_covers_every_tenant_table() -> None:
    missing = _tenant_tables() - _covered_tables() - set(_RETAINED)
    assert not missing, (
        "以下表带 tenant_id，但 purge_tenant_data 既没清理、也不在 _RETAINED 里：\n"
        f"  {sorted(missing)}\n"
        "删租户后它们会作为孤儿永久留在库中；请在 deletion/tenant.py 增删，"
        "或说明为何必须保留。"
    )


def test_scan_surface_is_not_silently_empty() -> None:
    """守卫自检：派生面失效时必须报错，而不是静默变成空转。"""
    tenant_tables = _tenant_tables()
    assert len(tenant_tables) >= _MIN_TENANT_TABLES, f"只扫到 {len(tenant_tables)} 张租户表，模型加载或列判定可能已失效"

    covered = _covered_tables()
    assert len(covered) >= _MIN_TENANT_TABLES, f"purge/文档清理只解析出 {len(covered)} 张表，AST 解析可能已失效"

    unknown = set(_RETAINED) - tenant_tables
    assert not unknown, f"_RETAINED 里的表不存在（改名后这里会静默放行）：{sorted(unknown)}"


def test_object_refs_skips_pending_and_empty_keys() -> None:
    """附件未落盘时 key 为 ``pending`` 占位，不能拿它去调 delete_object。"""
    direct = [("b1", "a/1.png"), ("b1", "pending"), ("b1", "")]
    covers = [("b1", "a/1.png"), ("b2", "cover.png")]

    assert _object_refs(direct, covers) == {("b1", "a/1.png"), ("b2", "cover.png")}
    assert _object_refs() == set()
