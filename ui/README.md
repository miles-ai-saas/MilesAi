# MilesAI 前端（Workbench + Admin）

## 代码规范

与仓库根目录 [`.editorconfig`](../.editorconfig) 及 [`prettier.config.mjs`](./prettier.config.mjs) 对齐：

| 项 | 值 |
|----|-----|
| 行宽 | **160**（与 `.editorconfig`、`prettier.config.mjs` 一致） |
| 缩进 | 2 空格（TS/TSX/JS/CSS/JSON） |
| 引号 | 双引号 |
| 分号 | 有 |
| 换行 | LF |

- **格式化**：Prettier（`printWidth: 160`）
- **Lint**：ESLint + `eslint-config-next` + `eslint-config-prettier`（样式冲突以 Prettier 为准）

## 常用命令

先在各应用目录安装依赖：

```bash
cd ui/workbench && npm install
cd ui/admin && npm install
```

在 `ui/` 目录可聚合执行（需两侧均已安装依赖）：

```bash
cd ui
npm run format        # 格式化 workbench + admin
npm run format:check
npm run lint
```

## 门禁（纯 Node，无第三方依赖）

三道门禁都跨 `workbench` 与 `admin` 生效，且**不依赖各端 ESLint 覆盖的目录**
（ESLint 换目录即漏；脚本能保证扫描面失效时直接失败）：

| 门禁 | 判据 | 本地 | CI |
|------|------|------|----|
| 单文件体量 | `ui/**` 业务源文件 `< 500` 行，白名单空 | `make check-ui-lines` | `frontend-line-limit` |
| feature 边界 | `features/<域>/` 之间只能经对方 `index.ts` 交互；跨域不得各存一份同值词表 | `make check-ui-boundaries` | `frontend-structure-guards` |
| 页面薄壳 | `app/**` 不直连数据层、不编排状态、不放业务组件 | `make check-ui-shells` | `frontend-structure-guards` |

`make check-ui` 已串起三道；接线本身由 `backend/tests/test_ui_gate_parity.py` 守住
（脚本 → npm script → make → CI，任一环脱落即失败）。

feature 边界脚本 `scripts/check-feature-boundaries.mjs` 拦六类越界：

1. 跨域深 import —— `@/features/<对方>/components/x` 失败，须改 `@/features/<对方>`；
2. 相对路径逃逸 —— `../../<对方>/components/x` 同样失败（否则换个写法即可绕过）；
3. 目标域不存在 —— `@/features/<拼错或已改名>` 失败；
4. 缺 barrel —— 某个域没有 `index.ts`，别人无法「合法地」引用它；
5. 分层倒置 —— `features/` 反向 import `@/app/`；
6. 跨域重复词表 —— 两个域各定义一份**完全同值**的枚举标签（≥4 项），枚举增减时会静默漂移。

```bash
cd ui && npm run check:boundaries
```

页面薄壳脚本 `scripts/check-page-shells.mjs` 拦六类：

1. 页面直连数据层 —— `app/**` 出现 `@/lib/api` 即失败，请求归 feature 的 VM；
2. 页面编排状态 —— `page.tsx` 直接从 `react` 取 `useState` / `useEffect` / `useMemo` 等；
3. 列表页深 import 域内文件 —— 只许 `@/features/<域>`（barrel）；
4. 详情页引域内 `hooks/` 或 `lib/` —— 页面只消费视图，VM 与纯函数留在域内；
5. 体积兜底 —— `page.tsx` `< 60` 行，其余 `app/**` 薄片 `< 30` 行；
6. 页面目录放业务组件 —— `app/**` 下除路由约定文件外只允许适配薄片。

`Suspense` 与旧路由重定向薄片（`useEffect + router.replace`）不受判据 2 限制：前者是边界组件，
后者天生是指令式路由，禁掉只会逼人给「重定向」造一个 feature 域；薄片由 30 行上限管住。

```bash
cd ui && npm run check:shells
```

单应用（在 `workbench/` 或 `admin/` 下）：

```bash
npm run format
npm run format:check
npm run lint
```
