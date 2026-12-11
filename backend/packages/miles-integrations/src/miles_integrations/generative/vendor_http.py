"""生成类厂商 HTTP 响应解析的共用容错。

三家厂商（万相 / 豆包 / OpenAI 兼容）都会在网关异常、限流或参数错误时返回
非 JSON（HTML 错误页、空体）或把某个节点写成字符串。调用方若直接
``resp.json()`` / ``output.get(...)``，异常会以 500 冒到客户端，把厂商侧故障
伪装成本服务的 bug，也丢掉可读的厂商报错。
"""

from __future__ import annotations

from typing import Any

import httpx

from miles_common.exceptions import AppError


def coerce_dict(value: object) -> dict[str, Any]:
    """把厂商返回的任意节点收敛成 dict。

    万相在参数错误时会把 ``output`` 写成字符串（如 ``"InvalidParameter"``），
    直接 ``.get(...)`` 会 AttributeError 冒成 500。
    """
    return value if isinstance(value, dict) else {}


def parse_json_response(resp: httpx.Response, *, label: str, vendor: str = "") -> dict[str, Any]:
    """解析厂商响应；非 JSON（网关错误页 / 空体）或非对象结构统一转 502。

    ``resp.json()`` 在网关返回 HTML / 空体时抛 ``ValueError``，不接住就会以
    500 冒到客户端。
    """
    prefix = f"{vendor}{label}" if vendor else label
    try:
        data = resp.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError(f"{prefix}返回非 JSON: {resp.text[:200]}", status_code=502) from exc
    if not isinstance(data, dict):
        raise AppError(f"{prefix}返回结构异常", status_code=502)
    return data


def positive_float(value: object, default: float) -> float:
    """把后台配置的间隔/超时解析成正浮点；脏值回退 default（避免除零与负数）。"""
    if value is None or value == "":
        return default
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def coerce_int(value: object, default: int) -> int:
    """把张数/张数类参数解析成 int；``"两张"`` / ``None`` / 浮点脏值回退 default。

    LLM 生成工具参数时会把 ``n`` 写成中文数字或带单位字符串，直接 ``int()``
    抛 ``ValueError``（HTTP 500）。
    """
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def image_result_items(payload: object) -> list[dict[str, Any]]:
    """从生图响应里取出 ``data`` / ``results`` 数组，只保留 dict 元素。

    三家生图 API 都会把 ``data`` 写成非数组（错误体里是字符串/对象）或塞入
    非对象元素；调用方直接 ``item.get(...)`` 会 AttributeError 冒成 500。
    """
    if not isinstance(payload, dict):
        return []
    for key in ("data", "results", "images"):
        items = payload.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []
