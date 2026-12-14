"""技能包磁盘层（``skills/storage.py``）的边界与安全约束。

重点不是「能写能读」，而是**越界必须被拒**：

* 路径穿越判定曾是 ``str(target).startswith(str(base))`` —— 前缀比较而非路径比较。
  ``base=/data/<tid>/demo`` 时 ``../demo-secret/x`` 解析成 ``/data/<tid>/demo-secret/x``，
  字符串层面确实以 ``base`` 开头，于是同租户下可以读写**另一个技能包**的文件；
  反过来 ``base / "/etc/passwd"`` 会直接丢弃 base。
* 符号链接：``shutil.copytree`` 默认解引用，克隆来的 Git 仓库里放一个
  ``leak -> /etc/passwd``，导入后其内容就成了可下载的技能文件；``list_file_tree``
  遇到 ``a -> ..`` 这类环会递归到 ``RecursionError``，把文件树接口打挂。
"""

import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from miles_portal.tenant.skills import storage as storage_mod
from miles_portal.tenant.skills.storage import (
    EXPORT_ROOT_DIR,
    SKILL_MD_FILENAME,
    build_skill_zip,
    copy_skill_tree,
    delete_file,
    discover_skill_dirs,
    ensure_skill_md,
    list_file_tree,
    read_file,
    read_skill_md,
    remove_skill_dir,
    remove_tenant_skills,
    resolve_import_path,
    skill_package_dir,
    skill_slug_from_folder,
    skills_data_root,
    tenant_skills_root,
    write_file,
    write_skill_md,
)

TENANT = uuid4()


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """把 SKILLS_DATA_ROOT 指到临时目录，避免触碰真实存储。"""
    monkeypatch.setattr(storage_mod, "get_settings", lambda: type("_S", (), {"skills_data_root": str(tmp_path)})())
    return tmp_path


# ------------------------------------------------------------------ slug / 目录解析


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("my-skill", "my-skill"),
        ("  spaced_ok  ", "spaced_ok"),
        ("中文技能", "skill"),  # 无 ASCII 字符 → 兜底
        ("技能-abc", "abc"),
        ("a" * 200, "a" * 32),  # 超出 slug 长度上限 → 走摘要兜底分支
        ("", "skill"),
        ("!!!", "skill"),
    ],
)
def test_slug_from_folder_sanitizes(raw, expected):
    assert skill_slug_from_folder(raw) == expected


def test_skills_data_root_absolute_is_used_as_is(tmp_path, monkeypatch):
    root = tmp_path / "abs-root"
    monkeypatch.setattr(storage_mod, "get_settings", lambda: type("_S", (), {"skills_data_root": str(root)})())

    assert skills_data_root() == root
    assert root.is_dir(), "根目录应被创建"


def test_skills_data_root_relative_anchors_to_backend_src(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_mod, "get_settings", lambda: type("_S", (), {"skills_data_root": str(tmp_path)})())
    storage_file = Path(storage_mod.__file__).resolve()
    monkeypatch.setattr(
        storage_mod,
        "get_settings",
        lambda: type("_S", (), {"skills_data_root": "relative-dir"})(),
    )

    root = skills_data_root()

    assert root == storage_file.parents[3] / "relative-dir"
    assert root.is_dir()


def test_tenant_and_package_dirs_are_created(data_root):
    t_root = tenant_skills_root(TENANT)
    assert t_root == data_root / str(TENANT) and t_root.is_dir()
    assert skill_package_dir(TENANT, "demo") == t_root / "demo"


def test_resolve_import_path_absolute_and_relative(tmp_path):
    assert resolve_import_path(str(tmp_path)) == tmp_path.resolve()

    resolved = resolve_import_path("some/skill")
    expected = Path(storage_mod.__file__).resolve().parents[3] / "some/skill"
    assert resolved == expected.resolve()


def test_resolve_import_path_expands_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_import_path("~/x") == (tmp_path / "x").resolve()


# ---------------------------------------------------------------------- SKILL.md


def test_ensure_skill_md_writes_template_only_once(data_root):
    d = skill_package_dir(TENANT, "demo")
    d.mkdir(parents=True)

    first = ensure_skill_md(d, "演示", "描述")
    assert first.is_file() and "演示" in first.read_text(encoding="utf-8")

    first.write_text("已存在", encoding="utf-8")
    again = ensure_skill_md(d, "别的名字")

    assert again == first
    assert again.read_text(encoding="utf-8") == "已存在", "已有 SKILL.md 不得被覆盖"


def test_write_and_read_skill_md(data_root):
    write_skill_md(TENANT, "demo", "---\nname: demo\n---\n")

    assert read_skill_md(TENANT, "demo").startswith("---")
    assert (skill_package_dir(TENANT, "demo") / SKILL_MD_FILENAME).is_file()


def test_read_skill_md_missing_returns_empty(data_root):
    assert read_skill_md(TENANT, "gone") == ""


# ------------------------------------------------------------------ 目录复制/删除


def test_copy_skill_tree_replaces_existing_dest(data_root, tmp_path):
    src = tmp_path / "src"
    (src / "references").mkdir(parents=True)
    (src / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (src / "references" / "a.md").write_text("a", encoding="utf-8")

    dest = skill_package_dir(TENANT, "demo")
    dest.mkdir(parents=True)
    (dest / "stale.md").write_text("旧", encoding="utf-8")

    copy_skill_tree(src, dest)

    assert (dest / SKILL_MD_FILENAME).read_text(encoding="utf-8") == "md"
    assert (dest / "references" / "a.md").read_text(encoding="utf-8") == "a"
    assert not (dest / "stale.md").exists(), "覆盖导入应清掉旧残留文件"


def test_copy_skill_tree_skips_symlinks(data_root, tmp_path):
    """符号链接不得被解引用复制 —— 否则等于把任意本地文件搬进可下载的技能目录。"""
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "inner.md").write_text("inner", encoding="utf-8")

    src = tmp_path / "src"
    src.mkdir()
    (src / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (src / "leak.md").symlink_to(secret)
    (src / "leakdir").symlink_to(outside_dir, target_is_directory=True)

    dest = skill_package_dir(TENANT, "demo")
    copy_skill_tree(src, dest)

    assert (dest / SKILL_MD_FILENAME).is_file()
    assert not (dest / "leak.md").exists(), "文件符号链接被解引用 = 任意文件读取"
    assert not (dest / "leakdir").exists(), "目录符号链接会让包外文件进入技能包"
    assert "TOP-SECRET" not in "".join(p.read_text(encoding="utf-8") for p in dest.rglob("*") if p.is_file())


def test_remove_skill_dir_and_tenant_root(data_root):
    write_skill_md(TENANT, "demo", "x")
    remove_skill_dir(TENANT, "demo")
    assert not skill_package_dir(TENANT, "demo").exists()

    remove_skill_dir(TENANT, "never-existed")  # 幂等

    assert tenant_skills_root(TENANT).is_dir()
    remove_tenant_skills(TENANT)
    assert not (data_root / str(TENANT)).exists()


def test_remove_tenant_skills_tolerates_missing_root(data_root, monkeypatch):
    monkeypatch.setattr(storage_mod, "tenant_skills_root", lambda _tid: data_root / "absent")
    remove_tenant_skills(TENANT)  # 不抛


# ------------------------------------------------------------------------ 导出 zip


def test_build_skill_zip_layout_and_skips(data_root):
    d = skill_package_dir(TENANT, "demo")
    (d / "references").mkdir(parents=True)
    (d / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (d / "references" / "a.md").write_text("a", encoding="utf-8")
    (d / "__pycache__").mkdir()
    (d / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    (d / ".DS_Store").write_bytes(b"\x00")
    (d / "dirty.pyc").write_bytes(b"\x00")

    payload = build_skill_zip(TENANT, "demo")
    with zipfile.ZipFile(__import__("io").BytesIO(payload)) as zf:
        names = set(zf.namelist())

    assert names == {
        f"{EXPORT_ROOT_DIR}/demo/{SKILL_MD_FILENAME}",
        f"{EXPORT_ROOT_DIR}/demo/references/a.md",
    }


def test_build_skill_zip_skips_symlink_members(data_root, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    d = skill_package_dir(TENANT, "demo")
    d.mkdir(parents=True)
    (d / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (d / "leak.md").symlink_to(secret)

    import io

    payload = build_skill_zip(TENANT, "demo")
    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        assert "skills/demo/leak.md" not in zf.namelist()
        assert b"TOP-SECRET" not in payload


def test_build_skill_zip_missing_dir_raises(data_root):
    with pytest.raises(FileNotFoundError):
        build_skill_zip(TENANT, "gone")


# ------------------------------------------------------------------ 单文件读写删


@pytest.mark.parametrize("rel", ["../demo-secret/x.md", "../../escape.md", "/etc/passwd", "", "   "])
def test_write_file_rejects_escaping_paths(data_root, rel):
    """``..`` 与绝对路径都必须拒绝 —— 前缀比较会放行同前缀的兄弟目录。"""
    write_skill_md(TENANT, "demo", "md")

    with pytest.raises(ValueError, match="非法路径"):
        write_file(TENANT, "demo", rel, "x")


def test_write_file_must_not_write_sibling_package_with_shared_prefix(data_root):
    """``demo`` 与 ``demo-secret`` 共享字符串前缀，旧实现会把前者当后者的父目录。"""
    write_skill_md(TENANT, "demo-secret", "md")
    write_skill_md(TENANT, "demo", "md")

    with pytest.raises(ValueError, match="非法路径"):
        write_file(TENANT, "demo", "../demo-secret/leak.md", "x")

    assert not (skill_package_dir(TENANT, "demo-secret") / "leak.md").exists()


def test_write_file_nested_ok(data_root):
    write_file(TENANT, "demo", "references/deep/a.md", "a")
    assert read_file(TENANT, "demo", "references/deep/a.md") == "a"


def test_read_file_rejects_escape_and_missing(data_root):
    write_skill_md(TENANT, "demo-secret", "md")
    write_skill_md(TENANT, "demo", "md")

    with pytest.raises(ValueError, match="非法路径"):
        read_file(TENANT, "demo", "../demo-secret/SKILL.md")
    with pytest.raises(FileNotFoundError):
        read_file(TENANT, "demo", "nope.md")


def test_delete_file_rejects_escape_and_missing(data_root):
    write_skill_md(TENANT, "demo", "md")

    with pytest.raises(ValueError):
        delete_file(TENANT, "demo", "")
    # 逐字不等于 SKILL.md，但 resolve 后就是它 —— 必须按解析路径拦下
    with pytest.raises(ValueError, match=r"SKILL\.md"):
        delete_file(TENANT, "demo", "../demo/SKILL.md")
    assert (skill_package_dir(TENANT, "demo") / SKILL_MD_FILENAME).is_file()
    with pytest.raises(FileNotFoundError):
        delete_file(TENANT, "demo", "nope.md")


def test_delete_file_removes_existing(data_root):
    write_file(TENANT, "demo", "a.md", "a")
    delete_file(TENANT, "demo", "/a.md")  # 前导斜杠被规整掉

    assert not (skill_package_dir(TENANT, "demo") / "a.md").exists()


# --------------------------------------------------------------------- 文件树


def test_list_file_tree_nested_and_sorted(data_root):
    write_file(TENANT, "demo", "b.md", "b")
    write_file(TENANT, "demo", "dir/z.md", "z")
    write_file(TENANT, "demo", "dir/sub/y.md", "y")

    tree = list_file_tree(TENANT, "demo")

    assert [n["name"] for n in tree] == ["dir", "b.md"], "目录排在文件前，同类按名排序"
    assert tree[0]["path"] == "dir" and tree[0]["type"] == "dir"
    assert tree[0]["children"][0]["path"] == "dir/sub"
    assert tree[0]["children"][1]["path"] == "dir/z.md"


def test_list_file_tree_missing_dir_returns_empty(data_root):
    assert list_file_tree(TENANT, "gone") == []


def test_list_file_tree_skips_symlinks(data_root, tmp_path):
    """符号链接指到包外会暴露外部文件名；成环则让递归爆栈。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "hidden.md").write_text("x", encoding="utf-8")

    d = skill_package_dir(TENANT, "demo")
    d.mkdir(parents=True)
    (d / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (d / "leak.md").symlink_to(outside / "hidden.md")
    (d / "loop").symlink_to(d, target_is_directory=True)

    tree = list_file_tree(TENANT, "demo")

    assert [n["name"] for n in tree] == [SKILL_MD_FILENAME]


# ------------------------------------------------------------------ 目录发现


def test_discover_skill_dirs_root_is_single_skill(tmp_path):
    (tmp_path / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (tmp_path / "child").mkdir()
    (tmp_path / "child" / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")

    assert discover_skill_dirs(tmp_path) == [tmp_path], "根有 SKILL.md 即视为单技能"


def test_discover_skill_dirs_one_level_children(tmp_path):
    for name in ("b", "a", "no_md"):
        (tmp_path / name).mkdir()
    (tmp_path / "a" / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (tmp_path / "b" / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    (tmp_path / "loose.md").write_text("x", encoding="utf-8")

    found = discover_skill_dirs(tmp_path)

    assert [p.name for p in found] == ["a", "b"]


def test_discover_skill_dirs_skips_symlinked_children(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / SKILL_MD_FILENAME).write_text("md", encoding="utf-8")
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "linked").symlink_to(real, target_is_directory=True)

    assert discover_skill_dirs(scan) == []


def test_discover_skill_dirs_missing_root(tmp_path):
    assert discover_skill_dirs(tmp_path / "absent") == []
