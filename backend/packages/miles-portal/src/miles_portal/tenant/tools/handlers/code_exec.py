"""内置 code_execution 工具：Runner 沙箱执行 Python 代码片段。

将用户输入的 Python 代码包装为 ``run(params)`` 函数，
通过 ``miles_exec.sandbox.script_exec.run_python_script`` 在隔离子进程中执行。
限制：30s 超时、256MB 内存、8000 字符 stdout 截断。
"""

from miles_common.exceptions import BadRequestError
from miles_core.logging import get_logger
from miles_exec.sandbox.script_exec import run_python_script

logger = get_logger(__name__)

DEFAULT_TIMEOUT_SEC = 30
DEFAULT_MAX_MEMORY_MB = 256
#: 沙箱硬上限（与 Runner 侧限制一致，避免传 0 / 负数 / 超大值）。
MAX_TIMEOUT_SEC = 120
MAX_MEMORY_MB = 512
MIN_TIMEOUT_SEC = 1
MIN_MEMORY_MB = 64
MAX_STDOUT_CHARS = 8000
MAX_STDERR_CHARS = 2000


async def execute_code(
    code: str,
    *,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    max_memory_mb: int = DEFAULT_MAX_MEMORY_MB,
) -> dict:
    """在 Runner 沙箱中执行 Python 代码片段，返回 stdout 与退出码。"""
    if not code or not code.strip():
        raise BadRequestError("code_execution 需要 code 参数")

    timeout = min(max(int(timeout_sec), MIN_TIMEOUT_SEC), MAX_TIMEOUT_SEC)
    memory = min(max(int(max_memory_mb), MIN_MEMORY_MB), MAX_MEMORY_MB)
    wrapper = f"""
def run(params):
{chr(10).join("    " + line for line in code.strip().splitlines())}
"""
    try:
        result = await run_python_script(
            wrapper,
            params={},
            max_runtime_sec=timeout,
            max_memory_mb=memory,
        )
    except TimeoutError:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"执行超时（{timeout}s）",
        }
    except Exception as exc:
        # 沙箱不可用、镜像缺失等内部故障会把 Runner 地址/路径写进异常原文，
        # 工具输出会被回填进对话（模型可见、可复述），故只留可读结论。
        logger.warning("code_execution 沙箱执行失败", exc_info=True)
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"沙箱执行失败：{type(exc).__name__}",
        }

    return {
        "exit_code": result.exit_code,
        "stdout": (result.stdout or "")[:MAX_STDOUT_CHARS],
        "stderr": (result.stderr or "")[:MAX_STDERR_CHARS],
    }
