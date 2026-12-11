"""配置标量收敛（``miles_common.values``）。

这些函数是「用户/模型写错的 config」与「500」之间唯一的一道闸：断言全部落在
脏值上，正常值只作对照。
"""

from __future__ import annotations

import pytest

from miles_common.values import (
    FALSE_TOKENS,
    as_bool,
    as_config,
    as_float,
    as_int,
    cfg_bool,
    cfg_float,
    cfg_int,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (3, 3),
        ("3", 3),
        (" 3 ", 3),
        ("3.9", 3),
        (3.9, 3),
        (True, 0),
        (False, 0),
        (None, 0),
        ([], 0),
        ({}, 0),
        ("3次", 0),
        (float("nan"), 0),
        (float("inf"), 0),
    ],
)
def test_as_int_falls_back_on_unparsable(value, expected):
    assert as_int(value, 0) == expected


def test_as_int_keeps_default_for_missing():
    assert as_int(None, 7) == 7


def test_as_int_clamps_range():
    assert as_int("999", 0, maximum=50) == 50
    assert as_int("-999", 0, minimum=1) == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.5, 0.5),
        ("0.5", 0.5),
        (" 0.5 ", 0.5),
        (1, 1.0),
        (None, 0.7),
        (True, 0.7),
        ("hot", 0.7),
        ([], 0.7),
        (float("nan"), 0.7),
        (float("inf"), 0.7),
    ],
)
def test_as_float_falls_back_on_unparsable(value, expected):
    assert as_float(value, 0.7) == pytest.approx(expected)


def test_as_float_keeps_zero_and_clamps():
    # ``temperature: 0`` 必须保住，不能被 falsy 兜底吞成默认值
    assert as_float(0, 0.7) == 0.0
    assert as_float("0", 0.7) == 0.0
    assert as_float(9, 0.7, maximum=2.0) == 2.0
    assert as_float(-9, 0.7, minimum=0.0) == 0.0


def test_as_bool_handles_text_and_numbers():
    assert as_bool(True) is True
    assert as_bool(False) is False
    assert as_bool(None, True) is True
    assert as_bool("false") is False
    assert as_bool(" FALSE ") is False
    assert as_bool("0") is False
    assert as_bool("否") is False
    assert as_bool("") is False
    assert as_bool("true") is True
    assert as_bool("是") is True
    assert as_bool(0) is False
    assert as_bool(2) is True
    assert as_bool([], True) is True
    assert "" in FALSE_TOKENS


def test_as_config_returns_empty_dict_for_non_mapping():
    assert as_config(None) == {}
    assert as_config(["a"]) == {}
    assert as_config("x") == {}
    assert as_config({"a": 1}) == {"a": 1}


def test_cfg_helpers_accept_any_config_shape():
    cfg = {"n": "2", "t": "0.1", "on": "no"}
    assert cfg_int(cfg, "n", 5) == 2
    assert cfg_float(cfg, "t", 0.7) == pytest.approx(0.1)
    assert cfg_bool(cfg, "on", True) is False
    # 缺失键 / None / 非映射 config 一律回默认值
    assert cfg_int(None, "n", 5) == 5
    assert cfg_float(["x"], "t", 0.7) == pytest.approx(0.7)
    assert cfg_bool({"on": None}, "on", True) is True
