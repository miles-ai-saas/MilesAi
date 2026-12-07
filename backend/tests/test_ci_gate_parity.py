"""守 ``make check`` 与 CI 后端 job 的门禁等价性。

失败模式：新增一道 CI 门禁（或调整 ``make check`` 依赖）后两边不再等价。
本地 ``make check`` 全绿、推上去 CI 变红，而 Makefile 注释还写着「复刻 CI 后端 job」，
足以让人相信自己已经跑过同样的检查。

真实事故：``types-check-backend``（mypy）此前完全不存在，而它是唯一能抓到
「协程漏 await」「调用少传参数」的门禁——裸语句 ``mark_deleted(entity)`` 不 await 时
不报错、只是静默不执行，``ruff`` 的启用规则集不含该项，测试又把被测函数整体 mock 掉，
于是「删接口返回 200 但什么都没删」「RAG 检索每次 TypeError」都能长期绿灯上线。

判据分三层：
1. 工作流里的每个后端 step 都必须在映射表登记（新增 step 不登记即失败，逼人判断是否要进 check）；
2. 映射到的每个 make target 都必须（含传递依赖）出现在 ``check`` 的依赖闭包里；
3. 反向：``check`` 里除了「CI 不跑的本地附加项」之外，每个 target 都要能对上 CI 的某道门禁。
"""

from __future__ import annotations

import re

from tests.paths import BACKEND_ROOT

_REPO_ROOT = BACKEND_ROOT.parent
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "lint.yml"
_MAKEFILE = _REPO_ROOT / "Makefile"

#: 仅准备环境、无检查语义的 step（新增必须在此登记，否则会被当成漏登记的门禁）。
_CI_SETUP_STEPS: frozenset[str] = frozenset({"Install backend (uv workspace)"})

#: CI 后端 step 名 → 对应的 make target。
#: ``None`` 表示该 step 由其它 target 覆盖（例如纯 pytest 守卫，随 ``test-backend`` 跑完）。
_CI_STEP_TARGETS: dict[str, str | None] = {
    "Ruff format check": "format-check-backend",
    "Ruff lint": "lint-backend",
    "Package layering guard（import-linter）": "layers-check",
    "Type guard（mypy：参数个数/名称/重载/漏 await）": "types-check-backend",
    "Source file line limit（≥500 禁止合入）": "check-line-limit",
    "OpenAPI snapshot check": "openapi-check",
    "Backend tests": "test-backend",
}

#: ``check`` 里允许出现、但 CI 后端 job 不跑的 target（本地附加项，须在此显式登记理由）。
_LOCAL_ONLY_ALLOWED: dict[str, str] = {}


def _backend_step_names() -> list[str]:
    """从工作流里取 ``backend`` job 的 step ``name:``，并断言该 job 确实存在。"""
    text = _WORKFLOW.read_text(encoding="utf-8")
    backend = re.search(r"^  backend:\n(.*?)(?=^  \w+:\n|\Z)", text, re.MULTILINE | re.DOTALL)
    assert backend is not None, f"未在 {_WORKFLOW.name} 找到 backend job（改名？映射表需同步）"
    names = re.findall(r"^      - name: (.+)$", backend.group(1), re.MULTILINE)
    assert names, "backend job 未解析出任何具名 step，守卫会静默空转"
    return names


def _target_deps(target: str) -> set[str]:
    """解析 Makefile 某 target 的依赖闭包（只看 ``a b c: deps`` 形式，不展开食谱）。"""
    text = _MAKEFILE.read_text(encoding="utf-8")
    edges: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith(("\t", " ")) or ":" not in line or line.startswith("#"):
            continue
        head, _, rest = line.partition(":")
        if head.startswith(".") or not head.strip():
            continue
        # `a: b c ## 中文注释` —— 注释与依赖同处一行，须先截断再切分。
        deps = rest.split("##", 1)[0].split()
        edges[head.strip()] = deps

    seen: set[str] = set()
    stack = [target]
    while stack:
        node = stack.pop()
        for dep in edges.get(node, []):
            if dep not in seen:
                seen.add(dep)
                stack.append(dep)
    return seen


def test_every_ci_backend_step_is_mapped() -> None:
    """新增 CI 后端门禁必须登记：未登记就没人判断它是否也该进 ``make check``。"""
    unmapped = [name for name in _backend_step_names() if name not in _CI_STEP_TARGETS and name not in _CI_SETUP_STEPS]
    assert not unmapped, (
        "CI 后端 job 出现未登记的门禁 step（请判断是否加入 `make check`，然后在 "
        "tests/test_ci_gate_parity.py::_CI_STEP_TARGETS 登记）：\n" + "\n".join(f"  - {name}" for name in unmapped)
    )


def test_make_check_covers_every_ci_gate() -> None:
    """``make check`` 必须覆盖 CI 后端 job 的每一道门禁。"""
    deps = _target_deps("check")
    assert deps, "未解析出 `check` 的任何依赖，守卫会静默空转"

    missing: list[str] = []
    for step, target in _CI_STEP_TARGETS.items():
        if target is None:
            continue
        if target not in deps:
            missing.append(f"  {step}  →  期望 target `{target}` 出现在 `check` 依赖中")

    assert not missing, "`make check` 未覆盖以下 CI 门禁（本地会假绿、CI 变红）：\n" + "\n".join(missing)


def test_make_check_has_no_unaccounted_targets() -> None:
    """反向断言：``check`` 里的每个 target 要么对应 CI 门禁，要么在本地附加项白名单登记。"""
    deps = _target_deps("check")
    ci_targets = {target for target in _CI_STEP_TARGETS.values() if target is not None}
    unaccounted = sorted(deps - ci_targets - set(_LOCAL_ONLY_ALLOWED))
    assert not unaccounted, (
        "`check` 含以下 CI 后端 job 不跑的 target：\n"
        + "\n".join(f"  - {name}" for name in unaccounted)
        + "\n它们会让本地门禁比 CI 更严（可接受），但请确认是有意为之并在 _LOCAL_ONLY_ALLOWED 登记理由。"
    )


def test_mypy_gate_covers_every_workspace_package() -> None:
    """``[tool.mypy].mypy_path`` 必须覆盖工作区每个包，否则新包静默免疫类型门禁。

    与上面三步互补：前三条守「门禁在不在」，这条守「门禁看得见哪些代码」。
    新增包忘了登记时 mypy 仍以 0 错误通过——它只是没检查那个包。
    """
    pyproject = (BACKEND_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = re.search(r"^\[tool\.mypy\]$(.*?)(?=^\[|\Z)", pyproject, re.MULTILINE | re.DOTALL)
    assert block, "pyproject.toml 缺少 [tool.mypy] 配置"
    configured = {line.strip().strip('"').strip(",") for line in re.findall(r'^\s*"(packages/[^"]+)"', block.group(1), re.MULTILINE)}
    assert configured, "[tool.mypy].mypy_path 未解析出任何 packages/*/src，守卫会静默空转"

    on_disk = {f"packages/{path.name}/src" for path in (BACKEND_ROOT / "packages").iterdir() if (path / "src").is_dir()}
    uncovered = sorted(on_disk - configured)
    assert not uncovered, "以下工作区包不在 [tool.mypy].mypy_path 中（类型门禁看不到它们）：\n" + "\n".join(f"  - {item}" for item in uncovered)

    dead = sorted(item for item in configured if not (BACKEND_ROOT / item).is_dir())
    assert not dead, "mypy_path 里有不存在的目录（拼写错误会让整条门禁静默失效）：\n" + "\n".join(f"  - {item}" for item in dead)
