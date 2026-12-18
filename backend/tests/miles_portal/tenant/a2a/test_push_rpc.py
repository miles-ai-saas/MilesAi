"""A2A ``tasks/pushNotificationConfig/*`` RPC 分支测试（``a2a/services/push_rpc.py``）。

加固点：``_set`` 原先宽泛 ``except Exception`` 把 Redis 等基础设施异常也译成
``INVALID_PARAMS`` 并把异常原文回给对端；现仅业务校验异常映射，其它异常继续上抛，
由 ``handle_a2a_rpc`` 统一留痕并返回内部错误。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_portal.tenant.a2a.server import INVALID_PARAMS, TASK_NOT_FOUND
from miles_portal.tenant.a2a.services import push_rpc
from miles_portal.tenant.a2a.services.push_rpc import (
    _parse_task_id_for_push,
    _push_config_id,
    handle_push_notification_rpc,
)

CTX = SimpleNamespace(tenant_id=uuid4())
AGENT_ID = uuid4()
TASK_ID = uuid4()
DB = object()


def _error(env: dict) -> tuple[int, str]:
    return env["error"]["code"], env["error"]["message"]


# ── 参数解析辅助 ─────────────────────────────────────────────


def test_parse_task_id_invalid_uuid_raises_bad_request():
    with pytest.raises(BadRequestError, match="taskId 不是合法的任务 ID"):
        _parse_task_id_for_push({"taskId": "not-a-uuid"})


def test_push_config_id_variants():
    assert _push_config_id({}) is None
    assert _push_config_id({"pushNotificationConfigId": "  cfg-1  "}) == "cfg-1"
    with pytest.raises(BadRequestError, match="pushNotificationConfigId 无效"):
        _push_config_id({"pushNotificationConfigId": 123})
    with pytest.raises(BadRequestError, match="pushNotificationConfigId 无效"):
        _push_config_id({"pushNotificationConfigId": "   "})


# ── 任务归属前置校验 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_rpc_maps_invalid_task_id_to_invalid_params(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"taskId": "bad"},
    )

    assert _error(env) == (INVALID_PARAMS, "params.taskId 不是合法的任务 ID")


@pytest.mark.asyncio
async def test_rpc_maps_missing_task_to_task_not_found(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock(side_effect=NotFoundError("任务不存在")))

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"taskId": str(TASK_ID)},
    )

    assert _error(env) == (TASK_NOT_FOUND, "任务不存在")


@pytest.mark.asyncio
async def test_rpc_unknown_push_method(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/unknown",
        1,
        {"taskId": str(TASK_ID)},
    )

    assert _error(env)[0] == INVALID_PARAMS
    assert "未知 push 方法" in _error(env)[1]


# ── set ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_missing_config_dict(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/set",
        1,
        {"taskId": str(TASK_ID)},
    )

    assert _error(env) == (INVALID_PARAMS, "缺少 params.pushNotificationConfig")


@pytest.mark.asyncio
async def test_set_rejects_invalid_url(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(push_rpc, "set_config", AsyncMock())

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/set",
        1,
        {"taskId": str(TASK_ID), "pushNotificationConfig": {"url": "ftp://bad"}},
    )

    assert _error(env)[0] == INVALID_PARAMS
    push_rpc.set_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_maps_value_error_from_store_to_invalid_params(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(push_rpc, "set_config", AsyncMock(side_effect=ValueError("每任务最多 8 条推送配置")))

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/set",
        1,
        {
            "taskId": str(TASK_ID),
            "pushNotificationConfig": {"url": "https://peer.example/hook", "id": "c1"},
        },
    )

    assert _error(env) == (INVALID_PARAMS, "每任务最多 8 条推送配置")


@pytest.mark.asyncio
async def test_set_propagates_infrastructure_errors(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(push_rpc, "set_config", AsyncMock(side_effect=RuntimeError("redis down: 10.0.0.1")))

    with pytest.raises(RuntimeError, match="redis down"):
        await handle_push_notification_rpc(
            DB,
            CTX,
            AGENT_ID,
            "tasks/pushNotificationConfig/set",
            1,
            {
                "taskId": str(TASK_ID),
                "pushNotificationConfig": {"url": "https://peer.example/hook", "id": "c1"},
            },
        )


@pytest.mark.asyncio
async def test_set_success_returns_task_push_config(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(
        push_rpc,
        "set_config",
        AsyncMock(return_value={"id": "c1", "url": "https://peer.example/hook", "token": "t"}),
    )

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/set",
        1,
        {
            "taskId": str(TASK_ID),
            "pushNotificationConfig": {"url": "https://peer.example/hook", "id": "c1"},
        },
    )

    assert "error" not in env
    assert env["result"] == {
        "taskId": str(TASK_ID),
        "pushNotificationConfig": {
            "id": "c1",
            "url": "https://peer.example/hook",
            "token": "t",
        },
    }


# ── get ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_invalid_config_id_maps_to_invalid_params(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"id": str(TASK_ID), "pushNotificationConfigId": 5},
    )

    assert _error(env) == (INVALID_PARAMS, "params.pushNotificationConfigId 无效")


@pytest.mark.asyncio
async def test_get_with_config_id_not_found(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(push_rpc, "get_config", AsyncMock(return_value=None))

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"id": str(TASK_ID), "pushNotificationConfigId": "missing"},
    )

    assert _error(env) == (TASK_NOT_FOUND, "推送配置不存在")


@pytest.mark.asyncio
async def test_get_without_id_empty_or_multiple_configs(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(push_rpc, "get_config", AsyncMock(return_value=None))

    monkeypatch.setattr(push_rpc, "list_configs", AsyncMock(return_value=[]))
    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"id": str(TASK_ID)},
    )
    assert _error(env) == (TASK_NOT_FOUND, "推送配置不存在")

    monkeypatch.setattr(
        push_rpc,
        "list_configs",
        AsyncMock(return_value=[{"id": "a"}, {"id": "b"}]),
    )
    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"id": str(TASK_ID)},
    )
    assert _error(env) == (INVALID_PARAMS, "存在多条推送配置，请提供 pushNotificationConfigId")


@pytest.mark.asyncio
async def test_get_success(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(
        push_rpc,
        "get_config",
        AsyncMock(return_value={"id": "c1", "url": "https://peer.example/hook"}),
    )

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/get",
        1,
        {"id": str(TASK_ID)},
    )

    assert env["result"]["pushNotificationConfig"]["id"] == "c1"


# ── list / delete ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_returns_all_configs(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    monkeypatch.setattr(
        push_rpc,
        "list_configs",
        AsyncMock(return_value=[{"id": "c1", "url": "https://a/hook"}, {"id": "c2", "url": "https://b/hook"}]),
    )

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/list",
        1,
        {"id": str(TASK_ID)},
    )

    assert [c["pushNotificationConfig"]["id"] for c in env["result"]] == ["c1", "c2"]


@pytest.mark.asyncio
async def test_delete_variants(monkeypatch):
    monkeypatch.setattr(push_rpc, "load_owned_agent_task", AsyncMock())
    delete_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(push_rpc, "delete_config", delete_mock)

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/delete",
        1,
        {"id": str(TASK_ID), "pushNotificationConfigId": 7},
    )
    assert _error(env) == (INVALID_PARAMS, "params.pushNotificationConfigId 无效")

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/delete",
        1,
        {"id": str(TASK_ID)},
    )
    assert _error(env) == (INVALID_PARAMS, "缺少 params.pushNotificationConfigId")

    env = await handle_push_notification_rpc(
        DB,
        CTX,
        AGENT_ID,
        "tasks/pushNotificationConfig/delete",
        1,
        {"id": str(TASK_ID), "pushNotificationConfigId": "c1"},
    )
    assert "error" not in env and env["result"] is None
    delete_mock.assert_awaited_once_with(tenant_id=CTX.tenant_id, task_id=TASK_ID, config_id="c1")
