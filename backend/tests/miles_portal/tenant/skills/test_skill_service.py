"""技能包服务：CRUD、磁盘文件读写、layout 刷新与导出。

该服务同时改 DB 行与磁盘目录，两者容易不一致：写 SKILL.md 未回写 name/description、
删库未删目录、layout 未重扫，都会让「工作台看到的」与「模型读到的」分叉。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from miles_common.schema import PageParams
from miles_common.schemas.tag import TagRefOut
from miles_core.models.meta.category import SysCategory
from miles_core.models.skill.models import SkillPackage
from miles_core.tenant import TenantContext
from miles_portal.tenant.skills.schemas.skill import (
    SkillFileWrite,
    SkillPackageCreate,
    SkillPackageCreateBlank,
    SkillPackageUpdate,
)
from miles_portal.tenant.skills.services import skill as mod
from miles_portal.tenant.skills.services.skill import SkillService

TENANT = uuid4()
NOW = datetime(2026, 1, 1, tzinfo=UTC)
SKILL_MD = mod.SKILL_MD_FILENAME


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = list(rows)

    def all(self) -> list:
        return list(self._rows)

    def scalars(self) -> _Rows:
        return self


def make_ctx(**kw) -> TenantContext:
    defaults = {
        "user_id": uuid4(),
        "tenant_id": TENANT,
        "username": "tester",
        "is_superuser": False,
        "permissions": frozenset(),
    }
    return TenantContext(**{**defaults, **kw})


def make_row(**kw) -> SkillPackage:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "category_id": None,
        "slug": "writer",
        "name": "写手",
        "description": None,
        "source_type": "manual",
        "storage_path": "writer",
        "tool_names": [],
        "prompt_snippet": None,
        "config": {},
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    return SkillPackage(**{**defaults, **kw})


@pytest.fixture
def svc(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(return_value=_Rows([]))
    db.get = AsyncMock(return_value=None)

    async def _flush() -> None:
        for call in db.add.call_args_list:
            row = call.args[0]
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if row.tool_names is None:
                row.tool_names = []
            if row.config is None:
                row.config = {}
            if row.is_active is None:
                row.is_active = True
            row.created_at = row.created_at or NOW
            row.updated_at = NOW

    db.flush = AsyncMock(side_effect=_flush)
    db.refresh = AsyncMock()

    stubs = SimpleNamespace(
        slug_from_folder=MagicMock(side_effect=lambda name: name.strip().replace(" ", "-")),
        package_dir=MagicMock(return_value="/data/writer"),
        ensure_skill_md=MagicMock(),
        write_skill_md=MagicMock(),
        read_file=MagicMock(return_value="---\nname: 新名\ndescription: 新描述\n---\n"),
        write_file=MagicMock(),
        delete_file=MagicMock(),
        list_file_tree=MagicMock(return_value=[]),
        remove_skill_dir=MagicMock(),
        build_zip=MagicMock(return_value=b"zip-bytes"),
        build_layout=MagicMock(return_value={"files": []}),
        merge_layout=MagicMock(side_effect=lambda cfg, layout: {**(cfg or {}), "layout": layout}),
        scaffold=MagicMock(),
        build_skill_md=MagicMock(return_value="---\nname: x\n---\n"),
        sync_meta=MagicMock(return_value=("新名", "新描述")),
        get_refs_map=AsyncMock(return_value={}),
        replace_tags=AsyncMock(),
        clear_tags=AsyncMock(),
        mark_deleted=AsyncMock(),
        validate_category=AsyncMock(),
    )

    monkeypatch.setattr(mod, "skill_slug_from_folder", stubs.slug_from_folder)
    monkeypatch.setattr(mod, "skill_package_dir", stubs.package_dir)
    monkeypatch.setattr(mod, "ensure_skill_md", stubs.ensure_skill_md)
    monkeypatch.setattr(mod, "write_skill_md", stubs.write_skill_md)
    monkeypatch.setattr(mod, "read_file", stubs.read_file)
    monkeypatch.setattr(mod, "write_file", stubs.write_file)
    monkeypatch.setattr(mod, "delete_file", stubs.delete_file)
    monkeypatch.setattr(mod, "list_file_tree", stubs.list_file_tree)
    monkeypatch.setattr(mod, "remove_skill_dir", stubs.remove_skill_dir)
    monkeypatch.setattr(mod, "build_skill_zip", stubs.build_zip)
    monkeypatch.setattr(mod, "build_layout_index", stubs.build_layout)
    monkeypatch.setattr(mod, "merge_layout_into_config", stubs.merge_layout)
    monkeypatch.setattr(mod, "scaffold_blank_layout", stubs.scaffold)
    monkeypatch.setattr(mod, "build_skill_md", stubs.build_skill_md)
    monkeypatch.setattr(mod, "sync_meta_from_skill_md", stubs.sync_meta)
    monkeypatch.setattr(mod, "get_refs_map", stubs.get_refs_map)
    monkeypatch.setattr(mod, "replace_entity_tags", stubs.replace_tags)
    monkeypatch.setattr(mod, "clear_entity_tags", stubs.clear_tags)
    monkeypatch.setattr(mod, "mark_deleted", stubs.mark_deleted)
    monkeypatch.setattr(mod, "validate_category_for_domain", stubs.validate_category)

    return SimpleNamespace(svc=SkillService(db, make_ctx()), db=db, stubs=stubs)


# ── 读取 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_skips_db(svc) -> None:
    assert await svc.svc.get_meta() is not None
    svc.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_skill_fills_category_and_tags(svc) -> None:
    cat_id = uuid4()
    row = make_row(category_id=cat_id)
    svc.db.get = AsyncMock(side_effect=lambda model, oid: row if model is SkillPackage else SysCategory(id=cat_id, name="写作"))
    tag = TagRefOut(id=uuid4(), name="常用", slug="freq")
    svc.stubs.get_refs_map.return_value = {row.id: [tag]}

    out = await svc.svc.get_skill(row.id)

    assert out.category_name == "写作"
    assert out.tags == [tag]


@pytest.mark.asyncio
async def test_get_skill_ignores_deleted_category(svc) -> None:
    cat_id = uuid4()
    row = make_row(category_id=cat_id)
    cat = SimpleNamespace(id=cat_id, name="写作", deleted_at=NOW)

    async def _get(model, oid):  # noqa: ANN001, ANN202
        return row if model is SkillPackage else cat

    svc.db.get = AsyncMock(side_effect=_get)

    assert (await svc.svc.get_skill(row.id)).category_name is None


@pytest.mark.asyncio
async def test_get_skill_rejects_missing_deleted_foreign(svc) -> None:
    with pytest.raises(NotFoundError):
        await svc.svc.get_skill(uuid4())

    deleted = make_row()
    deleted.deleted_at = NOW
    svc.db.get = AsyncMock(return_value=deleted)
    with pytest.raises(NotFoundError):
        await svc.svc.get_skill(deleted.id)

    svc.db.get = AsyncMock(return_value=make_row(tenant_id=uuid4()))
    with pytest.raises(ForbiddenError):
        await svc.svc.get_skill(uuid4())


@pytest.mark.asyncio
async def test_list_skills_filters_orders_and_maps_tags(svc) -> None:
    cat_id, tag_id = uuid4(), uuid4()
    row = make_row(category_id=cat_id)
    svc.db.scalar = AsyncMock(return_value=3)
    svc.db.execute = AsyncMock(return_value=_Rows([row]))
    svc.stubs.get_refs_map.return_value = {row.id: ["t"]}

    page = await svc.svc.list_skills(PageParams(page=2, size=5), category_id=cat_id, tag_ids=[tag_id])

    assert page.total == 3
    assert page.items[0].tags == ["t"]
    sql = str(svc.db.execute.await_args.args[0])
    assert "skl_skill_packages.tenant_id = " in sql
    assert "skl_skill_packages.category_id = " in sql
    assert "skl_skill_packages.id IN " in sql
    assert "ORDER BY skl_skill_packages.updated_at DESC" in sql
    assert "LIMIT" in sql


@pytest.mark.asyncio
async def test_list_skills_total_none_is_zero(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=None)

    page = await svc.svc.list_skills(PageParams(page=1, size=10))

    assert page.total == 0


# ── 创建 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_skill_derives_slug_from_name_and_writes_md(svc) -> None:
    out = await svc.svc.create_skill(SkillPackageCreate(name=" 我的 技能 ", prompt_snippet="正文", tool_names=["t1"]))

    row = svc.db.add.call_args.args[0]
    assert row.slug == "我的-技能"
    assert row.name == "我的 技能"
    assert row.source_type == "manual"
    assert row.storage_path == row.slug
    assert row.tool_names == ["t1"]
    svc.stubs.ensure_skill_md.assert_called_once()
    svc.stubs.write_skill_md.assert_called_once()  # 有 prompt_snippet 才覆盖写
    assert out.slug == row.slug


@pytest.mark.asyncio
async def test_create_skill_without_prompt_skips_md_write(svc) -> None:
    await svc.svc.create_skill(SkillPackageCreate(name="x"))

    svc.stubs.ensure_skill_md.assert_called_once()
    svc.stubs.write_skill_md.assert_not_called()


@pytest.mark.asyncio
async def test_create_skill_rejects_duplicate_slug(svc) -> None:
    svc.db.scalar = AsyncMock(return_value=uuid4())

    with pytest.raises(ConflictError, match="已存在"):
        await svc.svc.create_skill(SkillPackageCreate(name="dup"))

    svc.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_skill_validates_category_and_tags(svc) -> None:
    cat_id, tag_id = uuid4(), uuid4()

    await svc.svc.create_skill(SkillPackageCreate(name="x", category_id=cat_id, tag_ids=[tag_id]))

    assert svc.stubs.validate_category.await_args.args[1] == cat_id
    assert svc.stubs.replace_tags.await_args.args[4] == [tag_id]


@pytest.mark.asyncio
async def test_create_blank_scaffolds_and_syncs_meta_from_disk(svc) -> None:
    out = await svc.svc.create_blank(SkillPackageCreateBlank(name="空包", category_id=uuid4()))

    row = svc.db.add.call_args.args[0]
    svc.stubs.scaffold.assert_called_once()
    # 脚手架写完 SKILL.md 后，元数据以磁盘为准
    assert row.name == "新名"
    assert row.description == "新描述"
    assert out.name == "新名"


@pytest.mark.asyncio
async def test_create_blank_keeps_name_when_md_lacks_frontmatter(svc) -> None:
    svc.stubs.sync_meta.return_value = (None, None)

    await svc.svc.create_blank(SkillPackageCreateBlank(name="空包", category_id=uuid4()))

    row = svc.db.add.call_args.args[0]
    assert row.name == "空包"
    assert row.description is None


@pytest.mark.asyncio
async def test_create_blank_empty_description_becomes_none(svc) -> None:
    svc.stubs.sync_meta.return_value = ("名字", "")

    await svc.svc.create_blank(SkillPackageCreateBlank(name="x", category_id=uuid4()))

    row = svc.db.add.call_args.args[0]
    assert row.description is None


@pytest.mark.asyncio
async def test_create_blank_always_requires_category(svc) -> None:
    # category_id 必填（Schema 层非空），服务层仍会做域校验
    await svc.svc.create_blank(SkillPackageCreateBlank(name="x", category_id=uuid4()))

    svc.stubs.validate_category.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_blank_attaches_tags(svc) -> None:
    tag_id = uuid4()

    await svc.svc.create_blank(SkillPackageCreateBlank(name="x", category_id=uuid4(), tag_ids=[tag_id]))

    assert svc.stubs.replace_tags.await_args.args[4] == [tag_id]


@pytest.mark.asyncio
async def test_create_blank_without_tags_skips_tag_write(svc) -> None:
    await svc.svc.create_blank(SkillPackageCreateBlank(name="x", category_id=uuid4()))

    svc.stubs.replace_tags.assert_not_awaited()


# ── 更新 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_skill_patches_only_given_fields(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.svc.update_skill(row.id, SkillPackageUpdate(name="改名"))

    assert row.name == "改名"
    assert row.slug == "writer"  # 未传不动
    svc.stubs.write_skill_md.assert_not_called()  # 不自动改磁盘


@pytest.mark.asyncio
async def test_update_skill_validates_category_when_present(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    cat_id = uuid4()

    await svc.svc.update_skill(row.id, SkillPackageUpdate(name="x"))
    svc.stubs.validate_category.assert_not_awaited()

    await svc.svc.update_skill(row.id, SkillPackageUpdate(category_id=cat_id))
    assert svc.stubs.validate_category.await_args.args[1] == cat_id


@pytest.mark.asyncio
async def test_update_skill_replaces_tags_only_when_supplied(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.svc.update_skill(row.id, SkillPackageUpdate(name="x"))
    svc.stubs.replace_tags.assert_not_awaited()

    await svc.svc.update_skill(row.id, SkillPackageUpdate(tag_ids=[]))
    svc.stubs.replace_tags.assert_awaited_once()
    assert svc.stubs.replace_tags.await_args.args[4] == []


# ── 删除 / 导出 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_skill_removes_dir_before_soft_delete(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    order: list[str] = []
    svc.stubs.clear_tags.side_effect = lambda *a, **k: order.append("tags")
    svc.stubs.remove_skill_dir.side_effect = lambda *a, **k: order.append("dir")
    svc.stubs.mark_deleted.side_effect = lambda *a, **k: order.append("soft")

    await svc.svc.delete_skill(row.id)

    assert order == ["tags", "dir", "soft"]
    svc.stubs.remove_skill_dir.assert_called_once_with(TENANT, row.slug)


@pytest.mark.asyncio
async def test_export_zip_uses_slug_filename(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    name, payload = await svc.svc.export_zip(row.id)

    assert name == f"{row.slug}.zip"
    assert payload == b"zip-bytes"
    svc.stubs.build_zip.assert_called_once_with(TENANT, row.slug)


# ── 文件读写 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_files_validates_tree(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    svc.stubs.list_file_tree.return_value = [
        {"name": "SKILL.md", "path": "SKILL.md", "type": "file"},
        {"name": "refs", "path": "refs", "type": "dir", "children": []},
    ]

    nodes = await svc.svc.list_files(row.id)

    assert [n.path for n in nodes] == ["SKILL.md", "refs"]
    assert nodes[1].children == []


@pytest.mark.asyncio
async def test_read_file_content_strips_leading_slash(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    svc.stubs.read_file.return_value = "内容"

    out = await svc.svc.read_file_content(row.id, "/refs/a.md")

    assert out == mod.SkillFileContent(path="refs/a.md", content="内容")
    svc.stubs.read_file.assert_called_once_with(TENANT, row.slug, "refs/a.md")


@pytest.mark.asyncio
async def test_read_file_content_missing_becomes_not_found(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    svc.stubs.read_file.side_effect = FileNotFoundError

    with pytest.raises(NotFoundError, match="文件不存在"):
        await svc.svc.read_file_content(row.id, "nope.md")


@pytest.mark.asyncio
async def test_write_file_content_rejects_traversal(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="非法路径"):
        await svc.svc.write_file_content(row.id, SkillFileWrite(path="../evil.sh", content="x"))

    svc.stubs.write_file.assert_not_called()


@pytest.mark.asyncio
async def test_write_skill_md_syncs_name_description_and_snippet(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.svc.write_file_content(row.id, SkillFileWrite(path="SKILL.md", content="---\nname: 新名\n---\n正文"))

    assert row.name == "新名"
    assert row.description == "新描述"
    assert row.prompt_snippet == "---\nname: 新名\n---\n正文"
    assert out.path == "SKILL.md"


@pytest.mark.asyncio
async def test_write_nested_skill_md_also_syncs(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.svc.write_file_content(row.id, SkillFileWrite(path="sub/SKILL.md", content="---\nname: 子\n---\n"))

    assert row.name == "新名"
    assert row.prompt_snippet is not None


@pytest.mark.asyncio
async def test_write_other_file_does_not_touch_metadata(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.svc.write_file_content(row.id, SkillFileWrite(path="refs/a.md", content="x"))

    assert row.name == "写手"
    assert row.prompt_snippet is None
    svc.stubs.write_file.assert_called_once()


@pytest.mark.asyncio
async def test_write_truncates_long_name_to_column_limit(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)
    svc.stubs.sync_meta.return_value = ("名" * 200, None)

    await svc.svc.write_file_content(row.id, SkillFileWrite(path="SKILL.md", content="x"))

    assert len(row.name) == 128


@pytest.mark.asyncio
async def test_delete_file_content_guards_skill_md_and_traversal(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    for path in ("", SKILL_MD, f"/{SKILL_MD}"):
        with pytest.raises(BadRequestError, match=r"不可删除 SKILL\.md"):
            await svc.svc.delete_file_content(row.id, path)

    with pytest.raises(BadRequestError, match="非法路径"):
        await svc.svc.delete_file_content(row.id, "a/../../etc/passwd")

    svc.stubs.delete_file.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_content_maps_errors(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    svc.stubs.delete_file.side_effect = FileNotFoundError
    with pytest.raises(NotFoundError):
        await svc.svc.delete_file_content(row.id, "refs/a.md")

    svc.stubs.delete_file.side_effect = ValueError("系统目录不可删")
    with pytest.raises(BadRequestError, match="系统目录不可删"):
        await svc.svc.delete_file_content(row.id, "refs")


@pytest.mark.asyncio
async def test_delete_file_content_refreshes_layout(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    await svc.svc.delete_file_content(row.id, "refs/a.md")

    svc.stubs.delete_file.assert_called_once_with(TENANT, row.slug, "refs/a.md")
    svc.stubs.build_layout.assert_called_once_with(TENANT, row.slug)


@pytest.mark.asyncio
async def test_reindex_refreshes_layout_and_returns_out(svc) -> None:
    row = make_row()
    svc.db.get = AsyncMock(return_value=row)

    out = await svc.svc.reindex(row.id)

    assert row.config["layout"] == {"files": []}
    assert out.id == row.id


@pytest.mark.asyncio
async def test_refresh_layout_merges_into_existing_config(svc) -> None:
    row = make_row(config={"other": 1})
    svc.db.get = AsyncMock(return_value=row)

    await svc.svc.reindex(row.id)

    assert row.config == {"other": 1, "layout": {"files": []}}
