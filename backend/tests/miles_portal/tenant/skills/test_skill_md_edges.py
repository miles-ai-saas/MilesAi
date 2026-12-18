"""SKILL.md 解析/生成边界测试（CRLF、注释行、引号与换行注入防护）。"""

from __future__ import annotations

from miles_portal.tenant.skills.skill_md import build_skill_md, parse_skill_md, sync_meta_from_skill_md


def test_parse_without_frontmatter_returns_stripped_body():
    meta, body = parse_skill_md("\n  只有正文  \n")

    assert meta == {}
    assert body == "只有正文"


def test_parse_empty_content():
    assert parse_skill_md("") == ({}, "")


def test_parse_tolerates_empty_comment_and_colonless_lines_and_quotes():
    content = """---
# comment

description: '带引号描述'
no_colon_line
weird: "a: b"
---
body
"""
    meta, body = parse_skill_md(content)

    assert meta == {"description": "带引号描述", "weird": "a: b"}
    assert body == "body"


def test_parse_accepts_crlf_line_endings():
    content = "---\r\nname: crlf-skill\r\ndescription: win\r\n---\r\n正文\r\n"

    meta, body = parse_skill_md(content)

    assert meta == {"name": "crlf-skill", "description": "win"}
    assert body == "正文"


def test_parse_accepts_cr_only_line_endings():
    content = "---\rname: cr-skill\r---\r正文"

    meta, body = parse_skill_md(content)

    assert meta == {"name": "cr-skill"}
    assert body == "正文"


def test_build_skill_md_without_body():
    md = build_skill_md("n", None, "   ")

    assert md == "---\nname: n\ndescription: \n---\n"


def test_build_skill_md_sanitizes_newline_injection_in_name_and_description():
    md = build_skill_md("real\nother: injected", "line1\nline2")

    meta, _body = parse_skill_md(md)

    assert meta == {"name": "real other: injected", "description": "line1 line2"}
    assert "injected: " not in md


def test_sync_meta_from_skill_md_missing_fields_returns_none():
    assert sync_meta_from_skill_md("# no frontmatter") == (None, None)
    assert sync_meta_from_skill_md('---\nname: ""\ndescription:\n---\n') == (None, None)
