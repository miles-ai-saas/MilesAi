# 后端分层与代码规范

> 状态：**规范已定稿**（现行）  
> 关联：[technical-design.md](./technical-design.md)、[guides/knowledge-base.md](../guides/knowledge-base.md)、[guides/ai-stack.md](../guides/ai-stack.md)

本文定义 MilesAI 后端 **包职责、依赖方向、命名约定**。RAG 入库：**LangChain Document** + **pypdf / Docling（可选）** + **图/音 multimodal（可选）**；**不包含** RAG-Anything / MinerU / 知识图谱旁路。

---

## 1. 目标

1. **RAG 能力**集中在 `miles_ai.rag`（Parse → Chunk → Index → Retrieve → Generate）。
2. **`infra/`** 只对接外部系统原语（DB、S3、向量库客户端）。
3. **`miles_integrations/`**（L3 包 `miles-integrations`）只封装 LangChain / LangGraph / LiteLLM / DeepAgents。
4. **`tenant/`** 承载 AI 平台与组织设置 API，为 L0/L1，挂载 `/api/v1`。
5. 依赖单向：**L0 → L1 → L2 → L3 → L4**，禁止反向。

---

## 2. 分层模型

```mermaid
flowchart TB
    subgraph L0["L0 API — tenant/*/views"]
        API[HTTP / 鉴权 / DTO]
    end

    subgraph L1["L1 用例 — tenant/*/services"]
        UC[KB 状态机 / 配额 / Agent 编排]
    end

    subgraph L2["L2 RAG — miles_ai/rag/"]
        P[parse]
        C[chunk]
        I[index]
        R[retrieve]
        G[generate]
        P --> C --> I
        R --> G
    end

    subgraph L3["L3 集成 — miles_integrations/"]
        LC[langchain]
        LG[langgraph]
        LLM[litellm]
    end

    subgraph L4["L4 基础设施 — miles_core/infra/"]
        DB[(db)]
        OSS[(storage)]
        VS[(vector_store 客户端)]
    end

    API --> UC
    UC --> L2
    L2 --> L3
    L2 --> L4
    L3 --> L4
    UC -.->|禁止| L4
```

### 2.1 各层职责

| 层 | 路径 | 做什么 | 不做什么 |
|----|------|--------|----------|
| **L0** | `miles_portal/tenant/*/views`、`schemas` | 路由、校验、响应 | 解析 PDF、拼向量 Filter |
| **L1** | `miles_portal/tenant/*/services` | 事务、软删、配额、调 `rag`、业务状态机 | 直接 `PyPDFLoader` |
| **L2** | `miles_ai/rag/` | 文档解析、分片、向量索引门面、检索策略、RAG prompt/answer | FastAPI、HTTP |
| **L3** | `miles_integrations/`（包 `miles-integrations`） | LC Loader/Splitter 封装、LangGraph checkpointer、LiteLLM | `tenant_id` 业务规则 |
| **L4** | `miles_core/infra/` | 连接池、S3 put/get、向量库 upsert/search/delete | `hybrid_alpha`、RRF、KB 状态机 |

### 2.2 依赖规则（强制）

```
L0 → L1 → L2 → L3 → L4
```

| 禁止 | 说明 |
|------|------|
| `infra` → `tenant` / `rag` | 基础设施不得了解业务 |
| `miles_integrations` → `tenant` | 集成层通过 L2 传入参数，不 import 用例 |
| `rag` → `tenant` | RAG 层可 import `models`、可用 `AsyncSession` 做 PG 关键词检索，但 **不** import `tenant.kb.services.kb` |

**允许**：`rag` → `models`、`core`、`infra`、`miles_integrations`（L3 技术封装，经包级 layers：`miles_ai` → `miles_integrations` → `miles_core`）。

### 2.3 运营后台（`admin/`）访问租户域

`admin/`（L0/L1，`/api/admin/v1`）为平台运营面：审核租户内容、管理租户与配额时须读取租户域数据。允许 `admin → tenant` **单向**访问，但只能走下列合规形态：

| 形态 | 合规目标 | 现网 |
|------|----------|------|
| 读共享 ORM | ORM 定义一律在 `miles_core.models.<域>`（`miles_portal/tenant/*/models.py` 只是 re-export shim），admin 经共享模型读取 | `mkt_*` → `miles_core.models.marketplace` |
| 复用纯函数 | 下沉 `common/` | `slugify` → `miles_common.slug`、`validate_api_key` → `miles_common.api_key` |
| 复用 Repository | 允许复用管理**同域数据**的租户 Repository（运营即该数据管理面） | `tenant.system.repositories.tenant.TenantRepository` |

**禁止**：

- admin import 租户域 **service 业务用例**（事务 / 状态机 / 编排入口）
- `tenant/` 反向依赖 `admin/`

> 新增 admin 读取统一先评估上移共享层（`miles_core.models.<域>` / `miles_common`），勿加深层 import。当前 admin 对 tenant 的引用仅剩 `TenantRepository`（上表合规形态）；共享 DTO 位于中立域（`miles_common.schemas.tag` / `miles_core.models.marketplace.dto`）。

### 2.3.1 租户域结构（`tenant/`）

`tenant/` 是一个**扁平**命名空间：24 个域目录 + `router.py`。每个域自持 `views/`（L0）、
`services/`（L1）、`repositories/`、`schemas/`、`meta.py`；ORM 已全部上移 `miles_core.models`
（见 §2.3 与 `tests/test_orm_placement.py`）。

**不做 `domain/` + `staff/` 两级拆分**的决定：判据（「只服务员工面 → staff」）在本仓没有
落点 —— 这里没有第二个消费面（对外面 `/api/v1/open/*` 只经 `miles_openapi` 暴露，
不直接装配租户视图），拆完两级仍会得到「24 个域全在一侧」的同构结果，只多一层路径。
代价（`parents[N]` 硬编码路径推导、~450 个文件的机械改动）却是真实的。

改为**冻结现有不变式**，任何一条被打破都直接失败（`make test-backend` 内）：

| 不变式 | 守卫 |
|--------|------|
| 顶层只允许 24 个登记域 + `router.py` | `test_domain_layer_boundary.py` |
| 域目录必须是真包（缺 `__init__.py` 会让 import-linter 静默失覆盖） | 同上 |
| 有 `views/` 就必须被 `tenant/router.py` 装配（否则端点是死代码） | 同上 |
| 每个域至少一处镜像测试 | 同上 |
| 域间 50 条边与 7 节点环冻结，新增边须显式评审 | `test_tenant_domain_coupling.py` |
| `views` 不得直连 `repositories`（L0 只经 L1） | 同上 |

基线从 81 收窄到 50，分三轮，全部是**假耦合或横切关注点**（改动前无一条对应 B 域的业务规则）。

第一轮 81 → 72，9 条纯删 import：5 条是 ORM 经租户域 re-export 壳绕行、1 条只为拿
`slugify`（本就在 `miles_common.slug`）、1 条只为复用 `TaskSummary` 这个纯 DTO（已下沉
`miles_common.schemas.task`）、2 条是为了「算租户存储用量」而被误放在 `kb` 的口径
（已下沉 `miles_core.storage_quota`）。

第二轮 72 → 56，16 条是**把横切能力从业务域搬到中立层**：

- `{a2a, auth, system} → audit_log`（3 条）：审计写入是留痕，与审计查询页无关 →
  `miles_core.audit`；审计域只留分页与筛选字典。
- `{generative, kb, media_assets} → tasks`（3 条）：投递 Celery 后记一条 PENDING 是
  dispatch 的配套动作 → `miles_core.jobs.task_record`；任务域只留列表/重试/取消/纠偏。
- `{agents, prompts, skills, tools} → categories`（4 条）：分类是平台级字典，资源域只需
  「校验归属」与「ID → 名称」→ `miles_core.category_dict`；分类域只留管理侧。
- `{agents, flows, marketplace, prompts, skills, tools} → tags`（6 条）：六个资源域用的
  全是关联表操作（替换/清空绑定、批量取标签、按标签过滤）→ `miles_core.tag_bindings`；
  标签域只留标签库 CRUD。

这 16 条改完调用形态变了但行为不变（写入仍不 commit、由调用方会话收尾）。

第三轮 56 → 50，6 条是**读原语被误当作域业务**（入边最多的附件域首当其冲）：

- `{agents, flows} → attachments`（2 条）：`build_flow_media_reader` 只做「开短会话 +
  读字节」，契约 `AttachmentBytes` 本就在 `miles_core.models.media.reader` →
  `miles_core.media_reader`；
- `{compliance, generative, tools, media_assets} → attachments`（4 条）：分别是读图、
  读字节、列附件、取附件 DTO 与仓储。前三个是对象存储读原语 → `miles_core.attachments`；
  `AttachmentOut` / `AttachmentUploadMeta` 是纯 DTO → `miles_common.schemas.attachment`；
  `AttachmentRepository` 本来就是空壳（只有 `BaseRepository` 通用方法），直接用
  `BaseRepository(db, Attachment)` 即可。
- 顺带把 `is_image_file` 从 `miles_ai.rag.parse.media` 下沉 `miles_common.media_kind`：
  core 读图片字节要用它，而按分层契约 core 不能依赖 ai。

`a2a → attachments` 这条**保留**：入站消息里的文件必须由附件域创建（配额校验 + OSS 写 +
存储计量），是正当的服务复用而非假耦合。

剩下的 50 条才真正表示「A 调了 B 的业务行为」，其中 7 节点环需要插件化注册或共享服务
编排才能拆，属独立设计决策。

若将来真出现第二个消费面（需要「哪些域可以被消费者调用」的判据），再按
`domain/` + 面级视图发布的方式拆分；届时先补上面三条守卫的反向断言，再分批搬迁，
不要一次性移动目录。

### 2.4 包边界（uv workspace）

自 2026-09-11 的 uv workspace 重构起，后端由单包 `app/` 拆为 `backend/packages/` 下的 workspace 包；2026-09-22 拆出第 **11** 包 `miles-integrations`（L3）。源码位于 `backend/packages/<pkg>/src/<module>/`，旧单包目录 `backend/app`、`backend/cli.py`、`backend/scripts/` 均已不存在。

| 包 | 职责 | 层位 |
|----|------|------|
| `miles_common` | 跨模块公共能力：响应 / 异常 / 通用 schema、`idgen`、`redis_keys`、`cron`、`slug` | 最底层 |
| `miles_exec` | 沙箱与 MCP 协议内核（`mcp.spec/constants/rpc`、`sandbox.session/script_exec`） | 叶子 |
| `miles_core` | L4 基础设施 + 核心 ORM + 配置 / 安全 / 租户上下文 + `web/`（通用 Web 管道）+ `risk/` + `jobs/` | L4 |
| `miles_integrations` | L3 适配：LangChain / LangGraph（checkpointer）/ LiteLLM / DeepAgents / embeddings / generative / rerank / chat | L3 |
| `miles_ai` | L2 RAG（含 `rag/graph/` Agent RAG 图引擎）+ L2 `flow_runtime`（含 `compiler/` 画布 LangGraph 编译器） | L2 |
| `miles_portal` | L0/L1 租户域（`tenant/`）+ `deletion/` + `marketplace/` + 域 API 注册 | L0/L1 |
| `miles_admin` | L0/L1 运营域（`admin/`）+ 域 API 注册 | L0/L1 |
| `miles_openapi` | 对外开放面 `/api/v1/open/*` 的视图与鉴权依赖 | L0 |
| `miles_server` | 装配根：`create_app`、`main`、`cli`、`scripts/`（**零域端点**） | 装配 |
| `miles_worker` | Celery app 与任务 | 装配 |
| `miles_runner` | MCP / 脚本沙箱独立 HTTP 服务（自带 settings） | 装配 |

**依赖 DAG（严格单向）**：

```mermaid
flowchart LR
    common[miles_common]
    exec[miles_exec]
    core[miles_core]
    ai[miles_ai]
    integrations[miles_integrations]
    portal[miles_portal]
    admin[miles_admin]
    openapi[miles_openapi]
    server[miles_server]
    worker[miles_worker]
    runner[miles_runner]

    exec --> common
    core --> common
    ai --> integrations
    ai --> core
    integrations --> core
    portal --> ai
    admin --> portal
    openapi --> portal
    server --> openapi
    server --> admin
    worker --> portal
    runner --> exec
```

**硬判据（CI 契约，违反即失败）**：

| # | 判据 |
|---|------|
| 1 | `miles_ai` 不得 import `miles_portal` |
| 2 | `miles_openapi` 不得 import `miles_admin` |
| 3 | `miles_portal` 不得 import `miles_admin` |
| 4 | `miles_runner` 只依赖 `miles_exec` / `miles_common`（不得 import `miles_core` / `miles_ai` / `miles_portal` / `miles_admin` / `miles_openapi`） |
| 5 | `miles_core` 不得 import `miles_ai` |
| 6 | API 声明层（`views` / `schemas`）不得 import ORM 模型模块 |

公开 API 使用的枚举在声明层自持（与 ORM `StrEnum` 值通过 `test_api_enum_parity` 对齐）；改 ORM 枚举不会无声改 OpenAPI。契约名：`api-layer-no-orm`。

**包内分层（`miles_ai`）**：`flow_runtime → rag` 单向，由 `.importlinter` 的 `ai-internal-layers` 契约强制；`rag` 不得 import `flow_runtime`。L3 已拆为独立包 `miles_integrations`，跨包方向 `miles_ai → miles_integrations → miles_core` 由包级 `layers` 契约强制。

**强制机制**：上述 DAG 与硬判据由 `backend/.importlinter` 固化为 8 条契约（2 条 `layers`——包级 `layers` + 包内 `ai-internal-layers`——+ 6 条 `forbidden`），在 CI 与本地经 `make layers-check`（即 `import-linter`）执行；`make check` 已包含该步。

**AST 静态守卫（import-linter 覆盖不到的边界）**：部分判据无法用 import 图表达，改用 AST 扫描源码，与 `import-linter` 并列在 `make test-backend` 中执行：

| 守卫 | 判据 |
|------|------|
| `tests/test_l3_neutral_imports.py` | `miles_ai` 不得 import `miles_portal`；`miles_server` 不得含 `views/`、不得自建 `APIRouter(` |
| `tests/test_no_blocking_calls_in_async.py` | `async def` 内不得直调同步阻塞调用（同步对象存储方法 / 同步解析器 / `subprocess` 等），须经 `asyncio.to_thread` 离线 |
| `tests/test_no_silent_broad_except.py` | 宽泛 `except`（bare / `Exception` / `BaseException`）不得静默（`pass` / `continue` / `break` 同判）；若打了日志却不重抛则须带 `exc_info`；窄类型允许静默，但须在体内注明 `# 静默可接受：<理由>`；`contextlib.suppress(<宽泛异常>)` 是同一判据（语法糖） |
| `tests/test_no_unreferenced_modules.py` | 包内不得出现零引用模块（生产侧无 import、亦非按名加载）；入口点与有意未接线者走显式白名单 |
| `tests/test_api_enum_parity.py` | API 侧枚举声明与 ORM 侧逐字节一致；API 层枚举 import 只可来自白名单模块 |
| `tests/test_orm_registry_completeness.py` | 全仓 ORM 表（按 `__tablename__` / `Table(...)` 扫描）均可经 `load_all_models()` 登记到达 |
| `tests/test_orm_placement.py` | ORM 定义只在 `miles_core.models` / `miles_admin.models`；`miles_portal` 内出现 `__tablename__` / `Table(...)` / `class X(Base)` 即失败；`registry` 不得登记 portal 模块 |
| `tests/test_index_migration_guard.py` | 新增 `Index(...)` 必须有对应增量迁移，历史 revision 不得被改写（否则存量库静默缺索引） |
| `tests/test_ci_gate_parity.py` | `.github/workflows/lint.yml` 与 `make check` 步骤一一对应，本地与 CI 判定一致 |
| `tests/test_importlinter_scope.py` | 声明层目录必须是真包且被 `api-layer-no-orm` 覆盖，契约里不得留死 glob |
| `tests/test_compose_contract.py` | 基础 compose 不得把服务藏在 profile 后面（`api` 曾因此默认不启动）；worker 必须有并发上限与 `--max-tasks-per-child`；服务日志必须轮转 |
| `tests/test_tenant_domain_coupling.py` | `tenant/` 的 81 条域间边与 7 节点环已冻结（包内边 import-linter 看不见）；新增边或环变更即失败；`views` 不得直连 `repositories` |
| `tests/test_domain_layer_boundary.py` | `tenant/` 顶层只允许登记过的域目录 + `router.py`；域必须是真包；有 `views/` 必须接线；每个域必须有镜像测试 |
| `tests/test_api_namespace.py` | 每条路由必须落在声明过的面内；运营面须过 `get_platform_admin`、开放面须过 `require_agent_api_key`、租户面须可追溯到登录态；匿名端点须显式登记；method+path 不得重复、operationId 不得重复 |

**失败堆栈只打一次（边界原则）**：同一次失败只在**最外层边界**打印一份堆栈。Celery 任务的失败由 Celery 自己记录（`Task %(name)s[%(id)s] raised unexpected: %(exc)s` 且带 `exc_info`，见 `celery/app/trace.py` 的 `log_policy_unexpected`），HTTP 请求的未捕获异常由 uvicorn/Starlette 记录；因此 worker 任务链上各层、以及会被重抛的内层 handler 只记「可 grep 的上下文」（task 名、`job_id`、`agent_id`、原因一句话），**不重复打堆栈**——内层既打堆栈又重抛会让同一次失败产出多份相同堆栈，反而拖慢定位（生图/生视频任务曾一路三份：`job_execution` → `_run_generative_task` → Celery）。

例外是内层日志承载了边界拿不到的信息：`web/middlewares/access_log.py` 能附 `method/path/trace_id`（uvicorn 的日志没有 trace_id），hook 执行器 `hooks/services/executor/http.py` 的 `return` 分支（AFTER_* 触发）没有上游边界承接，两者保留堆栈。

对照的守卫是 `tests/test_no_silent_broad_except.py` 第三档：宽泛 `except` 若**打了日志却不重抛**，该日志必须带 `exc_info`（没有边界替你打，就得自己打）。

**物理布局（`packages/<dist>/src/<module>/`）**：`packages/` 与 `src/` 两层**仅为物理组织，不进 `sys.path`**——映射由各包 wheel 的 `packages = ["src/miles_*"]` 决定，因此代码里的模块路径始终是 `miles_core.…` 这类形式，**与物理层数无关**；分层契约的 `root_packages` 同样只写模块名。`src/` 采用 PyPA 推荐的 src layout，用于阻止 cwd 影子导入、确保测试跑的是**已安装**的包（而非裸源码）。

故文件路径偏长（最深如 `packages/miles-portal/src/miles_portal/tenant/marketplace/services/marketplace/upgrade.py`）属纯外观代价，**不要为缩短路径而合并层级**：`parents[N]` 已在 `miles_server/apps/migrate.py`、`miles_portal/tenant/skills/storage.py`、`miles_core/config.py` 中按此深度硬编码，改深度会静默改错这些路径推导。定位某模块的实际文件用：

```bash
python -c "import miles_core; print(miles_core.__file__)"
```

### 2.5 API 层归属

「API 入口」拆成三件事，各有明确归属：

| 层次 | 内容 | 归属 |
|------|------|------|
| ① 域自持 API 层 | 路由、views、域 DTO（schemas）、域依赖与中间件 | `miles_portal.registration.register_portal(app)`（`/api/v1`）、`miles_admin.registration.register_admin(app)`（`/api/admin/v1`）、`miles_openapi.registration.register_open(app)`（`/api/v1/open/*`） |
| ② 通用 Web 管道 | 统一异常信封（`exception_handlers`）、trace / access_log / 风控中间件（`register_http_middlewares`） | `miles_core.web` |
| ③ 装配根 | ASGI `app` 对象、CORS、lifespan、路由 include 顺序、uvicorn 目标、CLI | `miles_server.apps.application.create_app`（仅组合 + CORS + lifespan，**不放 views**） |

**对外路径契约不变**：`/api/v1`（租户）、`/api/admin/v1`（运营）、`/api/v1/open/*`（开放面）；拆分包与调整 API 层归属**不改变**任何 URL。

---

## 3. 目标目录结构

```text
backend/packages/
├── miles-common/src/miles_common/       # 跨模块公共能力（响应/异常/schema、idgen、redis_keys）
├── miles-exec/src/miles_exec/           # 沙箱 + MCP 协议内核
├── miles-core/src/miles_core/           # L4
│   ├── infra/                           # db / redis / storage / vector_store
│   ├── models/                          # 核心 ORM（按域分子包）
│   ├── web/                             # 通用 Web 管道（异常处理、中间件）
│   ├── risk/  jobs/  utils/
│
├── miles-ai/src/miles_ai/               # L2
│   ├── rag/                             # parse / chunk / index / retrieve / generate / load / pipeline
│   │   └── graph/                       # Agent RAG LangGraph 引擎（rag_qa / runner / grading / compiled）
│   └── flow_runtime/                    # 流程节点 + compiler/（画布 LangGraph 编译器）+ graph_runner
│
├── miles-integrations/src/miles_integrations/  # L3
│   └── langchain / langgraph(checkpointer) / litellm / deepagents / generative / embeddings / rerank / chat
│
├── miles-portal/src/miles_portal/       # L0/L1：tenant/ + deletion/ + marketplace/ + register_portal
├── miles-admin/src/miles_admin/         # L0/L1：admin/ + register_admin
├── miles-openapi/src/miles_openapi/     # /api/v1/open/* + register_open
├── miles-server/src/miles_server/       # 装配根：apps/application.py、main.py、cli.py、scripts/
├── miles-worker/src/miles_worker/       # Celery app + tasks/
└── miles-runner/src/miles_runner/       # 沙箱 HTTP 服务（自带 settings）
```

> 目录树只列关键子路径；完整职责与依赖见 §2.4。

### 3.1 `miles_ai.rag` 子模块

| 子包 | 职责 | 要点 |
|------|------|------|
| `rag.parse` | `load_documents_from_bytes`（`loaders.py`） | `backends/pypdf`、`backends/docling`；`image_parser` / `audio_parser` |
| `rag.chunk` | `chunk_documents`、`split_text` | Docling→MarkdownHeader+Recursive；pypdf 按页；`TextChunk.page_no` |
| `rag.index` | `upsert_chunk_vector`、`search_vectors` | 门面；业务代码直引 `miles_ai.rag.index.gateway` |
| `rag.retrieve` | `search_kb_chunks`、`multi_kb`、RRF | vector / hybrid；PG 关键词回退 |
| `rag.generate` | `format_hits_context`、`generate_rag_answer` | Agent / 流程 RAG 上下文 |
| `rag.pipeline` | `run_ingest_pipeline` | L1 `tenant.kb.ingest` 调用 |
| `rag.load` | `load_knowledge_bases_for_tenant` | 解耦 `tenant.kb` 加载逻辑 |

`rag.graph` 子包职责见 specs/2026-09-22-miles-ai-internal-layering-design.md。

### 3.2 `infra/vector_store/` 瘦身目标

**保留**：

- `base.py`：`VectorStore` Protocol、`ChunkVectorRecord`（存储 DTO，带 tenant/kb/chunk 主键）
- `weaviate.py` / `milvus.py` / `pgvector.py`：后端适配
- `langchain_base.py`、`precomputed.py`：LC 向量库桥接；Document 映射在 `miles_core.infra.vector_store.documents`
- `get_vector_store()` 工厂

**已迁出到 `rag/`**：

- `upsert_chunk_vector` / `search_vectors` → `rag.index.gateway`（勿从 `infra.vector_store` 导入）
- `hybrid.rrf_fuse` → `rag.retrieve.hybrid`

**不放入 infra**：

- 混合检索策略（alpha、RRF 与 PG 关键词融合）
- Prompt 拼装、Agent RAG 图

---

## 4. RAG 流水线（与代码对应）

### 4.1 离线入库

```
OSS bytes
  → rag.parse.load_documents_from_bytes（pypdf | docling | text | image | audio）
  → rag.chunk.chunk_documents(kb.chunk_size, kb.chunk_overlap)
  → miles_integrations：embed_texts_for_kb（KB 绑定向量模型）
  → rag.index.upsert_chunk_vector（含 page_no）
  → PG: kb_document_chunks + kb_vector_refs
```

入口：`tenant.kb.services.ingest.run_ingest`（L1 状态机 + Celery）。

### 4.2 在线检索 / 生成

```
query
  → embed_query_for_kb（miles_integrations）
  → rag.retrieve.search_kb_chunks
  →（可选）rag.generate.build_rag_user_prompt
  → miles_integrations：ainvoke_chat / LangGraph rag_qa（图定义在 `miles_ai.rag.graph`）
```

入口：`KbService.search`（L1）、`AgentService.chat`、`flow_runtime.rag_nodes`。

### 4.3 Parse / Chunk（当前能力）

| 能力 | 落点 | 依赖 |
|------|------|------|
| TXT/MD | `loaders` + `text_parser` | 内置 |
| PDF | `backends/pypdf`（默认） | `langchain-community` PyPDFLoader |
| PDF/Office 版式 | `backends/docling` | docling（随 miles-ai）+ `PARSE_PDF_BACKEND=docling` |
| 图片 / 音频 | `image_parser` / `audio_parser` | 入库已接入；OCR/ASR 另需系统 `tesseract-ocr` / `ffmpeg` |
| 分片 + 页码 | `chunk_documents`、`page_no` | Docling Markdown 标题切分 + pypdf 按页 |

**上传白名单**（L1）：见 [knowledge-base.md](../guides/knowledge-base.md) §6.4。Office 扩展名需同步放开上传白名单后才可入库。

**后续插件**（独立立项）：PaddleOCR、MinerU 等仅增 `rag/parse/backends/*`，不改 `pipeline/ingest` 主链。

---

## 5. 命名与模块规范

### 5.1 命名

| 类型 | 约定 | 示例 |
|------|------|------|
| 基础设施客户端 | `*Store`、`*Client` | `WeaviateVectorStore` |
| 领域服务 | `*Service` | `KbIngestService`（L1） |
| 管道步骤 | 动词短语 | `load_documents_from_bytes`、`chunk_documents` |
| 模块级常量 | `UPPER_SNAKE` | `RETRIEVAL_HYBRID` |
| 禁止 | 无逻辑 re-export 包 | 业务代码应 `import miles_ai.rag.*` / `miles_integrations.*`，勿在 `tenant` 再套一层转发 |

### 5.2 Import 示例

```python
# L1 入库
from miles_ai.rag.pipeline import run_ingest_pipeline, IngestInput

# L2 RAG
from miles_ai.rag.parse.loaders import load_documents_from_bytes
from miles_ai.rag.chunk import chunk_documents
from miles_ai.rag.index.gateway import upsert_chunk_vector, search_vectors
from miles_ai.rag.retrieve import search_kb_chunks, resolve_retrieval_mode
from miles_ai.rag.generate import format_hits_context, generate_rag_answer

# L1 检索（kb 域向量化；检索绑定注入 rag.retrieve）
from miles_portal.tenant.kb.services.embeddings import embed_query_for_kb
from miles_ai.rag.retrieve.bindings import KbRetrievalBindings

# L4（仅向量库客户端，不含 upsert/search 门面）
from miles_core.infra.vector_store import get_vector_store
```

### 5.3 类型

- 跨层优先 `@dataclass` / `TypedDict`（如 `ChunkHit`），减少裸 `dict[str, Any]` 层层传递。
- 检索 hit 字段约定：`chunk_id`、`document_id`、`score`、`content_preview`、`score_vector`、`score_keyword`。

### 5.4 单文件体量与子包拆分（强制）

**规范**：`backend/packages/*/src/` 下单个 `.py` 源文件 **不得超过 500 行**（`wc -l`；测试、`alembic/versions/` 除外）。达到或超过 500 行时，**必须**在合入前拆分，禁止在同文件继续叠加业务逻辑。

**推荐拆分方式（L1 `tenant/*/services`）**：按**聚合**建子包 `services/{aggregate}/`，与领域目录同名或语义一致（如 `agent`、`compliance`、`marketplace`）。详见 [backend/README.md](../../backend/README.md) § 单文件体量、§ services/ 子包。

| 项 | 约定 |
|----|------|
| 门面 | `{aggregate}/service.py` 用 Mixin 组合；`{aggregate}/__init__.py` 唯一对外 export |
| 子模块命名 | 职责名即可（`crud.py`、`chat.py`），避免 `agent_crud.py` 重复前缀 |
| 共享代码 | 多聚合共用的模块留在 `services/` 根（如 `context.py`、`pipeline.py`） |
| import | 对外路径保持稳定，例如 `from miles_portal.tenant.agents.services.agent import AgentService` |
| 拆分后体量 | 每个子文件宜 **300–400 行**；仍 ≥500 则继续按职责切文件 |
| 其它路径 | `miles_integrations/`、`flow_runtime/`、`rag/` 大文件同理：按子包或子模块拆，不引入 `tenant` 依赖 |

**参考实现**：`tenant/agents/services/agent/`、`tenant/compliance/services/compliance/`、`tenant/marketplace/services/marketplace/`、`tenant/tools/invoke/` + `tenant/tools/handlers/`。

### 5.5 文档注释（类 / 方法 / 函数）

**强制**：`backend/packages/*/src/` 业务代码中，每个 **模块**、**类（含 Mixin）**、**方法**、**模块级函数** 须有 **中文说明**（docstring，三引号字符串紧接在定义下一行）；纯数据载体类（Pydantic DTO / `str, Enum`）允许用类上方**一行** `#` 注释替代——Pydantic 仅将 docstring 用于 OpenAPI `description`，故该约定不影响契约。

| 类型 | 内容要点 |
|------|----------|
| 模块 | 职责范围；子包注明对外 import 路径 |
| 类 | 聚合边界、与其它 Mixin 的关系；DTO / Enum 可简化为一句话 |
| 公开方法 | 行为、入参语义、是否抛 ``BadRequestError`` / 写库 / 调外部 |
| ``_`` 前缀 | 私有实现细节；有业务逻辑则完整说明，避免仅转发公开方法的 shim |

禁止用 docstring 重复类型注解已表达的信息；禁止无信息量的「获取数据」类空话——应写明业务对象（如「分页列出词库」）。细则见 [backend/README.md](../../backend/README.md) § 文档注释。

---

## 6. 包命名（当前）

| 包 | 职责 |
|----|------|
| `miles_ai.rag` | L2：Parse / Chunk / Index / Retrieve / Generate / pipeline |
| `miles_integrations` | L3：LangChain、LangGraph（checkpointer）、LiteLLM、DeepAgents |

---

## 7. 测试布局

```text
backend/tests/                     # 一级目录 = 被测包（与 packages/ 对齐；miles_runner 无直接用例）
  conftest.py  paths.py
  test_l3_neutral_imports.py       # AST 守卫：L3 反向依赖 / server 自建 router
  test_no_blocking_calls_in_async.py  # AST 守卫：async 内不得直调阻塞调用
  test_no_silent_broad_except.py      # AST 守卫：宽泛 except / suppress 不得静默（日志须带 exc_info）
  test_no_unreferenced_modules.py     # AST 守卫：零引用模块（入口点白名单除外）
  test_domain_meta.py  test_api_enum_parity.py  test_enum_contract.py
  test_orm_registry_completeness.py  test_tests_layout.py
  integration/                     # 跨包编排
  miles_common/ miles_exec/ miles_core/ miles_ai/ miles_integrations/ miles_portal/
  miles_admin/ miles_openapi/ miles_server/ miles_worker/
```

单测 `rag` 模块时 **不启动** FastAPI；向量库测试 mock `get_vector_store`。
归属规则与运行方式见 [tests/README.md](../../backend/tests/README.md)。

