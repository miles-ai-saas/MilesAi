"""冻结 ``miles_portal/tenant/`` 内部的域间耦合，防止「平行域」退化成泥球。

背景
----
``.importlinter`` 的契约都在**包级**（``miles_core`` / ``miles_ai`` / ``miles_portal`` …），
它们看不见 ``miles_portal.tenant.tools`` → ``miles_portal.tenant.flows`` 这类**包内**边。
而 ``tenant/`` 有 24 个域、约 450 个源文件，域间边若不设基线就会随每个新需求悄悄增长：
先是 1 条「就调一下这个 service」，半年后就是几十条、彼此成环、谁都改不动。

实测（2026-12）：72 条边、216 处引用，强连通分量为
``{a2a, agents, auth, flows, generative, system, tools}``。绝大多数是**固有**的：

- ``agents → {tools, flows, kb, hooks, compliance, prompts, …}``：Agent 编排本就要调各域
  能力（工具执行、流程运行、知识检索、钩子、合规扫描、提示词模板）。
- ``tools → {agents, flows, kb, mcp, generative, …}``：工具执行器实现具体工具，
  反过来 ``agents → tools``，属编排核心的天然环。
- ``system ↔ auth``：身份域要读系统配置，系统管理要管账号 —— 同一件事的两面。
- ``generative → a2a`` 与 ``a2a → generative``：生成任务与 A2A 对话互相发起。

所以这里**不做重构**（拆环需要插件化注册，属独立设计决策），而是把当前边集与环
**冻结**：新增任何一条域间边都会失败，迫使改动者显式评估「这是不是又一条该下沉到
``miles_core.models`` / ``miles_common`` 或经服务复用的边」。收窄同样要改基线，
所以列表本身有可审计性。

基线从 81 收窄到 72（2026-12）：消掉的 9 条全部是**假耦合**，改动前没有一条对应真实调用

- 5 条是 ORM 经租户域 re-export 壳绕行（``a2a → skills``、``agents → mcp``、
  ``monitor → {compliance, marketplace}``、``workbench → prompts``）：ORM 定义早已在
  ``miles_core.models``，直接引中立层即可，import 边随即消失；
- 1 条是 ``tags → categories``：只为拿 ``slugify``，而它本就是 ``miles_common.slug``
  的转手导出；
- 1 条是 ``monitor → tasks``：只为复用 ``TaskSummary`` 这个纯 DTO，已下沉
  ``miles_common.schemas.task``（与 ``schemas/tag.py`` 同一约定）；
- 2 条是 ``{attachments, generative} → kb``：为了「算租户存储用量」，而那个模块统计的是
  知识库文档 **加** 附件、扣的是 ``Tenant.max_storage_mb``，与知识库无关 —— 已下沉
  ``miles_core.storage_quota``，``kb.services.quota`` 只留知识库条数上限与配额页拼装。

这四类都是「删 import、指对位置」，不改任何行为；剩下的 72 条才真正表示「A 调了 B 的行为」。

与 ``tests/test_domain_layer_boundary.py`` 的分工：那边管「域放在哪」，
这边管「域之间能怎么连」。
"""

from __future__ import annotations

import re
from collections import defaultdict

from tests.paths import PACKAGES

_TENANT = PACKAGES / "miles-portal" / "src" / "miles_portal" / "tenant"

#: 只认 import 语句行（注释里提到模块名不算边）。
_IMPORT_RE = re.compile(r"miles_portal\.tenant\.([a-z0-9_]+)")
_IMPORT_LINE_RE = re.compile(r"^\s*(?:from|import)\s")

#: 冻结的域间边集合。**只允许删除，不允许新增。**
#: 新增一条时必须先回答：能否改成「经 ``miles_core.models`` 共读」或「复用对方 service」？
#: 若确实无法避免（例如新增一个必须调某域的内置工具），再加进这里并写明理由。
_FROZEN_EDGES = frozenset(
    {
        ("a2a", "agents"),
        ("a2a", "attachments"),
        ("a2a", "audit_log"),
        ("a2a", "generative"),
        ("a2a", "models"),
        ("agents", "a2a"),
        ("agents", "attachments"),
        ("agents", "categories"),
        ("agents", "compliance"),
        ("agents", "flows"),
        ("agents", "generative"),
        ("agents", "hooks"),
        ("agents", "kb"),
        ("agents", "models"),
        ("agents", "prompts"),
        ("agents", "skills"),
        ("agents", "system"),
        ("agents", "tags"),
        ("agents", "tools"),
        ("auth", "audit_log"),
        ("auth", "system"),
        ("compliance", "attachments"),
        ("compliance", "models"),
        ("eval", "agents"),
        ("eval", "models"),
        ("flows", "attachments"),
        ("flows", "compliance"),
        ("flows", "generative"),
        ("flows", "hooks"),
        ("flows", "kb"),
        ("flows", "models"),
        ("flows", "prompts"),
        ("flows", "system"),
        ("flows", "tags"),
        ("flows", "tools"),
        ("generative", "a2a"),
        ("generative", "agents"),
        ("generative", "attachments"),
        ("generative", "compliance"),
        ("generative", "media_assets"),
        ("generative", "models"),
        ("generative", "tasks"),
        ("kb", "models"),
        ("kb", "tasks"),
        ("marketplace", "agents"),
        ("marketplace", "flows"),
        ("marketplace", "kb"),
        ("marketplace", "tags"),
        ("media_assets", "attachments"),
        ("media_assets", "kb"),
        ("media_assets", "tasks"),
        ("prompts", "categories"),
        ("prompts", "tags"),
        ("skills", "categories"),
        ("skills", "mcp"),
        ("skills", "tags"),
        ("system", "audit_log"),
        ("system", "auth"),
        ("system", "generative"),
        ("system", "kb"),
        ("tools", "agents"),
        ("tools", "attachments"),
        ("tools", "categories"),
        ("tools", "compliance"),
        ("tools", "flows"),
        ("tools", "generative"),
        ("tools", "hooks"),
        ("tools", "kb"),
        ("tools", "mcp"),
        ("tools", "models"),
        ("tools", "skills"),
        ("tools", "tags"),
    }
)

#: 已接受的域间环（强连通分量）。新增环通常意味着两个本应平行的域开始互相依赖。
_FROZEN_CYCLES = (("a2a", "agents", "auth", "flows", "generative", "system", "tools"),)


def _domain_dirs() -> set[str]:
    """``tenant/`` 下的域目录（排除 ``__pycache__``；顶层的 ``router.py`` 不是域）。"""
    assert _TENANT.is_dir(), f"tenant/ 不存在，扫描面已失效：{_TENANT}"
    return {child.name for child in _TENANT.iterdir() if child.is_dir() and child.name != "__pycache__"}


def _domain_edges() -> set[tuple[str, str]]:
    """扫出 ``tenant/<A>`` → ``tenant/<B>`` 的真实 import 边（A != B）。"""
    known = _domain_dirs()
    edges: set[tuple[str, str]] = set()
    for path in sorted(_TENANT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        parts = path.relative_to(_TENANT).parts
        if len(parts) < 2:
            continue  # tenant/__init__.py、tenant/router.py 属装配层，不是域
        source = parts[0]
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if _IMPORT_LINE_RE.match(line) is None:
                continue
            for match in _IMPORT_RE.finditer(line):
                target = match.group(1)
                if target != source and target in known:
                    edges.add((source, target))
    return edges


def _strongly_connected_components(edges: set[tuple[str, str]]) -> list[tuple[str, ...]]:
    """Tarjan SCC，返回结点数 > 1 的分量（按字母序，便于与基线比对）。"""
    adjacency: dict[str, set[str]] = defaultdict(set)
    for src, dst in edges:
        adjacency[src].add(dst)
        adjacency.setdefault(dst, set())

    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[tuple[str, ...]] = []
    counter = 0

    def visit(node: str) -> None:
        nonlocal counter
        index[node] = lowlink[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for neighbour in adjacency[node]:
            if neighbour not in index:
                visit(neighbour)
                lowlink[node] = min(lowlink[node], lowlink[neighbour])
            elif neighbour in on_stack:
                lowlink[node] = min(lowlink[node], index[neighbour])
        if lowlink[node] == index[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                cycles.append(tuple(sorted(component)))

    for node in sorted(adjacency):
        if node not in index:
            visit(node)
    return tuple(sorted(cycles))


def test_scan_surface_is_intact() -> None:
    """守卫自身防呆：扫描面退化时后两条断言会**静默通过**（空集减空集）。"""
    assert len(_domain_dirs()) >= 20, f"只扫到 {len(_domain_dirs())} 个域目录，扫描面疑似失效：{_TENANT}"
    assert len(_domain_edges()) >= 50, f"只扫到 {len(_domain_edges())} 条域间边，正则或目录结构已失效"


def test_no_new_domain_to_domain_edges() -> None:
    """新增域间边必须显式登记 —— ``import-linter`` 管不到包内边，这是唯一防线。"""
    new_edges = sorted(_domain_edges() - _FROZEN_EDGES)
    assert not new_edges, (
        "tenant/ 出现新的域间依赖（包内边不在 import-linter 覆盖范围内）：\n"
        + "\n".join(f"  {src} -> {dst}" for src, dst in new_edges)
        + "\n先评估能否改为：① 经 `miles_core.models.<域>` 共读；② 复用对方 service；"
        "\n③ 若属跨域编排，收敛到调用方而不是双方互调。确无他法再加进 "
        "tests/test_tenant_domain_coupling.py 的 _FROZEN_EDGES 并写明理由。"
    )


def test_frozen_edges_are_not_stale() -> None:
    """反向：基线里不能留着已断开的边，否则基线失去可审计性。"""
    stale = sorted(_FROZEN_EDGES - _domain_edges())
    assert not stale, "以下域间边已不存在（耦合被解掉后要同步删除基线条目）：\n" + "\n".join(f"  {src} -> {dst}" for src, dst in stale)


def test_accepted_cycles_match_baseline() -> None:
    """把已知的域间环锁成断言：环变了就必须显式复核，而不是无声扩散。"""
    actual = _strongly_connected_components(_domain_edges())
    assert actual == _FROZEN_CYCLES, (
        "域间环的结构变了（新增环或旧环被拆）：\n"
        f"  实际: {[list(c) for c in actual]}\n"
        f"  期望: {[list(c) for c in _FROZEN_CYCLES]}\n"
        "新增环通常说明两个本应平行的域开始互相依赖；拆掉环是改进，按新结构更新基线即可。"
    )


def test_views_do_not_import_repositories() -> None:
    """L0 不得绕过 L1：``views`` 只能经 ``services``，不得直接 import ``repositories``。

    现状为零违规；这条把「界面层 / 用例层 / 仓储层」的区分从文档口径变成可执行断言。
    仓储模块形态不统一（``repositories/xxx.py`` 与单文件 ``repository.py`` 都有），
    故按「导入路径里出现 repositories / repository 段」判定。
    """
    pattern = re.compile(r"from\s+miles_portal\.tenant\.[a-z0-9_]+\.(?:repositories|repository)\b")
    views = [p for p in sorted(_TENANT.rglob("views/**/*.py")) if "__pycache__" not in p.parts]
    assert len(views) >= 30, f"只扫到 {len(views)} 个 views 文件，扫描面疑似失效：{_TENANT}"
    offenders: list[str] = []
    for path in views:
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            if pattern.search(line):
                offenders.append(f"  {path.relative_to(_TENANT.parents[4])}:{lineno}")
    assert not offenders, "以下 views 直接依赖 repositories，应改为经 services 调用：\n" + "\n".join(sorted(set(offenders)))


def test_docs_quote_the_real_baseline() -> None:
    """``docs/architecture/layering.md`` 里写的边数必须与基线一致。

    为什么值得一条测试：那份文档用「81 条边 / 7 节点环」解释为什么不做目录搬迁，
    读者据此判断风险。基线收窄后文档若还写着旧数字，结论看起来仍然成立，但依据已经
    是错的 —— 后来的人会拿它当「耦合没变过」的证据。数字漂移在文字里不会报错。
    """
    doc = (PACKAGES.parents[1] / "docs" / "architecture" / "layering.md").read_text(encoding="utf-8")
    expected = f"{len(_FROZEN_EDGES)} 条边"
    assert expected in doc, f"docs/architecture/layering.md 未写明当前基线「{expected}」（基线与文档已脱钩）"

    cycle_size = str(sum(len(component) for component in _FROZEN_CYCLES))
    assert f"{cycle_size} 节点环" in doc, f"layering.md 未写明环规模「{cycle_size} 节点环」"
