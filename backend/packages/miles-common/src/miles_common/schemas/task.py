"""异步任务汇总 DTO（跨域共用的中立模型）。

``TaskSummary`` 原本定义在 ``tenant.tasks.schemas.task``，而 ``monitor`` 的报表接口
把它嵌进自己的响应（``tasks: TaskSummary``）。两个域因此多出一条纯 DTO 的 import 边 ——
监视器并不调用任务域的任何服务，只是复用同一个计数结构。

按本项目既有约定（共享 DTO 下沉中立域，参见 ``schemas/tag.py``），放这里；
``tenant.tasks.schemas.task`` 仍 re-export 保持既有 import 稳定。
"""

from pydantic import BaseModel, Field


class TaskSummary(BaseModel):
    """按状态统计的异步任务数量。"""

    pending: int = Field(default=0, description="待处理任务数")
    running: int = Field(default=0, description="运行中任务数")
    success: int = Field(default=0, description="成功任务数")
    failed: int = Field(default=0, description="失败任务数")
    cancelled: int = Field(default=0, description="已取消任务数")
    total: int = Field(default=0, description="任务总数")
