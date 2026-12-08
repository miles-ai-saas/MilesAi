"""chat_io DTO 同对象契约：``miles_common`` 真源 ↔ portal 声明层 re-export。

防未来有人在 portal 侧另起炉灶复制 DTO 定义导致双身份漂移（同字段不同类）。
``miles_core.models.agent.chat_io`` 兼容壳已删除，全仓只有 ``miles_common`` 一处定义。
"""

from miles_common.schemas import chat_io as common_chat_io
from miles_common.schemas.chat_io import (
    ChatArtifact,
    ChatMediaIn,
    ChatRequest,
    ChatResponse,
    PendingToolCall,
)
from miles_portal.tenant.agents.schemas import agent as schemas_agent


def test_portal_reexports_the_common_dtos():
    assert schemas_agent.ChatRequest is ChatRequest
    assert schemas_agent.ChatResponse is ChatResponse
    assert schemas_agent.ChatArtifact is ChatArtifact
    assert schemas_agent.ChatMediaIn is ChatMediaIn
    assert schemas_agent.PendingToolCall is PendingToolCall
    assert ChatRequest is common_chat_io.ChatRequest
