"""守 ``docker-compose`` 的几条「静默失效」不变式。

这几类问题都不会让 `compose up` 报错，只是行为和你以为的不一样：

1. **服务被 profile 关在门外**：``api`` 曾整段带 ``profiles: [dev]``，于是
   ``docker compose up -d``（README 里写的启动命令）根本不启动 API —— ``ps`` 里
   少了它也不会报错。dev 用的挂载/热重载应走覆盖层 ``docker-compose.dev.yml``。
2. **worker 并发与内存**：并发默认值会成倍放大数据库连接数；缺
   ``--max-tasks-per-child`` 时长跑进程的内存只增不减，最后被 OOM kill。
3. **日志无上限**：compose 默认 ``json-file`` 不轮转，长期运行把宿主机磁盘写满，
   而这种故障通常在磁盘满了才被发现。

只做静态 YAML 断言，不依赖 docker CLI —— CI 里没有 docker daemon 也能跑。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = _ROOT / "docker-compose.yml"
_DEV = _ROOT / "docker-compose.dev.yml"
_INFRA = _ROOT / "docker-compose.infra.yml"

_EXPECTED_SERVICES = {"api", "worker", "beat", "mcp-runner"}


def _load(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"缺少 {path.name}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} 不是合法的 compose 映射"
    return data


def _services(path: Path) -> dict[str, Any]:
    services = _load(path).get("services") or {}
    assert isinstance(services, dict) and services, f"{path.name} 没有 services"
    return services


def _command_list(service: dict[str, Any]) -> list[str]:
    command = service.get("command")
    if command is None:
        return []
    if isinstance(command, str):
        return command.split()
    assert isinstance(command, list), f"command 形态不支持：{command!r}"
    return [str(part) for part in command]


def test_app_stack_covers_every_service() -> None:
    missing = sorted(_EXPECTED_SERVICES - set(_services(_COMPOSE)))
    assert not missing, f"docker-compose.yml 缺少服务：{missing}"


def test_no_base_service_is_hidden_behind_a_profile() -> None:
    """基础 compose 里的服务必须默认启动。

    ``profiles`` 的正确用法是「可选组件」（如 weaviate）；把它加在 api 上等于
    README 的启动命令永远起不全栈，而 ``compose up`` 不会为此报错。
    """
    hidden = sorted(name for name, svc in _services(_COMPOSE).items() if svc.get("profiles"))
    assert not hidden, f"以下服务在基础 compose 里带了 profiles，默认 `docker compose up` 不会启动它们（可选组件请只留在 infra 或 dev 覆盖层）：{hidden}"


def test_dev_override_mounts_backend_and_reloads() -> None:
    """dev 覆盖层要真的能热重载：既挂代码，也开 ``--reload``。

    只挂卷不传 ``--reload`` 是历史坑：容器读的是挂载代码，但 uvicorn 不会重载，
    改完文件没反应，看起来像「热重载坏了」。
    """
    api = _services(_DEV).get("api")
    assert api, "docker-compose.dev.yml 必须覆盖 api"
    assert "--reload" in _command_list(api), "dev 覆盖层的 api 必须带 uvicorn --reload"
    mounts = api.get("volumes") or []
    assert any("./backend" in str(mount) for mount in mounts), "dev 覆盖层必须挂载 ./backend"


def test_dev_override_does_not_drop_api_from_default_stack() -> None:
    """覆盖层不得把 api 重新塞回 profile（否则 `make up` 又起不来 API）。"""
    api = _services(_DEV).get("api") or {}
    assert not api.get("profiles"), "docker-compose.dev.yml 不应给 api 加 profiles"


def test_worker_bounds_concurrency_and_task_recycling() -> None:
    """worker 必须显式约束并发与单进程任务数。"""
    worker = _services(_COMPOSE)["worker"]
    parts = _command_list(worker)
    assert "-c" in parts or any(part.startswith("--concurrency") for part in parts), "worker 缺少并发上限（-c）"
    assert any(part.startswith("--max-tasks-per-child") for part in parts), "worker 缺少 --max-tasks-per-child（长跑内存只增不减）"
    assert worker.get("stop_grace_period"), "worker 缺少 stop_grace_period，长任务会被 SIGKILL 硬中断"


def test_services_rotate_logs() -> None:
    """每个长跑服务都要配日志上限，否则 json-file 会写满宿主机磁盘。"""
    offenders: list[str] = []
    for name, svc in _services(_COMPOSE).items():
        options = ((svc.get("logging") or {}).get("options")) or {}
        if not options.get("max-size") or not options.get("max-file"):
            offenders.append(name)
    assert not offenders, f"以下服务未配置日志轮转（logging.options.max-size / max-file）：{offenders}"


def test_infra_vector_stores_are_opt_in_profiles() -> None:
    """两个向量库都很吃内存，必须二选一，不能默认全起。"""
    services = _services(_INFRA)
    for name in ("milvus", "weaviate"):
        assert services.get(name), f"{_INFRA.name} 缺少 {name} 服务"
        assert services[name].get("profiles"), f"{name} 需要用 profiles 限定，避免与另一个向量库同时启动"
