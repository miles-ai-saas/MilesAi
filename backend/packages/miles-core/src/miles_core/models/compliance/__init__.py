"""合规中立域：枚举/常量、匹配流水线，以及词库 ORM。

子模块：
- ``constants``：``SensitiveAction`` 与扫描场景 module 取值；
- ``pipeline``：敏感词子串匹配流水线（纯逻辑）；
- ``models``：词库/词条/绑定/拦截日志 ORM（``cmp_*`` 表）。

L1 侧直接引用本包（``miles_core.models.compliance.*``），租户域不再有
``tenant.compliance.{models,constants,services.pipeline}`` 转发壳。
"""
