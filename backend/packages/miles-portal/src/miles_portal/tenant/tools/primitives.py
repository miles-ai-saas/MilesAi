"""工具域共用的纯函数，与「内置/自定义」无关。

放在顶层而非 ``handlers/`` 下：``safe_calculate`` 供 calculator handler，``apply_template``
供 ``invoke/custom.py``（租户 HTTP 工具的 URL/headers 模板）——后者不是内置工具路径，
若留在 ``handlers/`` 会让「自定义」分支反向依赖「内置 handler」包。
"""

import ast
import math
import operator as op

#: 表达式长度上限。模型会写出上千字符的“算式”，既无意义又白烧解析时间。
MAX_EXPR_CHARS = 500
#: 幂指数上限。``9**9**9`` 让 CPython 构造天文数字级整数，直接卡死进程（拒绝服务）。
MAX_POW_EXPONENT = 1000
#: 结果绝对值上限。避免 ``1e308 * 1e308`` 得到 inf / 天文数字污染下游计费与展示。
MAX_ABS_RESULT = 1e18

_SAFE_OPS = {
    ast.Add: op.add,
    ast.Sub: op.sub,
    ast.Mult: op.mul,
    ast.Div: op.truediv,
    ast.Pow: op.pow,
    ast.USub: op.neg,
}


def _check_magnitude(value: float | int) -> None:
    """校验数值有限且不超过业务上限（``int`` 不转 float，避免大整数溢出抛错）。"""
    if (
        isinstance(value, bool)
        # float 的 inf/nan 一律拒绝；int 不转 float，避免大整数溢出抛错。
        or (isinstance(value, float) and not math.isfinite(value))
        or abs(value) > MAX_ABS_RESULT
    ):
        raise ValueError("数值超出范围")


def _eval_expr(node: ast.AST) -> float | int:
    if isinstance(node, ast.Constant):
        value = node.value
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("仅支持数字常量")
        _check_magnitude(value)
        return value
    if isinstance(node, ast.BinOp):
        fn = _SAFE_OPS.get(type(node.op))
        if fn is None:
            # ``%`` / ``//`` 等未收录运算符曾直接 KeyError → 500，此处按参数错误处理。
            raise ValueError("不支持的运算符")
        left = _eval_expr(node.left)
        right = _eval_expr(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > MAX_POW_EXPONENT:
            raise ValueError("幂指数过大")
        if isinstance(node.op, ast.Div) and right == 0:
            raise ValueError("除数不能为 0")
        try:
            result = fn(left, right)
        except (OverflowError, ZeroDivisionError) as exc:
            raise ValueError("计算结果超出范围") from exc
        if isinstance(result, complex):
            # 负数开分数次幂（``(-8) ** 0.5``）会得到复数，计算器不适用。
            raise ValueError("计算结果超出范围")
        _check_magnitude(result)
        return result
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return _SAFE_OPS[ast.USub](_eval_expr(node.operand))
    raise ValueError("不支持的表达式")


def safe_calculate(expression: str) -> float:
    """解析并安全求值四则运算表达式，不支持函数与变量。"""
    text = str(expression or "").strip()
    if not text:
        raise ValueError("表达式为空")
    if len(text) > MAX_EXPR_CHARS:
        raise ValueError(f"表达式过长（上限 {MAX_EXPR_CHARS} 字符）")
    tree = ast.parse(text, mode="eval")
    return float(_eval_expr(tree.body))


def apply_template(template: str, params: dict) -> str:
    """将 ``{{key}}`` 占位符替换为 params；未提供的占位符保持原样。"""
    out = template
    for k, v in params.items():
        out = out.replace(f"{{{{{k}}}}}", str(v))
    return out
