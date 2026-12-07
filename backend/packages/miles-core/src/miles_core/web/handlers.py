"""全局异常处理器。

AppError → JSON {code, message, data:null, trace_id}；校验失败 422；未捕获 500（非 debug 时隐藏细节）。
"""

from __future__ import annotations

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from miles_common.exceptions import AppError
from miles_core.config import get_settings
from miles_core.logging import get_logger

logger = get_logger(__name__)


def _format_validation_message(exc: RequestValidationError) -> str:
    if not exc.errors():
        return "参数校验失败"
    err = exc.errors()[0]
    msg = str(err.get("msg") or "参数校验失败")
    for prefix in ("Value error, ", "Assertion failed, "):
        if msg.startswith(prefix):
            msg = msg[len(prefix) :]
    loc = err.get("loc") or ()
    parts = [str(x) for x in loc if x not in ("body", "query", "path")]
    if parts:
        return f"{'.'.join(parts)}: {msg}"
    return msg


def _cors_headers(request: Request) -> dict[str, str]:
    """为异常响应补 CORS 头；来源与凭证开关均取全局配置，与 CORSMiddleware 保持一致。"""
    settings = get_settings()
    origin = request.headers.get("origin")
    if origin and origin in settings.cors_origin_list:
        headers = {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
        }
        if settings.cors_allow_credentials:
            headers["Access-Control-Allow-Credentials"] = "true"
        return headers
    return {}


def _error_envelope(
    request: Request,
    *,
    status_code: int,
    code: int,
    message: str,
) -> JSONResponse:
    trace_id = getattr(request.state, "trace_id", None)
    return JSONResponse(
        status_code=status_code,
        headers=_cors_headers(request),
        content={
            "code": code,
            "message": message,
            "data": None,
            "trace_id": trace_id,
        },
    )


def _public_message(exc: Exception) -> str:
    """对外错误文案：开发环境可带细节，生产环境泛化。"""
    settings = get_settings()
    if settings.debug:
        return str(exc)
    if isinstance(exc, SQLAlchemyError):
        orig = getattr(exc, "orig", None)
        detail = str(orig or exc).lower()
        if "does not exist" in detail or "undefinedcolumn" in detail:
            return "数据库结构未同步，请执行 `milesai migrate` 后重试"
        return "数据库操作失败，请稍后重试或联系管理员"
    return "服务器内部错误"


def public_error_message(exc: Exception) -> str:
    """对外错误文案（供中间件等无 Request 上下文处复用，语义同 ``_public_message``）。"""
    return _public_message(exc)


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Pydantic 校验失败：取首条错误格式化为 422 响应。"""
    detail = _format_validation_message(exc)
    return _error_envelope(request, status_code=422, code=422, message=detail)


async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    """业务异常：沿用异常自带的 status_code / code 输出统一信封。"""
    resp = _error_envelope(
        request,
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
    )
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is not None and int(retry_after) > 0:
        resp.headers["Retry-After"] = str(int(retry_after))
    return resp


async def sqlalchemy_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """数据库异常：记录堆栈后返回 500（文案经 ``_public_message`` 脱敏）。"""
    logger.exception(
        "SQLAlchemy error path=%s trace_id=%s",
        request.url.path,
        getattr(request.state, "trace_id", None),
    )
    return _error_envelope(
        request,
        status_code=500,
        code=500,
        message=_public_message(exc),
    )


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底异常：记录堆栈后返回 500（非 debug 隐藏细节）。"""
    logger.exception(
        "Unhandled error path=%s trace_id=%s",
        request.url.path,
        getattr(request.state, "trace_id", None),
    )
    return _error_envelope(
        request,
        status_code=500,
        code=500,
        message=_public_message(exc),
    )


exception_handlers = {
    RequestValidationError: validation_error_handler,
    AppError: app_error_handler,
    SQLAlchemyError: sqlalchemy_error_handler,
    Exception: unhandled_error_handler,
}
