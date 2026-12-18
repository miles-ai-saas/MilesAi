"""``skill_layout`` 边界分支测试（索引扫描、路径校验、有界读取与脚手架）。"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from miles_portal.tenant.skills import skill_layout as mod
from miles_portal.tenant.skills.skill_layout import (
    ASSETS_DIR,
    REFERENCES_DIR,
    SCRIPTS_DIR,
    build_layout_index,
    format_layout_prompt_blocks,
    merge_layout_into_config,
    read_skill_resource,
    read_skill_script_source,
    scaffold_blank_layout,
)
from miles_portal.tenant.skills.storage import SKILL_MD_FILENAME


@pytest.fixture
def skill_tree(tmp_path, monkeypatch):
    tenant_id = uuid4()
    slug = "demo-skill"

    def _dir(tid, s):
        return tmp_path / str(tid) / s

    monkeypatch.setattr("miles_portal.tenant.skills.skill_layout.skill_package_dir", _dir)
    monkeypatch.setattr("miles_portal.tenant.skills.storage.skill_package_dir", _dir)
    base = _dir(tenant_id, slug)
    base.mkdir(parents=True)
    return tenant_id, slug, base


def test_build_layout_index_warns_when_skill_md_missing(skill_tree):
    tenant_id, slug, _base = skill_tree

    layout = build_layout_index(tenant_id, slug)

    assert layout["warnings"] == ["缺少 SKILL.md"]
    assert layout["reference_index"] == []
    assert layout["script_index"] == []
    assert layout["asset_index"] == []


def test_scan_dir_filters_dotfiles_dirs_and_unknown_extensions(skill_tree):
    tenant_id, slug, base = skill_tree
    refs = base / REFERENCES_DIR
    (refs / "nested").mkdir(parents=True)
    (refs / "a.md").write_text("\n\n# 标题\n内容", encoding="utf-8")
    (refs / "b.bin").write_text("ignored", encoding="utf-8")
    (refs / ".hidden.md").write_text("hidden", encoding="utf-8")
    (refs / "nested" / "plain.txt").write_text("", encoding="utf-8")
    assets = base / ASSETS_DIR
    assets.mkdir()
    (assets / "logo.PNG").write_bytes(b"\x89PNG")
    (assets / "notes.md").write_text("asset note", encoding="utf-8")
    scripts = base / SCRIPTS_DIR
    scripts.mkdir()
    (scripts / "run.py").write_text("print(1)", encoding="utf-8")
    (scripts / "notes.md").write_text("ignored in scripts", encoding="utf-8")

    layout = build_layout_index(tenant_id, slug)

    assert [i["path"] for i in layout["reference_index"]] == ["references/a.md", "references/nested/plain.txt"]
    assert layout["reference_index"][0]["summary"] == "标题"
    assert layout["reference_index"][1]["summary"] == ""
    assert [i["path"] for i in layout["asset_index"]] == ["assets/logo.PNG", "assets/notes.md"]
    assert layout["asset_index"][0]["summary"] == ""
    assert layout["asset_index"][1]["summary"] == "asset note"
    assert [i["path"] for i in layout["script_index"]] == ["scripts/run.py"]


def test_scan_dir_swallows_oserror_when_reading_summary(skill_tree, monkeypatch):
    tenant_id, slug, base = skill_tree
    refs = base / REFERENCES_DIR
    refs.mkdir()
    (refs / "bad.md").write_text("# x", encoding="utf-8")

    original = Path.read_text

    def flaky_read_text(self, *args, **kwargs):
        if self.name == "bad.md":
            raise OSError("permission denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)

    layout = build_layout_index(tenant_id, slug)

    assert layout["reference_index"] == [{"path": "references/bad.md", "summary": ""}]


def test_merge_layout_into_config_defaults():
    merged = merge_layout_into_config(None, {})

    assert merged == {
        "layout": {
            "layout_version": mod.LAYOUT_VERSION,
            "reference_index": [],
            "script_index": [],
            "asset_index": [],
            "warnings": [],
        }
    }


def test_format_layout_prompt_blocks_handles_missing_and_empty():
    assert format_layout_prompt_blocks(None) == []
    assert format_layout_prompt_blocks({}) == []
    blocks = format_layout_prompt_blocks(
        {
            "reference_index": [{"path": "references/a.md"}],
            "script_index": [{"path": "scripts/a.py", "summary": "跑脚本"}],
        }
    )
    assert blocks[0].endswith("- references/a.md")
    assert " — 跑脚本" in blocks[1]


def test_resolve_rejects_empty_dotdot_and_missing(skill_tree):
    _tenant_id, _slug, base = skill_tree
    with pytest.raises(ValueError, match="非法路径"):
        mod._resolve_under_skill_root(base, "  ")
    with pytest.raises(ValueError, match="非法路径"):
        mod._resolve_under_skill_root(base, "references/../x.md")
    with pytest.raises(FileNotFoundError):
        mod._resolve_under_skill_root(base, "references/missing.md")


def test_read_skill_resource_allows_skill_md_and_truncates(skill_tree):
    tenant_id, slug, base = skill_tree
    (base / SKILL_MD_FILENAME).write_text("# 标题\n正文", encoding="utf-8")
    refs = base / REFERENCES_DIR
    refs.mkdir()
    (refs / "big.txt").write_text("abcdef", encoding="utf-8")

    skill_doc = read_skill_resource(tenant_id, slug, SKILL_MD_FILENAME)
    assert skill_doc["truncated"] is False
    assert "正文" in skill_doc["content"]

    truncated = read_skill_resource(tenant_id, slug, "references/big.txt", max_chars=2)
    assert truncated == {"path": "references/big.txt", "content": "ab", "truncated": True, "size": 2}


def test_read_skill_resource_exact_max_not_truncated(skill_tree):
    tenant_id, slug, base = skill_tree
    refs = base / REFERENCES_DIR
    refs.mkdir()
    (refs / "ok.txt").write_text("abcd", encoding="utf-8")

    result = read_skill_resource(tenant_id, slug, "references/ok.txt", max_chars=4)

    assert result["truncated"] is False
    assert result["content"] == "abcd"


def test_read_skill_resource_rejects_disallowed_prefix_and_type(skill_tree):
    tenant_id, slug, base = skill_tree
    scripts = base / SCRIPTS_DIR
    scripts.mkdir()
    (scripts / "x.py").write_text("print(1)", encoding="utf-8")
    refs = base / REFERENCES_DIR
    refs.mkdir()
    (refs / "bin.exe").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="路径须位于"):
        read_skill_resource(tenant_id, slug, "scripts/x.py")
    with pytest.raises(ValueError, match="不支持的文件类型"):
        read_skill_resource(tenant_id, slug, "references/bin.exe")


def test_read_skill_script_source_rejects_bad_prefix_and_ext(skill_tree):
    tenant_id, slug, base = skill_tree
    scripts = base / SCRIPTS_DIR
    scripts.mkdir()
    (scripts / "bad.txt").write_text("x", encoding="utf-8")

    with pytest.raises(ValueError, match="脚本路径须位于"):
        read_skill_script_source(tenant_id, slug, "references/guide.md")
    with pytest.raises(ValueError, match="暂仅支持"):
        read_skill_script_source(tenant_id, slug, "scripts/bad.txt")


def test_scaffold_blank_layout_creates_example_files(skill_tree):
    tenant_id, slug, base = skill_tree

    scaffold_blank_layout(tenant_id, slug, name="新建技能")

    assert (base / REFERENCES_DIR).is_dir()
    assert (base / SCRIPTS_DIR).is_dir()
    md = (base / SKILL_MD_FILENAME).read_text(encoding="utf-8")
    assert "name: 新建技能" in md
    guide = (base / REFERENCES_DIR / "guide.md").read_text(encoding="utf-8")
    assert "skill_read_reference" in guide
    example = (base / SCRIPTS_DIR / "example_validate.py").read_text(encoding="utf-8")
    assert "def run(params):" in example
