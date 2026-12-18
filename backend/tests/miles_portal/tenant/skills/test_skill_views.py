"""技能包视图（``skills/views/skills.py``）路由分发、有界读取与导出测试。

加固点：``import_zip`` 此前 ``await file.read()`` 无上限，任意大上传会在体积校验前被
整份读进内存；现按 ``MAX_ZIP_BYTES + 1`` 有界读取，让超限由服务层映射 400。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.skills.schemas.skill import (
    SkillFileWrite,
    SkillImportGit,
    SkillImportLocal,
    SkillPackageCreate,
    SkillPackageCreateBlank,
    SkillPackageUpdate,
)
from miles_portal.tenant.skills.services.import_service import MAX_ZIP_BYTES
from miles_portal.tenant.skills.views import skills as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def skill_svc(monkeypatch):
    fake = SimpleNamespace(
        list_skills=AsyncMock(return_value=PageResult(items=["s"], total=1, page=2, size=5)),
        create_skill=AsyncMock(return_value="skill-created"),
        create_blank=AsyncMock(return_value="blank-created"),
        get_meta=AsyncMock(return_value="meta"),
        get_skill=AsyncMock(return_value="skill"),
        update_skill=AsyncMock(return_value="skill-updated"),
        delete_skill=AsyncMock(),
        list_files=AsyncMock(return_value=["node"]),
        export_zip=AsyncMock(return_value=("demo.zip", b"PK")),
        read_file_content=AsyncMock(return_value="file-content"),
        write_file_content=AsyncMock(return_value="file-written"),
        reindex=AsyncMock(return_value="reindexed"),
        delete_file_content=AsyncMock(),
    )
    monkeypatch.setattr(views, "SkillService", lambda db, ctx: fake)
    return fake


@pytest.fixture
def import_svc(monkeypatch):
    fake = SimpleNamespace(
        import_local=AsyncMock(return_value="local-result"),
        import_git=AsyncMock(return_value="git-result"),
        import_zip=AsyncMock(return_value="zip-result"),
    )
    monkeypatch.setattr(views, "SkillImportService", lambda db, ctx: fake)
    return fake


@pytest.mark.asyncio
async def test_list_and_legacy_create(skill_svc):
    category_id = uuid4()
    tag = uuid4()

    resp = await views.list_skills(params=PAGE, category_id=category_id, tag_ids=[tag], ctx=CTX, db=DB)
    skill_svc.list_skills.assert_awaited_once_with(PAGE, category_id=category_id, tag_ids=[tag])
    assert resp.data.items == ["s"] and resp.data.page == 2

    body = SkillPackageCreate(name="新技能")
    assert (await views.create_skill(body, ctx=CTX, db=DB)).data == "skill-created"
    skill_svc.create_skill.assert_awaited_once_with(body)


@pytest.mark.asyncio
async def test_blank_and_meta(skill_svc):
    body = SkillPackageCreateBlank(name="空白技能", category_id=uuid4())

    assert (await views.create_blank_skill(body, ctx=CTX, db=DB)).data == "blank-created"
    skill_svc.create_blank.assert_awaited_once_with(body)

    assert (await views.skills_meta(ctx=CTX, db=DB)).data == "meta"
    skill_svc.get_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_import_local_and_git(import_svc):
    category_id = uuid4()
    local_body = SkillImportLocal(local_path="/tmp/skills", category_id=category_id, overwrite_existing=True)
    git_body = SkillImportGit(repo_url="https://example.com/repo.git", category_id=category_id)

    assert (await views.import_local(local_body, ctx=CTX, db=DB)).data == "local-result"
    import_svc.import_local.assert_awaited_once_with(category_id, "/tmp/skills", overwrite_existing=True)

    assert (await views.import_git(git_body, ctx=CTX, db=DB)).data == "git-result"
    import_svc.import_git.assert_awaited_once_with(category_id, "https://example.com/repo.git", overwrite_existing=False)


@pytest.mark.asyncio
async def test_import_zip_reads_bounded_and_passes_filename(import_svc):
    category_id = uuid4()
    upload = SimpleNamespace(read=AsyncMock(return_value=b"zip-bytes"), filename="demo.zip")

    resp = await views.import_zip(category_id=category_id, overwrite_existing=True, file=upload, ctx=CTX, db=DB)

    assert resp.data == "zip-result"
    upload.read.assert_awaited_once_with(MAX_ZIP_BYTES + 1)
    import_svc.import_zip.assert_awaited_once_with(category_id, b"zip-bytes", "demo.zip", overwrite_existing=True)


@pytest.mark.asyncio
async def test_import_zip_defaults_filename_when_missing(import_svc):
    upload = SimpleNamespace(read=AsyncMock(return_value=b"x"), filename=None)

    await views.import_zip(category_id=uuid4(), overwrite_existing=False, file=upload, ctx=CTX, db=DB)

    assert import_svc.import_zip.await_args.args[2] == "upload.zip"


@pytest.mark.asyncio
async def test_get_update_delete_skill(skill_svc):
    skill_id = uuid4()

    assert (await views.get_skill(skill_id, ctx=CTX, db=DB)).data == "skill"
    skill_svc.get_skill.assert_awaited_once_with(skill_id)

    body = SkillPackageUpdate(name="改")
    assert (await views.update_skill(skill_id, body, ctx=CTX, db=DB)).data == "skill-updated"
    skill_svc.update_skill.assert_awaited_once_with(skill_id, body)

    resp = await views.delete_skill(skill_id, ctx=CTX, db=DB)
    skill_svc.delete_skill.assert_awaited_once_with(skill_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_files_export_reindex_routes(skill_svc):
    skill_id = uuid4()

    assert (await views.list_skill_files(skill_id, ctx=CTX, db=DB)).data == ["node"]
    skill_svc.list_files.assert_awaited_once_with(skill_id)

    export_resp = await views.export_skill_zip(skill_id, ctx=CTX, db=DB)
    assert export_resp.body == b"PK"
    assert export_resp.media_type == "application/zip"
    assert export_resp.headers["Content-Disposition"] == 'attachment; filename="demo.zip"'

    assert (await views.get_skill_file(skill_id, path="SKILL.md", ctx=CTX, db=DB)).data == "file-content"
    skill_svc.read_file_content.assert_awaited_once_with(skill_id, "SKILL.md")

    write_body = SkillFileWrite(path="SKILL.md", content="hi")
    assert (await views.put_skill_file(skill_id, write_body, ctx=CTX, db=DB)).data == "file-written"
    skill_svc.write_file_content.assert_awaited_once_with(skill_id, write_body)

    assert (await views.reindex_skill(skill_id, ctx=CTX, db=DB)).data == "reindexed"
    skill_svc.reindex.assert_awaited_once_with(skill_id)

    del_resp = await views.delete_skill_file(skill_id, path="a.md", ctx=CTX, db=DB)
    skill_svc.delete_file_content.assert_awaited_once_with(skill_id, "a.md")
    assert del_resp.message == "已删除"
