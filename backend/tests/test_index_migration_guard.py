"""模型索引 ↔ Alembic 增量迁移守卫。

为什么需要这个守卫：``001_initial_schema`` 用 ``Base.metadata.create_all`` 建表，
所以**新库永远等于当前模型，而既有库永远停在建库那一刻**。若只在模型里加
``Index(...)`` 而不写增量 revision，症状是「新环境快、老环境慢」，且没有任何
报错，接口只是越来越慢 —— 这类问题在 code review 里几乎看不出来。

判据：
1. 模型里出现的每个索引名，必须要么在 ``alembic/index_baseline.json``
   （001–007 历史迁移已覆盖的存量），要么出现在 ``revision >= 008`` 的版本脚本里。
2. 基线里的索引名不能变成「幽灵」：它必须仍存在于模型，或被某个 revision
   显式 ``DROP INDEX``（说明确实迁移过）。
3. 历史 revision 是**冻结记录**：已发布的脚本不许改名、不许改写，新变更只能追加 008+。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PACKAGES = BACKEND / "packages"
VERSIONS = BACKEND / "alembic" / "versions"
BASELINE = BACKEND / "alembic" / "index_baseline.json"

#: 基线之后的第一个可用 revision 号。新增 schema 变更必须从这个号起追加。
_BASELINE_LAST_REVISION = 7

_REVISION_RE = re.compile(r'^revision:\s*str\s*=\s*"(\d+)"', re.MULTILINE)


def _model_index_names() -> dict[str, set[str]]:
    """索引名 → 定义它的模型文件（便于失败时定位）。"""
    found: dict[str, set[str]] = {}
    for path in sorted(PACKAGES.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - 语法错误由 ruff/pytest 其它环节暴露
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            called = getattr(fn, "id", None) or getattr(fn, "attr", None)
            if called != "Index" or not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.setdefault(first.value, set()).add(str(path.relative_to(BACKEND)))
    return found


def _revision_texts() -> dict[int, str]:
    """revision 编号 → 版本脚本正文。"""
    out: dict[int, str] = {}
    for path in sorted(VERSIONS.glob("*.py")):
        if path.name.startswith("__"):
            continue
        match = _REVISION_RE.search(path.read_text(encoding="utf-8"))
        if match:
            out[int(match.group(1))] = path.read_text(encoding="utf-8")
    return out


def _post_baseline_text() -> str:
    """只收 ``> _BASELINE_LAST_REVISION`` 的增量脚本正文。"""
    return "\n".join(text for rev, text in _revision_texts().items() if rev > _BASELINE_LAST_REVISION)


def _baseline() -> dict:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def test_new_model_index_requires_incremental_migration() -> None:
    model_indexes = _model_index_names()
    baseline = set(_baseline()["covered_by_frozen_revisions"])
    increments = _post_baseline_text()

    missing = sorted(name for name in model_indexes if name not in baseline and name not in increments)
    detail = "\n  ".join(f"{name}（{', '.join(sorted(model_indexes[name]))}）" for name in missing)
    assert not missing, (
        f"以下索引只写在模型里，既有库不会创建（新库快、老库慢）。"
        f"请新增 revision >= 00{_BASELINE_LAST_REVISION + 1} 执行 CREATE INDEX，"
        f"或确认确实不需要：\n  {detail}"
    )


def test_baseline_entries_are_not_ghosts() -> None:
    model_indexes = _model_index_names()
    increments = _post_baseline_text()

    ghosts = sorted(
        name for name in _baseline()["covered_by_frozen_revisions"] if name not in model_indexes and f"DROP INDEX IF EXISTS {name}" not in increments
    )
    assert not ghosts, "基线里的索引既不在模型、也没有被任何 revision 删除，请从 alembic/index_baseline.json 清理：\n  " + "\n  ".join(ghosts)


def test_frozen_revisions_are_intact() -> None:
    """历史 revision 不许改名/删除：已上线环境的 ``alembic_version`` 表里存的就是这些号。"""
    expected = set(_baseline()["frozen_revisions"])
    on_disk = {f"{rev:03d}" for rev in _revision_texts() if rev <= _BASELINE_LAST_REVISION}
    assert on_disk == expected, (
        "历史 revision 与基线登记不一致（历史脚本是冻结记录，只能追加不能改）：\n"
        f"  磁盘有而基线无：{sorted(on_disk - expected) or '无'}\n"
        f"  基线登记而磁盘无：{sorted(expected - on_disk) or '无'}"
    )


def test_new_revisions_are_numbered_after_baseline() -> None:
    """增量 revision 必须从基线之后连续编号，避免把新变更塞回已发布的历史脚本。"""
    revs = sorted(rev for rev in _revision_texts() if rev > _BASELINE_LAST_REVISION)
    if not revs:
        # 尚未新增 schema 变更时属正常；一旦新增，编号仍须从基线之后连续。
        return
    first = _BASELINE_LAST_REVISION + 1
    assert revs[0] == first, f"首个增量 revision 应为 {first:03d}，实际 {revs[0]:03d}"
    assert revs == list(range(first, revs[-1] + 1)), f"增量 revision 编号不连续：{revs}"
