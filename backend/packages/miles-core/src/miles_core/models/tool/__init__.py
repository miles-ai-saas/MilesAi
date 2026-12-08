"""工具中立域：参数 schema 规范与工具/metadata ORM。

子模块：
- ``parameters``：参数校验与动态 Pydantic 模型（纯函数，无表）；
- ``models``：``tool_tools`` / ``tool_invocation_logs`` 工具注册表与调用审计。

L1 与 L3 都直接引用本包（``miles_core.models.tool.parameters`` / ``.models``），
租户域不再有 ``tenant.tools.{parameters,models}`` 转发壳。
"""
