"""最小 Celery 应用：仅供业务侧按任务名投递，不含任务注册与调度。

任务注册（include）、执行期时限（task_annotations）、beat 调度由 worker 启动模块补齐，
以使 L1 业务代码投递任务时无需依赖 worker 包。

注意：队列路由（task_routes）**留在本模块**——它由投递方求值（send_task → amqp router），
API 进程不再 import worker 模块，路由若挪到 worker 会导致任务落错队列。

投递/撤销统一走 ``dispatch_task`` / ``revoke_task``：两者都是**同步 broker 往返**，
在 ``async def`` 里直调会阻塞事件循环（守卫见 tests/test_no_blocking_calls_in_async.py）。
"""

from __future__ import annotations

import asyncio
from typing import Any

from celery import Celery

from miles_core.config import get_settings
from miles_core.jobs.tasks import TASK_NAMESPACE
from miles_core.logging import get_logger

logger = get_logger(__name__)

_settings = get_settings()

# Celery 在 result consumer 重连再失败后抛此文案，且进程内不可自愈，须重建 backend。
_RESULT_STORE_FATAL = "Retry limit exceeded while trying to reconnect to the Celery result store"

celery_app = Celery(
    "milesai",
    broker=_settings.celery_broker_url,
    backend=_settings.celery_result_backend,
)

_redis_transport = {
    "socket_keepalive": True,
    "health_check_interval": 25,
    "retry_on_timeout": True,
}

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Shanghai",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_default_queue="default",
    task_soft_time_limit=_settings.celery_task_soft_time_limit_sec,
    task_time_limit=_settings.celery_task_time_limit_sec,
    # 连接韧性：本地 Docker Redis 闪断 / sleep 唤醒后尽量自愈，避免 API 长驻进程卡死
    broker_connection_retry_on_startup=True,
    broker_connection_retry=True,
    broker_transport_options={**_redis_transport, "visibility_timeout": 3600},
    result_backend_transport_options=dict(_redis_transport),
    redis_backend_health_check_interval=25,
    result_backend_always_retry=True,
    result_backend_max_retries=20,
    # 队列路由必须在最小 app 内：task_routes 由**投递方**求值
    # （send_task → amqp router），API 进程不再 import worker 模块，
    # 若把路由留在 worker，ingest 会被投到 default 而非 parse 队列。
    # 模式取自 miles_core.jobs.tasks.TASK_NAMESPACE（线级协议，勿改成模块路径）。
    task_routes={
        f"{TASK_NAMESPACE}ingest.*": {"queue": "parse"},
        f"{TASK_NAMESPACE}ocr.*": {"queue": "ocr"},
        f"{TASK_NAMESPACE}embed.*": {"queue": "embed"},
    },
)


def is_result_store_fatal(exc: BaseException) -> bool:
    """是否为 Celery result store 重连耗尽（进程内须重建连接）。"""
    return isinstance(exc, RuntimeError) and _RESULT_STORE_FATAL in str(exc)


def reset_celery_io(app: Celery | None = None) -> None:
    """丢弃卡死的 broker pool / result backend，下次访问时重建。"""
    app = app or celery_app
    try:
        pool = getattr(app, "_pool", None)
        if pool is not None:
            close_all = getattr(pool, "force_close_all", None) or getattr(pool, "close", None)
            if callable(close_all):
                close_all()
    except Exception:
        # 尽力清理：连接已卡死，此处失败不影响后续重建
        logger.debug("关闭 Celery broker pool 失败", exc_info=True)
    try:
        app._pool = None  # type: ignore[attr-defined]
    except Exception:
        # 旧版本 Celery 的 _pool 可能是只读属性，保持原样即可
        logger.debug("重置 Celery broker pool 引用失败", exc_info=True)

    backend = app.__dict__.get("backend")
    if backend is not None:
        for meth in ("close", "cleanup"):
            fn = getattr(backend, meth, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    # 关闭失败也要继续丢弃引用，重建时会新建 backend
                    logger.debug("关闭 Celery result backend 失败", exc_info=True)
                break
    app.__dict__.pop("backend", None)


def send_task_resilient(
    name: str,
    args: list[Any] | tuple[Any, ...] | None = None,
    kwargs: dict[str, Any] | None = None,
    **options: Any,
):
    """投递任务；若命中 result store 卡死则重建连接并重试一次。"""
    try:
        return celery_app.send_task(name, args=args, kwargs=kwargs, **options)
    except Exception as exc:
        if not is_result_store_fatal(exc):
            raise
        logger.warning("Celery result store 卡死，重建连接后重试投递 name=%s", name)
        reset_celery_io()
        return celery_app.send_task(name, args=args, kwargs=kwargs, **options)


async def dispatch_task(
    name: str,
    args: list[Any] | tuple[Any, ...] | None = None,
    kwargs: dict[str, Any] | None = None,
    **options: Any,
):
    """异步投递：``send_task`` 是**同步 broker 发布**，须挪到线程池。

    ``async def`` 里直接调 ``send_task_resilient`` 会在事件循环上做一次 AMQP 往返；
    命中 result store 卡死时还会连带 ``reset_celery_io()`` 的同步 socket 清理，阻塞更久。
    统一走本封装，投递方（API / 服务层）不必各自记得 ``to_thread``。

    Kombu 的 producer / connection pool 本身线程安全，Celery 也支持从线程投递，
    因此多线程共用 ``celery_app`` 是安全的。
    """
    return await asyncio.to_thread(send_task_resilient, name, args=args, kwargs=kwargs, **options)


async def revoke_task(celery_task_id: str, *, terminate: bool = True) -> None:
    """异步撤销：``control.revoke`` 是同步广播（broker 往返），同样须离线执行。

    ``terminate=True`` 会向 worker 进程发信号，属重操作；放进线程池既避免阻塞事件循环，
    也让批量取消不会把 N 次往返串行压在同一帧上。
    """
    await asyncio.to_thread(celery_app.control.revoke, celery_task_id, terminate=terminate)
