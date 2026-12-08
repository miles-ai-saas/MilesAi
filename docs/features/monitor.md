# 监控与统计

**状态：** 已实现（导出类报表按需）  
**PRD 对照：** 模块9 监控与统计  
**架构：** [technical-design.md §4 monitor](../architecture/technical-design.md#4-分层与模块)

---

## 1. 背景与目标

租户 **监控** 页聚合资源用量、调用趋势、健康快照与 **HTTP Webhook 告警** 配置。非完整 APM；组件级 CPU/磁盘监控依赖外部运维。

### 1.1 交付范围

- 统计卡片：智能体/KB/流程/任务等 COUNT 聚合
- 趋势：近 N 日调用量（默认 7 天）
- 健康报告 + CSV 导出
- 告警配置：Webhook / 邮件；任务失败、健康降级、**本月 Token 阈值**；支持 test
- **模型用量**：`agt_model_usage_logs` 分模型报表
- **Agent SLA**：`agt_agent_chat_calls` 成功率、P50/P95 延迟、Token/次；按路由 / 智能体 / 按日
- **多模态处理量**：MonitorStats 图/音/视频计数
- **基础设施探测**：`GET /system/infra/status`（PG/Redis/MinIO 等 latency）
- **SMTP 邮件告警**：`email_notify_to` 配置
- 工作台概览：`GET /workbench/overview`（快捷入口统计）
- 前端：`/workbench/monitor`、`/workbench/dashboard`

### 1.2 明确不做 / 按需

- 进程级 CPU/磁盘 APM（依赖外部运维）
- PDF/Excel 专报表模板
- 短信告警
- Token 告警与 chat 硬阻断无关（阻断见 `assert_tokens_monthly`）

---

## 2. 数据来源

| 指标 | 来源 |
|------|------|
| 资源数量 | PG COUNT（agents、kb、flows…） |
| 调用趋势 | 审计/日志表聚合（实现见 MonitorService） |
| 任务统计 | `task_records`、`generative_jobs` |
| 健康检查 | API 侧探测 DB/Redis 等（简化） |

告警配置：`sys_configs` 键 `monitor.alert:{tenant_id}`（按租户隔离；旧全局键已由迁移 008 扩散并删除）。  
本月 Token 阈值：Beat 每小时 `check_tokens_monthly_threshold`；Redis 幂等 `quota:tokens_threshold_alert:{tenant}:{YYYY-MM}:{percent}`；Webhook `event=tokens_monthly_threshold`。

---

## 3. API

### 3.1 监控 `/api/v1/monitor`

权限：`monitor:read` · `monitor:write`

```
GET  /monitor/meta
GET  /monitor/stats
GET  /monitor/trends?days=7
GET  /monitor/model-usage?days=7
GET  /monitor/agent-sla?days=7&agent_id=<optional>
GET  /monitor/report
GET  /monitor/report/export     # CSV download
GET  /monitor/health
GET  /monitor/alerts
PUT  /monitor/alerts
POST /monitor/alerts/test
```

### 3.2 工作台概览 `/api/v1/workbench`

```
GET /workbench/overview         # 聚合 COUNT，减少多路列表请求
```

---

## 4. 前端

```
ui/workbench/app/workbench/monitor/page.tsx
ui/workbench/app/workbench/dashboard/page.tsx
```

---

## 5. 后端文件清单

```
backend/packages/miles-portal/src/miles_portal/tenant/monitor/
backend/packages/miles-portal/src/miles_portal/tenant/workbench/services/overview.py
```

---

## 6. 测试计划

1. stats 返回各模块 count 与 DB 一致
2. trends days=30 边界
3. export CSV Content-Disposition
4. alerts test → Webhook 收到 payload

---

## 7. 参考

- [system-management.md](./system-management.md) — sys_configs
- [task-center.md](./task-center.md) — 任务统计
