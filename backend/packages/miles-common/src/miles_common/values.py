"""运营/LLM 写入 JSON 配置的标量收敛。

``agent.config`` / 工具 ``config`` / 钩子配置都是**用户或模型写进 JSONB 的自由结构**：
同一字段可能出现 ``"30"``、``30.0``、``null``、``"30次"``、``true``。
直接 ``int(cfg.get(...))`` / ``float(cfg.get(...))`` 会分别抛 ``TypeError``（``None``）
与 ``ValueError``（非数字串），一路冒成 HTTP 500 —— 一个写错的配置项就能让整个
智能体的对话入口全线不可用。

此模块只负责「把值收敛成可用的标量并夹取到业务区间」，不解释业务语义。
"""

from __future__ import annotations

import math
from typing import Any

#: 字符串布尔里视为「假」的写法（前端表单、手写 JSON、模型输出都会出现）。
FALSE_TOKENS = frozenset({"false", "0", "no", "off", "n", "否", "假", ""})


def as_int(
    value: object,
    default: int = 0,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """把配置值收敛成 int；非数字/容器/NaN 一律回退 ``default``。

    ``True`` / ``False`` 不参与转换：``bool`` 是 ``int`` 子类，``int(True) == 1``
    会让 ``n: true`` 静默变成 1。
    """
    parsed: int | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        parsed = int(value) if math.isfinite(value) else None
    elif isinstance(value, str):
        text = value.strip()
        try:
            parsed = int(text)
        except ValueError:
            try:
                parsed = int(float(text))
            except (ValueError, OverflowError):
                parsed = None
    if parsed is None:
        parsed = default
    if minimum is not None and parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def as_float(
    value: object,
    default: float = 0.0,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    """把配置值收敛成 float 并夹取；非数字回退 ``default``。

    ``0`` 是合法值，故不做 falsy 判断（``temperature: 0`` 必须保住）。
    """
    parsed: float | None = None
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            parsed = None
    if parsed is None or not math.isfinite(parsed):
        parsed = default
    if minimum is not None and parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def as_bool(value: object, default: bool = False) -> bool:
    """把配置值收敛成 bool；``"false"`` / ``"0"`` / ``"否"`` 等字符串视为假。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in FALSE_TOKENS
    if isinstance(value, (int, float)):
        return value != 0
    return default


def as_config(value: object) -> dict[str, Any]:
    """把 ``agent.config`` 之类的字段收敛成 dict；``None``/非映射返回空 dict。"""
    return value if isinstance(value, dict) else {}


def cfg_int(
    config: object,
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """读 ``config[key]`` 并按 int 收敛夹取。"""
    return as_int(as_config(config).get(key), default, minimum=minimum, maximum=maximum)


def cfg_float(
    config: object,
    key: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    """读 ``config[key]`` 并按 float 收敛夹取。"""
    return as_float(as_config(config).get(key), default, minimum=minimum, maximum=maximum)


def cfg_bool(config: object, key: str, default: bool = False) -> bool:
    """读 ``config[key]`` 并按 bool 收敛。"""
    return as_bool(as_config(config).get(key), default)
