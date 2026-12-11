"""``safe_calculate`` 的护栏：脏表达式不能把工具调用炸成 500。

模型给出的「算式」五花八门：``1+``、``10 % 3``、``x+1``、``9**9**9``、
``1/0``、``(-8)**0.5``。历史实现只收录了 ``+ - * / ** 负号``，其余运算符
直接 ``KeyError``；除零/天文数字/超长表达式同样冒成 500，整轮对话直接中断。
本文件钉住「一律 ValueError」的收敛契约，由 handler 再映射为 400。
"""

from __future__ import annotations

import pytest

from miles_portal.tenant.tools import primitives as mod


def test_basic_arithmetic() -> None:
    assert mod.safe_calculate("1+2*3") == 7.0
    assert mod.safe_calculate(" (1 + 2) / 3 ") == 1.0
    assert mod.safe_calculate("-4 * -2") == 8.0


def test_int_result_is_float() -> None:
    assert isinstance(mod.safe_calculate("2**10"), float)


@pytest.mark.parametrize("expr", ["", "   ", None])
def test_empty_expression_rejected(expr: object) -> None:
    with pytest.raises(ValueError, match="表达式为空"):
        mod.safe_calculate(expr)  # type: ignore[arg-type]


def test_overlong_expression_rejected() -> None:
    with pytest.raises(ValueError, match="过长"):
        mod.safe_calculate("1+" * (mod.MAX_EXPR_CHARS // 2 + 10))


def test_syntax_error_propagates_as_value_error() -> None:
    with pytest.raises(SyntaxError):
        mod.safe_calculate("1+")


@pytest.mark.parametrize("expr", ["10 % 3", "7 // 2", "1 << 3", "1 & 1"])
def test_unsupported_operator_rejected(expr: str) -> None:
    """未收录运算符过去是 ``KeyError``（→500），现在必须是 ``ValueError``。"""
    with pytest.raises(ValueError, match="不支持的运算符"):
        mod.safe_calculate(expr)


@pytest.mark.parametrize("expr", ["x + 1", "f(1)", "+1", "1 if True else 2"])
def test_unsupported_node_rejected(expr: str) -> None:
    with pytest.raises(ValueError, match="不支持的表达式"):
        mod.safe_calculate(expr)


def test_division_by_zero_rejected() -> None:
    with pytest.raises(ValueError, match="除数不能为 0"):
        mod.safe_calculate("1/0")


def test_power_exponent_guard() -> None:
    """``9**9**9`` 会让 CPython 构造天文数字级整数，必须在求值前挡住。"""
    with pytest.raises(ValueError, match="幂指数过大"):
        mod.safe_calculate("9**9**9")


def test_power_within_guard_is_allowed() -> None:
    assert mod.safe_calculate("2**50") == float(2**50)


def test_result_magnitude_guard() -> None:
    with pytest.raises(ValueError, match="数值超出范围"):
        mod.safe_calculate("1e17*1e2")


def test_float_overflow_rejected() -> None:
    """``10.0**400`` 触发 OverflowError，必须收敛成 ValueError。"""
    with pytest.raises(ValueError, match="计算结果超出范围"):
        mod.safe_calculate("10.0**400")


def test_complex_result_rejected() -> None:
    """负数开分数次幂得到复数，计算器不适用。"""
    with pytest.raises(ValueError, match="计算结果超出范围"):
        mod.safe_calculate("(-8)**0.5")


def test_non_number_constant_rejected() -> None:
    with pytest.raises(ValueError, match="仅支持数字常量"):
        mod.safe_calculate("'abc'")


def test_bool_constant_rejected() -> None:
    with pytest.raises(ValueError, match="仅支持数字常量"):
        mod.safe_calculate("True")


def test_infinite_constant_rejected() -> None:
    """``1e400`` 解析为 inf：直接参与后续运算会污染结果。"""
    with pytest.raises(ValueError, match="数值超出范围"):
        mod.safe_calculate("1e400")


def test_huge_integer_literal_rejected() -> None:
    with pytest.raises(ValueError, match="数值超出范围"):
        mod.safe_calculate("9" * 20)


def test_apply_template_keeps_unknown_placeholder() -> None:
    assert mod.apply_template("{{base}}/x/{{id}}", {"base": "https://a"}) == "https://a/x/{{id}}"


def test_apply_template_stringifies_values() -> None:
    assert mod.apply_template("{{n}}", {"n": 3}) == "3"
