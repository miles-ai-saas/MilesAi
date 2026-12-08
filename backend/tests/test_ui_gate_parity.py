"""守 ``ui/scripts/check-*.mjs`` 的接线完整性：脚本存在 ≠ 门禁生效。

失败模式：加了一个纯 Node 检查脚本，但忘了三件接线中的任意一件 ——
``ui/package.json`` 的 npm script、``Makefile`` 的 target、CI 的 job。三种漏法都**静默**：
本地 ``make check-ui`` 不跑它、CI 也不跑它，脚本躺在仓库里看起来像道门禁，实际从不执行。

本仓已发生过两次「约定写在文档里、没有任何东西执行」（feature 跨域 import、前端目录规范），
故把「脚本 → npm script → make → CI」这条链锁成断言。

反向也判：某处引用了 ``ui/scripts/*.mjs`` 但文件不存在（改名/删除后忘了改接线），同样失败。
"""

from __future__ import annotations

import json
import re

from tests.paths import BACKEND_ROOT

_REPO_ROOT = BACKEND_ROOT.parent
_UI = _REPO_ROOT / "ui"
_SCRIPTS = _UI / "scripts"
_PACKAGE_JSON = _UI / "package.json"
_MAKEFILE = _REPO_ROOT / "Makefile"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "lint.yml"


def _check_scripts() -> list[str]:
    """``ui/scripts/`` 下的门禁脚本文件名（相对 ui/）。"""
    assert _SCRIPTS.is_dir(), f"缺少 {_SCRIPTS}（目录改名？）"
    names = sorted(path.name for path in _SCRIPTS.glob("check-*.mjs"))
    assert names, f"{_SCRIPTS} 下没有任何 check-*.mjs，扫描面疑似失效"
    return names


def _npm_scripts() -> dict[str, str]:
    data = json.loads(_PACKAGE_JSON.read_text(encoding="utf-8"))
    scripts = data.get("scripts") or {}
    assert scripts, f"{_PACKAGE_JSON} 没有 scripts 段"
    return {name: str(command) for name, command in scripts.items()}


def test_every_script_has_an_npm_script() -> None:
    """每个门禁脚本都要有一条 npm script 指向它，否则只能靠人记得手敲路径。"""
    scripts = _npm_scripts()
    missing = [name for name in _check_scripts() if not any(f"scripts/{name}" in command for command in scripts.values())]
    assert not missing, "以下门禁脚本没有对应的 npm script（make 与 CI 都通过 npm script 调用）：\n" + "\n".join(f"  ui/scripts/{name}" for name in missing)


def _gate_scripts() -> dict[str, str]:
    """真正调用检查脚本的 npm script（``check:ui`` 这类聚合脚本不算）。"""
    gates = {name: command for name, command in _npm_scripts().items() if "scripts/check-" in command}
    assert gates, "ui/package.json 里没有任何调用 ui/scripts/check-*.mjs 的脚本"
    return gates


def test_every_gate_script_is_callable_from_make() -> None:
    """每个门禁脚本的 npm script 都必须被某个 make target 调用。

    只挂 npm script 而不进 Makefile 时，本地开发者跑 ``make check-ui`` 会漏掉它。
    """
    makefile = _MAKEFILE.read_text(encoding="utf-8")
    missing = [name for name in sorted(_gate_scripts()) if f"npm run {name}" not in makefile]
    assert not missing, "以下 npm 门禁脚本没有任何 make target 调用（make check-ui 会漏跑）：\n" + "\n".join(f"  npm run {name}" for name in missing)


def test_aggregate_check_ui_covers_every_gate() -> None:
    """``check:ui`` 是给人手敲的聚合入口，必须真的把每道门禁串起来。"""
    aggregate = _npm_scripts().get("check:ui")
    if aggregate is None:
        return  # 没有聚合脚本时不判（make check-ui 已经是唯一入口）
    missing = sorted(name for name in _gate_scripts() if f"npm run {name}" not in aggregate)
    assert not missing, f"`check:ui` 漏掉了以下门禁：{missing}（聚合入口与实际门禁已脱钩）"


def test_every_script_runs_in_ci() -> None:
    """每个门禁脚本都必须在 CI 里被执行 —— 否则本地绿、CI 也绿，但谁都没跑过它。"""
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    missing = [name for name in _check_scripts() if f"ui/scripts/{name}" not in workflow]
    assert not missing, "以下门禁脚本未在任何 CI job 中执行（等于没有门禁）：\n" + "\n".join(f"  ui/scripts/{name}" for name in missing)


def test_ci_references_only_existing_scripts() -> None:
    """反向：CI / Makefile 引用的 ``ui/scripts/*.mjs`` 必须真实存在（改名后忘了同步）。"""
    referenced: set[str] = set()
    for text in (_WORKFLOW.read_text(encoding="utf-8"), _MAKEFILE.read_text(encoding="utf-8")):
        referenced.update(match.group(1) for match in re.finditer(r"scripts/(check-[\w.-]+\.mjs)", text))
    assert referenced, "CI 与 Makefile 里都没解析出任何 ui/scripts 引用，守卫会静默空转"
    dead = sorted(name for name in referenced if not (_SCRIPTS / name).is_file())
    assert not dead, f"以下脚本被引用但文件不存在：{dead}"


def test_every_frontend_gate_is_in_check_ui() -> None:
    """每个前端门禁的 make target 都必须在 ``make check-ui`` 依赖里。

    这是本地对齐 CI 的唯一入口 —— 少一个依赖，开发者就会以为跑过全套。

    命名约定 ``check:<foo>`` → make target ``check-ui-<foo>``；从 npm script 反推而非
    写死清单，新增门禁自动纳入。
    """
    text = _MAKEFILE.read_text(encoding="utf-8")
    match = re.search(r"^check-ui:([^#\n]*)", text, re.MULTILINE)
    assert match is not None, "Makefile 里找不到 check-ui target"
    deps = set(match.group(1).split())

    expected = {f"check-ui-{name.split(':', 1)[1]}" for name in _gate_scripts()}
    assert expected, "未能从 npm 门禁脚本推导出任何 make target，守卫会静默空转"
    missing = sorted(expected - deps)
    assert not missing, f"make check-ui 缺少依赖：{missing}（本地会漏跑这些门禁）"
