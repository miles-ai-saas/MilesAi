"""CSV 导入的边界：BOM、空内容、行数上限、脏列与未知 expected_mode。

导入是「一次写入几十上百条用例」的入口，校验漏了会把脏数据直接落库，
而且后续批跑才对用户报错。
"""

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.eval.services.csv_import import build_expected, parse_eval_cases_csv


def test_empty_content_rejected() -> None:
    with pytest.raises(BadRequestError, match="内容为空"):
        parse_eval_cases_csv("   \n  ")


def test_bom_is_stripped() -> None:
    rows = parse_eval_cases_csv("\ufeffquery\n问题\n")

    assert rows[0]["query"] == "问题"


def test_header_only_yields_no_rows() -> None:
    with pytest.raises(BadRequestError, match="没有有效的 query 行"):
        parse_eval_cases_csv("query,name\n")


def test_blank_query_rows_are_skipped() -> None:
    rows = parse_eval_cases_csv("query,name\n ,空\n有效,名\n")

    assert [r["query"] for r in rows] == ["有效"]
    assert rows[0]["name"] == "名"


def test_row_limit_is_enforced() -> None:
    body = "query\n" + "\n".join(f"q{i}" for i in range(3))

    with pytest.raises(BadRequestError, match="最多导入 2 条"):
        parse_eval_cases_csv(body, max_rows=2)


def test_row_limit_allows_exact_max() -> None:
    body = "query\n" + "\n".join(f"q{i}" for i in range(2))

    assert len(parse_eval_cases_csv(body, max_rows=2)) == 2


def test_invalid_expected_mode_reports_row_number() -> None:
    body = "query,expected_mode,expected_value\n好行,contains,a\n坏行,vibes,b\n"

    with pytest.raises(BadRequestError, match="第 3 行"):
        parse_eval_cases_csv(body)


def test_supported_modes_only() -> None:
    for mode in ("exact", "contains", "rubric"):
        assert build_expected(mode, "v") == {mode: "v"}
    assert build_expected("contains_all", "a|b") == {"contains_all": ["a", "b"]}
    assert build_expected("", "v") is None


def test_unsupported_build_mode_raises() -> None:
    with pytest.raises(BadRequestError, match="expected_mode"):
        build_expected("vibes", "v")


def test_contains_all_without_parts_is_none() -> None:
    assert build_expected("contains_all", " | ") is None


def test_headers_are_case_and_space_insensitive() -> None:
    rows = parse_eval_cases_csv(" Query , Name , Expected_Mode , Expected_Value \n问题,名,contains,答案\n")

    assert rows[0]["query"] == "问题"
    assert rows[0]["name"] == "名"
    assert rows[0]["expected"] == {"contains": "答案"}


def test_mode_column_without_value_column() -> None:
    rows = parse_eval_cases_csv("query,expected_mode\n问题,exact\n")

    # 有 mode 却没 value：按空值处理，expected 为 None
    assert rows[0]["expected"] is None


def test_unknown_extra_columns_are_ignored() -> None:
    rows = parse_eval_cases_csv("query,note\na,备注\n")

    assert rows[0] == {"query": "a", "name": None, "expected": None}


def test_headerless_content_rejected() -> None:
    # 仅有 BOM：strip 后非空，去掉 BOM 后就没有任何表头了
    with pytest.raises(BadRequestError, match="表头"):
        parse_eval_cases_csv("\ufeff")


def test_contains_all_shortcut_column() -> None:
    rows = parse_eval_cases_csv("query,contains_all\n问题,a|b\n")

    assert rows[0]["expected"] == {"contains_all": ["a", "b"]}


def test_contains_all_shortcut_blank_is_ignored() -> None:
    rows = parse_eval_cases_csv("query,contains_all\n问题, | \n")

    assert rows[0]["expected"] is None
