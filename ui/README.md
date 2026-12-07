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

两道门禁都跨 `workbench` 与 `admin` 生效，且**不依赖各端 ESLint 覆盖的目录**
（ESLint 换目录即漏；脚本能保证扫描面失效时直接失败）：

| 门禁 | 判据 | 本地 | CI |
|------|------|------|----|
| 单文件体量 | `ui/**` 业务源文件 `< 500` 行，白名单空 | `make check-ui-lines` | `frontend-line-limit` |
| feature 边界 | `features/<域>/` 之间只能经对方 `index.ts` 交互 | `make check-ui-boundaries` | `frontend-feature-boundaries` |

`make check-ui` 已串起两道；接线本身由 `backend/tests/test_ui_gate_parity.py` 守住
（脚本 → npm script → make → CI，任一环脱落即失败）。

feature 边界脚本 `scripts/check-feature-boundaries.mjs` 拦五类越界：

1. 跨域深 import —— `@/features/<对方>/components/x` 失败，须改 `@/features/<对方>`；
2. 相对路径逃逸 —— `../../<对方>/components/x` 同样失败（否则换个写法即可绕过）；
3. 目标域不存在 —— `@/features/<拼错或已改名>` 失败；
4. 缺 barrel —— 某个域没有 `index.ts`，别人无法「合法地」引用它；
5. 分层倒置 —— `features/` 反向 import `@/app/`。

```bash
cd ui && npm run check:boundaries
```

单应用（在 `workbench/` 或 `admin/` 下）：

```bash
npm run format
npm run format:check
npm run lint
```
