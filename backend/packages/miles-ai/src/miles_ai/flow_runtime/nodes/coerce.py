"""画布参数收敛：节点 ``node_data`` / 上游 ``inputs`` 的类型兜底。

``graph_json`` 是用户在画布编辑器里手写/粘贴的 JSON，字段类型完全不可控：
``max_iterations`` 可能写成 ``"十次"``、``input_key`` 可能写成数组、
``threshold`` 可能是 ``null``、``model_config_id`` 可能不是 UUID。
节点里直接 ``int()`` / ``float()`` / ``UUID()`` / ``value in dict`` 会分别抛
``ValueError`` / ``TypeError``（unhashable），一路冒成 HTTP 500 —— 而这类问题
本该是「配置写错」的可读 400 或直接走默认值。

本模块只做「把值收敛成可用的标量」，不解释业务语义。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from miles_common.exceptions import BadRequestError

#: 字符串布尔里视为「假」的写法（模型/前端/手写 JSON 都会出现）。
_FALSE_TOKENS = frozenset({"false", "0", "no", "off", "n", "否", "假", ""})


def as_int(value: object, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    """把画布值收敛成 int；``None`` / ``""`` / 非数字字符串 / 容器都回退 ``default``。

    ``True`` / ``False`` 不参与（``bool`` 是 ``int`` 子类，``int(True) == 1`` 会让
    ``n: true`` 静默变成 1 张）。
    """
    parsed: int | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        parsed = int(value) if value == value and value not in (float("inf"), float("-inf")) else None
    elif isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            try:
                parsed = int(float(value.strip()))
            except (ValueError, OverflowError):
                parsed = None
    if parsed is None:
        parsed = default
    if minimum is not None and parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def as_float(value: object, default: float) -> float:
    """把画布值收敛成 float；非数字回退 ``default``（``0`` 是合法值，不做 falsy 判断）。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def as_bool(value: object, default: bool) -> bool:
    """把画布值收敛成 bool；``"false"`` / ``"0"`` / ``"否"`` 等字符串视为假。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_TOKENS
    if isinstance(value, (int, float)):
        return value != 0
    return default


def as_key(value: object, default: str) -> str:
    """收敛成可用作 dict key / ``in`` 判断的字符串。

    画布把 ``input_key`` 写成数组或对象时，``value in inputs`` 会抛
    ``TypeError: unhashable type``。
    """
    if isinstance(value, str):
        text = value.strip()
        return text or default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


def as_optional_uuid(value: object, *, label: str) -> UUID | None:
    """把画布里的 ID 收敛成 UUID；空值返回 ``None``，格式非法抛 ``BadRequestError``。"""
    if value is None or value == "" or value is False:
        return None
    text = value.strip() if isinstance(value, str) else str(value)
    if not text:
        return None
    try:
        return UUID(text)
    except (ValueError, AttributeError, TypeError) as exc:
        raise BadRequestError(f"{label} 不是合法的 UUID：{text[:64]}") from exc


def as_required_uuid(value: object, *, label: str) -> UUID:
    """同 ``as_optional_uuid``，但缺失时抛 ``BadRequestError``。"""
    parsed = as_optional_uuid(value, label=label)
    if parsed is None:
        raise BadRequestError(f"缺少 {label}")
    return parsed


def hit_score(hit: object, default: float = 0.0) -> float:
    """取检索命中的 ``score``；非 dict / 缺失 / 非数字一律回退 ``default``。

    向量库 payload 与上游节点输出都可能把 ``score`` 写成字符串或 ``None``，
    直接参与比较会抛 ``TypeError``（``None >= float``、``str >= float``）。
    """
    if not isinstance(hit, dict):
        return default
    return as_float(hit.get("score"), default)


def as_dict(value: object) -> dict[str, Any]:
    """收敛成 dict；非映射类型返回空 dict（避免 ``dict("abc")`` 抛 ValueError）。"""
    return value if isinstance(value, dict) else {}
