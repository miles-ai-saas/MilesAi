"""技能包导入（``skills/services/import_service.py``）：规模上限、外部输入与容错。

设计上三条「用户可修复的输入」必须映射成 4xx 而不是 500：

* 损坏/超大 zip（``BadZipFile``、声明体积与条目数超限）—— 在**解压前**拒绝；
* ``git clone`` 超时（远端挂起）；
* ``local_path`` 指向技能库自身（会把别的租户的技能包整份复制进来）。

另有一条业务约定：单目录失败只记 ``errors``，不中断同批其它目录。
"""

import io
import subprocess
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.skills import storage as storage_mod
from miles_portal.tenant.skills.services import import_service as import_mod
from miles_portal.tenant.skills.services.import_service import (
    _MAX_ZIP_BYTES,
    _MAX_ZIP_ENTRIES,
    _MAX_ZIP_UNCOMPRESSED_BYTES,
    SkillImportService,
    _validate_zip_limits,
)

TENANT = uuid4()


@pytest.fixture(autouse=True)
def _isolated_root(tmp_path, monkeypatch):
    """技能库根目录指到 tmp，且分类校验一律放行（分类校验另有单测）。"""
    monkeypatch.setattr(storage_mod, "get_settings", lambda: type("_S", (), {"skills_data_root": str(tmp_path / "store")})())

    async def _ok(*_a, **_k):
        return None

    monkeypatch.setattr(import_mod, "validate_category_for_domain", _ok)
    return tmp_path


class _Ctx:
    def __init__(self, tenant_id=None):
        self.tenant_id = tenant_id or TENANT


class _Row:
    """SkillPackage 占位行。"""

    def __init__(self, tenant_id, slug):
        self.id = uuid4()
        self.tenant_id = tenant_id
        self.slug = slug
        self.name = slug
        self.description = None
        self.category_id = None
        self.source_type = "seed"
        self.storage_path = slug
        self.config = {"keep": True}


class _DB:
    def __init__(self, existing=None):
        self.existing = existing
        self.added: list[_Row] = []
        self.flushes = 0

    async def scalar(self, _stmt):
        return self.existing

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushes += 1


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


_SKILL_MD = b"---\nname: \xe6\xbc\x94\xe7\xa4\xba\ndescription: \xe6\x8f\x8f\xe8\xbf\xb0\n---\n\xe6\xad\xa3\xe6\x96\x87\n"


def _write_skill_dir(root: Path, name: str = "demo", *, extra: str | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_bytes(_SKILL_MD)
    if extra:
        (d / extra).write_text("x", encoding="utf-8")
    return d


# ------------------------------------------------------------------ 规模上限


def test_zip_entry_count_limit():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(_MAX_ZIP_ENTRIES + 1):
            zf.writestr(f"skills/a/f{i}.md", b"x")
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        with pytest.raises(BadRequestError, match="文件数超限"):
            _validate_zip_limits(zf)


def test_zip_uncompressed_size_limit():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 高压缩比：声明解压后体积远超上限，但压缩包本身很小
        zf.writestr("skills/a/big.md", b"\0" * (_MAX_ZIP_UNCOMPRESSED_BYTES + 1024))
    raw = buf.getvalue()
    assert len(raw) < _MAX_ZIP_BYTES, "构造的归档压缩后仍应在上传上限内（否则测的是另一条分支）"
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        with pytest.raises(BadRequestError, match="解压后体积超限"):
            _validate_zip_limits(zf)


def test_zip_within_limits_passes():
    with zipfile.ZipFile(io.BytesIO(_zip_bytes({"skills/a/SKILL.md": _SKILL_MD}))) as zf:
        _validate_zip_limits(zf)  # 不抛


# ------------------------------------------------------------------ import_zip


@pytest.mark.asyncio
async def test_import_zip_rejects_oversized_upload():
    svc = SkillImportService(_DB(), _Ctx())
    with pytest.raises(BadRequestError, match="100MB"):
        await svc.import_zip(uuid4(), b"x" * (_MAX_ZIP_BYTES + 1), "a.zip", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_zip_rejects_non_zip_filename():
    svc = SkillImportService(_DB(), _Ctx())
    with pytest.raises(BadRequestError, match=r"\.zip"):
        await svc.import_zip(uuid4(), b"abc", "a.tar.gz", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_zip_rejects_corrupt_archive():
    """``BadZipFile`` 不是 AppError —— 不转换就会以 500 返回并丢掉原因。"""
    svc = SkillImportService(_DB(), _Ctx())
    with pytest.raises(BadRequestError, match="不是有效的 zip"):
        await svc.import_zip(uuid4(), b"not a zip", "a.zip", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_zip_requires_skills_dir():
    svc = SkillImportService(_DB(), _Ctx())
    payload = _zip_bytes({"demo/SKILL.md": _SKILL_MD})
    with pytest.raises(BadRequestError, match="须包含 skills/"):
        await svc.import_zip(uuid4(), payload, "a.zip", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_zip_imports_skill(_isolated_root):
    db = _DB()
    payload = _zip_bytes({"skills/demo/SKILL.md": _SKILL_MD, "skills/demo/references/a.md": b"a"})

    result = await SkillImportService(db, _Ctx()).import_zip(uuid4(), payload, "a.ZIP", overwrite_existing=False)

    assert result.imported == 1 and result.errors == []
    assert (storage_mod.skill_package_dir(TENANT, "demo") / "references" / "a.md").is_file()
    assert db.added and db.added[0].source_type == "zip"


@pytest.mark.asyncio
async def test_import_zip_without_skills_inside_reports_error():
    payload = _zip_bytes({"skills/readme.md": b"no skill here"})

    result = await SkillImportService(_DB(), _Ctx()).import_zip(uuid4(), payload, "a.zip", overwrite_existing=False)

    assert result.imported == 0
    assert result.errors == ["未发现包含 SKILL.md 的技能目录"]


@pytest.mark.asyncio
async def test_import_zip_cleans_temp_dir(_isolated_root, monkeypatch):
    created: list[Path] = []
    real_mkdtemp = import_mod.tempfile.mkdtemp

    def _mkdtemp(*a, **k):
        path = real_mkdtemp(*a, **k)
        created.append(Path(path))
        return path

    monkeypatch.setattr(import_mod.tempfile, "mkdtemp", _mkdtemp)
    payload = _zip_bytes({"skills/demo/SKILL.md": _SKILL_MD})

    await SkillImportService(_DB(), _Ctx()).import_zip(uuid4(), payload, "a.zip", overwrite_existing=False)

    assert created and not any(p.exists() for p in created), "临时目录必须清理（含解压产物）"


# ------------------------------------------------------------------ import_local


@pytest.mark.asyncio
async def test_import_local_missing_path():
    svc = SkillImportService(_DB(), _Ctx())
    with pytest.raises(BadRequestError, match="路径不存在"):
        await svc.import_local(uuid4(), "/definitely/not/here", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_local_refuses_skill_store_itself(_isolated_root):
    """指向技能库 → 能把别的租户的包整份复制进来，必须拒绝。"""
    other = uuid4()
    src = _write_skill_dir(storage_mod.tenant_skills_root(other), "victim")

    with pytest.raises(BadRequestError, match="技能库目录自身"):
        await SkillImportService(_DB(), _Ctx()).import_local(uuid4(), str(src), overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_local_store_root_itself_also_refused(_isolated_root):
    with pytest.raises(BadRequestError, match="技能库目录自身"):
        await SkillImportService(_DB(), _Ctx()).import_local(uuid4(), str(storage_mod.skills_data_root()), overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_local_single_skill_dir(_isolated_root):
    src = _write_skill_dir(_isolated_root / "incoming")

    result = await SkillImportService(_DB(), _Ctx()).import_local(uuid4(), str(src), overwrite_existing=False)

    assert result.imported == 1
    assert result.errors == []


# ------------------------------------------------------------------ import_git


def _fake_git_clone(monkeypatch, layout: str):
    """替换 ``subprocess.run``：在目标目录造出 ``skills/<name>/SKILL.md`` 布局。"""
    calls: list[list[str]] = []

    def _run(cmd, **kwargs):
        calls.append(list(cmd))
        repo = Path(cmd[-1])
        root = repo / layout if layout else repo
        _write_skill_dir(root, "demo")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(import_mod.subprocess, "run", _run)
    return calls


@pytest.mark.asyncio
async def test_import_git_rejects_empty_url():
    with pytest.raises(BadRequestError, match="不能为空"):
        await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "   ", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_git_rejects_file_scheme():
    """``file://`` 能让 clone 读本地仓库 —— 出站校验必须挡住。"""
    with pytest.raises(BadRequestError, match="仅支持 http"):
        await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "file:///etc", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_git_clone_failure_is_400(monkeypatch):
    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 128, "", "fatal: repository not found")

    monkeypatch.setattr(import_mod.subprocess, "run", _run)

    with pytest.raises(BadRequestError, match="Git 克隆失败"):
        await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "https://example.com/x.git", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_git_clone_failure_falls_back_to_stdout(monkeypatch):
    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "stdout reason", "")

    monkeypatch.setattr(import_mod.subprocess, "run", _run)

    with pytest.raises(BadRequestError, match="stdout reason"):
        await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "https://example.com/x.git", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_git_clone_timeout_is_400(monkeypatch):
    """远端挂起此前裸抛 ``TimeoutExpired`` → 500；应是可操作的 400。"""

    def _run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 1)

    monkeypatch.setattr(import_mod.subprocess, "run", _run)

    with pytest.raises(BadRequestError, match="克隆超时"):
        await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "https://example.com/x.git", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_git_scans_skills_subdir(monkeypatch, _isolated_root):
    calls = _fake_git_clone(monkeypatch, "skills")

    result = await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "https://example.com/x.git", overwrite_existing=False)

    assert result.imported == 1
    assert calls[0][:4] == ["git", "clone", "--depth", "1"]


@pytest.mark.asyncio
async def test_import_git_scans_repo_root_without_skills_dir(monkeypatch, _isolated_root):
    _fake_git_clone(monkeypatch, "")

    result = await SkillImportService(_DB(), _Ctx()).import_git(uuid4(), "https://example.com/x.git", overwrite_existing=False)

    assert result.imported == 1


# ------------------------------------------------------------- _import_dirs 语义


@pytest.mark.asyncio
async def test_import_dirs_empty_reports_error():
    result = await SkillImportService(_DB(), _Ctx())._import_dirs([], uuid4(), source_type="local", overwrite_existing=False)

    assert result.errors == ["未发现包含 SKILL.md 的技能目录"]
    assert result.imported == 0


@pytest.mark.asyncio
async def test_import_dirs_skips_dir_without_skill_md(_isolated_root, tmp_path):
    empty = tmp_path / "empty-skill"
    empty.mkdir()

    result = await SkillImportService(_DB(), _Ctx())._import_dirs([empty], uuid4(), source_type="local", overwrite_existing=False)

    assert result.errors == ["empty-skill: 缺少 SKILL.md"]


@pytest.mark.asyncio
async def test_import_dirs_existing_without_overwrite_is_skipped(_isolated_root, tmp_path):
    src = _write_skill_dir(tmp_path / "in")
    db = _DB(existing=_Row(TENANT, "demo"))

    result = await SkillImportService(db, _Ctx())._import_dirs([src], uuid4(), source_type="local", overwrite_existing=False)

    assert (result.imported, result.skipped, result.errors) == (0, 1, [])
    assert not storage_mod.skill_package_dir(TENANT, "demo").exists(), "跳过时不应落盘"


@pytest.mark.asyncio
async def test_import_dirs_existing_with_overwrite_updates_row(_isolated_root, tmp_path):
    src = _write_skill_dir(tmp_path / "in")
    row = _Row(TENANT, "demo")
    db = _DB(existing=row)
    category_id = uuid4()

    result = await SkillImportService(db, _Ctx())._import_dirs([src], category_id, source_type="git", overwrite_existing=True)

    assert result.imported == 1
    assert row.category_id == category_id and row.source_type == "git"
    assert row.name == "演示", "name 取自 SKILL.md front-matter"
    assert row.description == "描述"
    assert row.config["keep"] is True, "覆盖导入须保留 config 其它键"
    assert "layout" in row.config
    assert not db.added, "覆盖导入不应新增行"


@pytest.mark.asyncio
async def test_import_dirs_new_row_gets_defaults(_isolated_root, tmp_path):
    src = _write_skill_dir(tmp_path / "in")
    db = _DB()

    result = await SkillImportService(db, _Ctx())._import_dirs([src], uuid4(), source_type="zip", overwrite_existing=False)

    assert result.imported == 1
    row = db.added[0]
    assert row.tenant_id == TENANT
    assert row.slug == "demo" and row.storage_path == "demo"
    assert row.source_type == "zip"
    assert row.config["layout"]["warnings"] == []


@pytest.mark.asyncio
async def test_import_dirs_continues_after_one_bad_dir(_isolated_root, tmp_path, monkeypatch):
    """单目录异常只记 errors，不得中断整批。"""
    good = _write_skill_dir(tmp_path / "good")
    bad = _write_skill_dir(tmp_path / "bad")
    real_copy = import_mod.copy_skill_tree

    def _flaky(src, dest):
        if Path(src) == bad:
            raise OSError("磁盘写满")
        return real_copy(src, dest)

    monkeypatch.setattr(import_mod, "copy_skill_tree", _flaky)

    result = await SkillImportService(_DB(), _Ctx())._import_dirs([bad, good], uuid4(), source_type="local", overwrite_existing=False)

    assert result.imported == 1, "失败目录不得中断后续目录"
    assert len(result.errors) == 1 and "磁盘写满" in result.errors[0]


@pytest.mark.asyncio
async def test_import_dirs_slug_is_sanitized(_isolated_root, tmp_path):
    src = _write_skill_dir(tmp_path / "in", name="我的 技能!")
    await SkillImportService(_DB(), _Ctx())._import_dirs([src], uuid4(), source_type="local", overwrite_existing=False)

    assert storage_mod.skill_package_dir(TENANT, "skill").is_dir(), "非法字符被规整，不致抛错"
