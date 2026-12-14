"""技能包文件存储：按租户/slug 目录落盘。

布局：`{skills_data_root}/{tenant_id}/{slug}/SKILL.md` + 附属文件。
导入（import_service）与删除（SkillService.delete_skill）均通过本模块操作磁盘。
"""

from __future__ import annotations

import io
import re
import shutil
import zipfile
from pathlib import Path
from uuid import UUID

from miles_core.config import get_settings
from miles_core.logging import get_logger

logger = get_logger(__name__)

SKILL_MD_FILENAME = "SKILL.md"
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")

#: 导出归档里技能目录的顶层容器名。与 ``SkillImportService.import_zip`` 的
#: 「解压后须含 skills/」约定对称 —— 导出物因此可以直接再导入。
EXPORT_ROOT_DIR = "skills"

#: 导出时跳过的目录（运行残留，不是技能内容）。
_EXPORT_SKIP_DIRS = frozenset({"__pycache__"})

#: 导出时跳过的字节码后缀。
_EXPORT_SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})


def skill_slug_from_folder(name: str) -> str:
    """目录名 → slug；导入时以子目录名为准，冲突策略见 overwrite_existing。"""
    raw = name.strip()
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")
    if s and _SLUG_RE.match(s):
        return s[:128]
    digest = re.sub(r"[^a-zA-Z0-9]+", "", raw)[:32]
    return (digest or "skill")[:128]


def skills_data_root() -> Path:
    """解析 SKILLS_DATA_ROOT；相对路径时锚定 backend 目录并确保存在。"""
    settings = get_settings()
    root = Path(settings.skills_data_root)
    if not root.is_absolute():
        backend_dir = Path(__file__).resolve().parents[3]
        root = backend_dir / root
    root.mkdir(parents=True, exist_ok=True)
    return root


def tenant_skills_root(tenant_id: UUID) -> Path:
    """单租户技能根目录。"""
    p = skills_data_root() / str(tenant_id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def skill_package_dir(tenant_id: UUID, slug: str) -> Path:
    """单个技能包目录（无 trailing slash 语义差异）。"""
    return tenant_skills_root(tenant_id) / slug


def ensure_skill_md(path: Path, name: str, description: str | None = None) -> Path:
    """目录已存在但无 SKILL.md 时补写模板（create_skill 遗留路径）。"""
    from miles_portal.tenant.skills.skill_md import build_skill_md

    skill_md = path / SKILL_MD_FILENAME
    if not skill_md.exists():
        skill_md.write_text(build_skill_md(name, description), encoding="utf-8")
    return skill_md


def _safe_rel_path(tenant_id: UUID, slug: str, rel_path: str) -> Path:
    """把相对路径解析到技能包目录内，越界一律拒绝。

    此前用 ``str(target).startswith(str(base))`` 判定，属**前缀**比较而非**路径**比较：
    ``base=/data/<tenant>/demo`` 时，``../demo-secret/x`` 解析成
    ``/data/<tenant>/demo-secret/x``，它确实以 ``base`` 开头（字符串层面），于是被放行
    —— 同租户下可跨技能读写对方文件。改用 ``is_relative_to`` 做真正的路径包含判断，
    并显式拒绝绝对路径（``base / "/etc/passwd"`` 会丢弃 base）。
    """
    raw = (rel_path or "").strip()
    if not raw:
        raise ValueError("非法路径")
    candidate = Path(raw)
    if candidate.is_absolute() or candidate.drive:
        raise ValueError("非法路径")
    base = skill_package_dir(tenant_id, slug).resolve()
    target = (base / candidate).resolve()
    if not target.is_relative_to(base):
        raise ValueError("非法路径")
    return target


def _copy_entries(src_dir: Path, dest_dir: Path) -> None:
    """递归复制目录内容，**跳过符号链接**。

    符号链接会指向技能包之外（``/etc/passwd``、``~/.ssh/id_rsa``）。``shutil`` 的
    ``copytree`` 默认 ``symlinks=False``，即**解引用**：克隆来的 Git 仓库里放一个
    ``leak -> /etc/passwd``，导入后其内容就成了可经 ``GET /{id}/files`` 下载的技能文件。
    跳过（而不是复制链接本身）才能同时避免「导入后再读仍可穿越」。
    """
    for item in src_dir.iterdir():
        if item.is_symlink():
            logger.warning("技能包含符号链接，已跳过: %s", item)
            continue
        target = dest_dir / item.name
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            _copy_entries(item, target)
        elif item.is_file():
            shutil.copy2(item, target)


def copy_skill_tree(src_dir: Path, dest_dir: Path) -> None:
    """导入时整目录复制；dest 已存在则先 rmtree 再写入（跳过符号链接）。"""
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    _copy_entries(src_dir, dest_dir)


def remove_skill_dir(tenant_id: UUID, slug: str) -> None:
    """软删技能包时同步清理磁盘（delete_skill）。"""
    d = skill_package_dir(tenant_id, slug)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


def remove_tenant_skills(tenant_id: UUID) -> None:
    """purge_tenant_data 硬删租户时调用。"""
    d = tenant_skills_root(tenant_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


def build_skill_zip(tenant_id: UUID, slug: str) -> bytes:
    """把技能目录打包为 zip；路径为 ``skills/{slug}/<relative>``。

    顶层 ``skills/`` 与 ``import_zip`` 的前置约定对称，故导出物可直接再导入。
    ``__pycache__`` / 点开头文件（``.DS_Store``、``.git`` 等）与字节码后缀跳过 ——
    它们是运行残留，带出去只在再导入时污染新版技能内容。目录不存在抛
    ``FileNotFoundError``（调用方转 404）。
    """
    base = skill_package_dir(tenant_id, slug)
    if not base.is_dir():
        raise FileNotFoundError(slug)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(base)
            if any(part.startswith(".") or part in _EXPORT_SKIP_DIRS for part in rel.parts):
                continue
            if path.suffix.lower() in _EXPORT_SKIP_SUFFIXES:
                continue
            # 符号链接在 rglob 里以文件形式出现，``zf.write`` 会解引用并把目标内容打进
            # 归档（导出物发给别人 = 泄漏本机文件）。导入侧已跳过链接，此处再兜一层。
            if path.is_symlink():
                logger.warning("技能包含符号链接，已跳过导出: %s", path)
                continue
            zf.write(path, arcname=f"{EXPORT_ROOT_DIR}/{slug}/{rel.as_posix()}")
    return buf.getvalue()


def read_skill_md(tenant_id: UUID, slug: str) -> str:
    """读取 SKILL.md；不存在返回空串（agents.context 注入用）。"""
    p = skill_package_dir(tenant_id, slug) / SKILL_MD_FILENAME
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8")


def write_skill_md(tenant_id: UUID, slug: str, content: str) -> None:
    """仅写 SKILL.md（create_blank）。"""
    d = skill_package_dir(tenant_id, slug)
    d.mkdir(parents=True, exist_ok=True)
    (d / SKILL_MD_FILENAME).write_text(content, encoding="utf-8")


def write_file(tenant_id: UUID, slug: str, rel_path: str, content: str) -> None:
    """写相对路径文件；resolve 后须在技能根下，防止路径穿越。"""
    target = _safe_rel_path(tenant_id, slug, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def delete_file(tenant_id: UUID, slug: str, rel_path: str) -> None:
    """删除相对路径文件；禁止删除 SKILL.md 与路径穿越。

    保护 SKILL.md 必须比**解析后**的路径，而不是原始字符串：``demo/../demo/SKILL.md``
    这类写法逐字不等于 ``SKILL.md``，却能 resolve 到同一个文件。
    """
    rel = rel_path.strip().lstrip("/")
    if not rel:
        raise ValueError("不可删除 SKILL.md")
    base = skill_package_dir(tenant_id, slug).resolve()
    target = _safe_rel_path(tenant_id, slug, rel)
    if target == base / SKILL_MD_FILENAME:
        raise ValueError("不可删除 SKILL.md")
    if not target.is_file():
        raise FileNotFoundError(rel_path)
    target.unlink()


def read_file(tenant_id: UUID, slug: str, rel_path: str) -> str:
    """读相对路径；越界抛 ``ValueError``，不存在抛 ``FileNotFoundError``。"""
    target = _safe_rel_path(tenant_id, slug, rel_path)
    if not target.is_file():
        raise FileNotFoundError(rel_path)
    return target.read_text(encoding="utf-8")


def list_file_tree(tenant_id: UUID, slug: str) -> list[dict]:
    """递归列出文件树，供 GET /{id}/files；节点含 name/path/type/children。"""
    root = skill_package_dir(tenant_id, slug)
    if not root.exists():
        return []

    def walk(dir_path: Path, prefix: str = "") -> list[dict]:
        nodes: list[dict] = []
        for child in sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            rel = f"{prefix}/{child.name}" if prefix else child.name
            # 符号链接既可能指到包外（暴露外部文件名），也可能成环（``a -> ..`` 递归到
            # RecursionError 把整个文件树接口打挂）。不列出、不进入。
            if child.is_symlink():
                continue
            if child.is_dir():
                nodes.append({"name": child.name, "path": rel, "type": "dir", "children": walk(child, rel)})
            else:
                nodes.append({"name": child.name, "path": rel, "type": "file"})
        return nodes

    return walk(root)


def discover_skill_dirs(scan_root: Path) -> list[Path]:
    """扫描可导入的技能目录。

    - 若 scan_root 根下有 SKILL.md → 视为单个技能（根即包目录）；
    - 否则只认一级子目录且内含 SKILL.md（ZIP 的 skills/、Git 的 skills/ 等）。
    """
    found: list[Path] = []
    if not scan_root.is_dir():
        return found
    skill_md_at_root = scan_root / SKILL_MD_FILENAME
    if skill_md_at_root.is_file():
        return [scan_root]
    for child in sorted(scan_root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if (child / SKILL_MD_FILENAME).is_file():
            found.append(child)
    return found


def resolve_import_path(path_str: str) -> Path:
    """本地导入路径：绝对路径原样 resolve；相对路径相对 backend 目录。"""
    p = Path(path_str.strip()).expanduser()
    if not p.is_absolute():
        backend_dir = Path(__file__).resolve().parents[3]
        p = (backend_dir / p).resolve()
    return p
