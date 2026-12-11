"""工具域共用的出站失败构造。

工具执行会打到用户配置的任意地址（HTTP 工具、Webhook、自建服务）。这些地址
不可达、超时、TLS 失败时，``httpx`` 抛的是自己的异常类型，既不是
``BadRequestError``（工具循环不会转成可读回复），也不该按 500 处理——问题在上游
而不是平台内部。此处统一收敛成 502 ``AppError``，并按异常类别给出可读原因，
顺带避免把底层异常原文（含内网地址、代理配置）回给模型或前端。
"""

from __future__ import annotations

import httpx

from miles_common.exceptions import AppError

#: 上游工具/服务不可用（网关错误）。
TOOL_UPSTREAM_STATUS = 502


def outbound_error(tool_label: str, exc: BaseException) -> AppError:
    """把出站请求异常收敛成可读的 502。"""
    if isinstance(exc, httpx.TimeoutException):
        reason = "请求超时"
    elif isinstance(exc, httpx.ConnectError):
        reason = "连接失败"
    elif isinstance(exc, httpx.HTTPStatusError):
        reason = f"上游返回 HTTP {exc.response.status_code}"
    else:
        reason = "请求失败"
    return AppError(f"{tool_label}{reason}", status_code=TOOL_UPSTREAM_STATUS)
