#!/usr/bin/env node
/**
 * 门禁：`app/**` 只做路由适配，业务逻辑必须落在 `features/<域>/`。
 *
 * `.cursorrules` 写了「页面保持薄壳：`app/<域>/page.tsx` 只做 `use<域>Page()` + 渲染
 * `<域>PageView vm`；详情页仅 `page.tsx` + 从 `features/<域>/components/` 引入内容组件
 * （页面目录不放业务组件）」。此前无任何执行手段，实际状态是：登录页自己发 `api.login`、
 * 控制台页自己 `useEffect` 拉汇总、合规/工具/市场把 tab 分发与 4 个弹窗装配写在页面里、
 * 两个页面目录里躺着 62 行与 94 行的业务组件。
 *
 * 为什么这事值得一道门禁：路由文件**不进 feature 测试覆盖**，也不受跨域 import 约束。
 * 业务一旦长出在 `app/` 下，就同时失去测试与边界两道保护，并且会在多个页面间复制。
 *
 * 判据（不对现有代码留白名单）：
 *
 * 1. 页面不得直连数据层：`app/**` 不许出现 `@/lib/api` —— 请求归 feature 的 VM。
 * 2. 页面不得编排状态：`app/**` 不许从 `react` 取 `useState` / `useEffect` / `useReducer`
 *    / `useRef` / `useMemo` / `useCallback`。`Suspense` 是边界组件，不属状态编排，放行。
 * 3. 列表页只能走 barrel：非 detail 页面对 `@/features/<域>` 的 import 不得带更深路径。
 * 4. 详情页可引内容组件，但不得引域内 `hooks/` 或 `lib/`：页面只该消费视图，不碰 VM 与纯函数。
 * 5. 体积兜底：`page.tsx` < 60 行；`app/**` 下其它 `.tsx`（路由适配薄片，如旧路由重定向）
 *    < 30 行。上限是最后一道闸，真正拦住业务的是判据 1、2。
 * 6. 扫描面防呆：页面数、feature 数低于下限即失败（路径改坏时零违规是假绿）。
 *
 * 运行：`node ui/scripts/check-page-shells.mjs`（纯 Node，无第三方依赖）。
 */

import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

/** 参与检查的工程（相对 ui/）。新增端时在此追加。 */
const PROJECTS = ["workbench", "admin"];

/** 页面行数上限。 */
const PAGE_MAX_LINES = 60;

/** `app/**` 下非 page.tsx 的路由适配薄片行数上限。 */
const ROUTE_SHIM_MAX_LINES = 30;

/** 扫描面防呆下限。 */
const MIN_PAGES = 10;
const MIN_FEATURES = 5;

/** 状态编排 hooks：出现在页面里就说明页面在管状态机。 */
const STATE_HOOKS = new Set(["useState", "useEffect", "useReducer", "useRef", "useMemo", "useCallback", "useLayoutEffect"]);

/** 数据层入口：页面直连它就是在自己发请求。 */
const DATA_LAYER = "@/lib/api";

/** Next 约定的路由文件：不是「薄片」但也不是业务组件，单独放行。 */
const ROUTE_CONVENTIONS = new Set(["layout.tsx", "template.tsx", "loading.tsx", "error.tsx", "not-found.tsx", "page.tsx"]);

/** 图标/样式等非 JS 路由资产。 */
const NON_TS_EXTENSIONS = new Set([".css", ".svg", ".png", ".ico"]);

const UI_ROOT = resolve(fileURLToPath(new URL(".", import.meta.url)), "..");

const SPECIFIER_PATTERNS = [/(?:^|\s)from\s+["']([^"']+)["']/, /^\s*import\s+["']([^"']+)["']/, /\bimport\s*\(\s*["']([^"']+)["']\s*\)/];

function isDir(path) {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
}

function* walk(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      yield* walk(full);
    } else if (entry.isFile()) {
      yield full;
    }
  }
}

function isCommentLine(line) {
  const trimmed = line.trimStart();
  return trimmed.startsWith("//") || trimmed.startsWith("*") || trimmed.startsWith("/*");
}

function specifierOf(line) {
  if (isCommentLine(line)) return null;
  for (const pattern of SPECIFIER_PATTERNS) {
    const match = line.match(pattern);
    if (match) return match[1];
  }
  return null;
}

/** 从 `import { a, b } from "react"` 里取具名导入（用于找状态 hooks）。 */
function reactNamedImports(line) {
  const match = line.match(/^\s*import\s+(?:type\s+)?\{([^}]*)\}\s+from\s+["']react["']/);
  if (!match) return [];
  return match[1]
    .split(",")
    .map((part) => part.trim().split(/\s+as\s+/)[0].trim())
    .filter(Boolean);
}

function countLines(file) {
  const content = readFileSync(file, "utf8");
  if (content === "") return 0;
  return content.endsWith("\n") ? content.split("\n").length - 1 : content.split("\n").length;
}

/** detail 页：路径段里出现 detail（`/detail/page.tsx`、`detail/page.tsx`）。 */
function isDetailPage(relPath) {
  return relPath.split(sep).includes("detail");
}

function main() {
  const violations = [];
  let pages = 0;
  let featureCount = 0;

  for (const project of PROJECTS) {
    const appRoot = join(UI_ROOT, project, "app");
    const featuresRoot = join(UI_ROOT, project, "features");
    if (!isDir(appRoot)) {
      violations.push({ file: `${project}/app`, line: 0, message: "扫描目录不存在（防止扫描面静默失效）" });
      continue;
    }
    if (!isDir(featuresRoot)) {
      violations.push({ file: `${project}/features`, line: 0, message: "扫描目录不存在（防止扫描面静默失效）" });
      continue;
    }
    featureCount = readdirSync(featuresRoot, { withFileTypes: true }).filter((entry) => entry.isDirectory()).length;

    for (const file of walk(appRoot)) {
      const ext = extname(file);
      if (NON_TS_EXTENSIONS.has(ext)) continue;
      if (ext !== ".ts" && ext !== ".tsx") continue;
      const rel = relative(UI_ROOT, file);
      const name = file.split(sep).pop();
      const lines = readFileSync(file, "utf8").split("\n");
      const lineCount = countLines(file);
      const isPage = name === "page.tsx";
      if (isPage) pages += 1;

      // 判据 5：体积兜底。
      const cap = isPage ? PAGE_MAX_LINES : ROUTE_SHIM_MAX_LINES;
      if (lineCount >= cap) {
        violations.push({
          file: rel,
          line: 0,
          message: `${lineCount} 行，超过 ${isPage ? "页面" : "路由适配薄片"}上限 ${cap} 行 —— 业务逻辑应移入 features/<域>/`,
        });
      }

      // 判据 6 的补充：非 page 的 .tsx 必须是路由约定文件或薄片，不得是业务组件目录里的实现。
      if (!isPage && !ROUTE_CONVENTIONS.has(name) && lineCount >= ROUTE_SHIM_MAX_LINES) {
        violations.push({
          file: rel,
          line: 0,
          message: "页面目录下出现业务组件（只允许 page/layout 等路由约定文件与 <30 行的适配薄片）",
        });
      }

      const detail = isDetailPage(relative(appRoot, file));

      lines.forEach((line, index) => {
        const lineno = index + 1;

        // 判据 1：不得直连数据层。
        if (!isCommentLine(line) && line.includes(`"${DATA_LAYER}"`) ) {
          violations.push({ file: rel, line: lineno, message: `页面直连数据层 ${DATA_LAYER} —— 请求应封装进 features/<域>/hooks 的 VM` });
        }

        // 判据 2：页面不得编排状态。仅对 page.tsx 生效 —— 旧路由重定向薄片
        // 天生要 `useEffect + router.replace`，禁掉它只会逼人给「重定向」造一个 feature 域。
        // 薄片由判据 5 的 30 行上限管住，且同样不许直连数据层。
        if (isPage) {
          for (const namedImport of reactNamedImports(line)) {
            if (STATE_HOOKS.has(namedImport)) {
              violations.push({ file: rel, line: lineno, message: `页面直接从 react 取 ${namedImport} —— 状态机属于 features/<域>/hooks` });
            }
          }
        }

        // 判据 3 / 4：feature import 的深度。
        const specifier = specifierOf(line);
        if (!specifier || !specifier.startsWith("@/features/")) return;
        const [feature, ...tail] = specifier.slice("@/features/".length).split("/");
        const rest = tail.join("/");
        if (rest === "" || rest === "index" || rest === "index.ts") return;

        if (!detail) {
          violations.push({
            file: rel,
            line: lineno,
            message: `列表页深 import 域内文件：${specifier} —— 应改为 "@/features/${feature}"（先在 barrel 导出视图）`,
          });
          return;
        }
        const first = tail[0];
        if (first === "hooks" || first === "lib") {
          violations.push({
            file: rel,
            line: lineno,
            message: `详情页引用了域内 ${first}/：${specifier} —— 页面只消费视图，VM 与纯函数留在域内`,
          });
        } else if (first !== "components") {
          violations.push({
            file: rel,
            line: lineno,
            message: `详情页只允许引 components/ 下的内容组件：${specifier}`,
          });
        }
      });
    }
  }

  if (pages < MIN_PAGES) {
    violations.push({ file: "app/**", line: 0, message: `只扫描到 ${pages} 个 page.tsx（预期 >= ${MIN_PAGES}），扫描面疑似失效` });
  }
  if (featureCount < MIN_FEATURES) {
    violations.push({ file: "features/**", line: 0, message: `只发现 ${featureCount} 个 feature 目录（预期 >= ${MIN_FEATURES}），扫描面疑似失效` });
  }

  if (violations.length === 0) {
    console.log(`OK: app/ 下 ${pages} 个页面均为薄壳（无直连数据层、无状态编排、无业务组件）`);
    return 0;
  }

  console.error(`ERROR: 页面薄壳违规 ${violations.length} 处（规则见 .cursorrules § Workbench UI / Admin UI 目录约定）:`);
  for (const item of violations.sort((a, b) => a.file.localeCompare(b.file) || a.line - b.line)) {
    const loc = item.line ? `${item.file}:${item.line}` : item.file;
    console.error(`  ${loc}\n    ${item.message}`);
  }
  return 1;
}

process.exitCode = main();
