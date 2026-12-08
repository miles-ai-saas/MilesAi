#!/usr/bin/env node
/**
 * 门禁：`features/<域>/` 之间只能经对方 `index.ts` 交互。
 *
 * 为什么要机器判：`.cursorrules` 早就写了「禁止 feature A 直接 import feature B 的内部
 * 文件（除对方 index.ts 显式导出）」，但没有任何东西执行它。这类越界**不会报错**，只是
 * 两个域从此耦合成一个隐形的复合模块 —— 半年后想单独改一个域，会牵出一串不该存在的依赖，
 * 而 code review 只能靠人记得这条规则。
 *
 * 判据（对 workbench / admin 两个工程都生效）：
 *
 * 1. 跨域 import 必须走 barrel：`@/features/<对方>` 或 `@/features/<对方>/index` 合法，
 *    带任何更深的路径一律失败。域内引用自己的任意文件不判。
 * 2. 相对路径也不许逃到别的域（`../../<对方>/components/x`）。否则这条门禁用相对写法
 *    即可绕过 —— 门禁必须覆盖同一件事的两种写法。
 * 3. barrel 必须存在：每个 feature 目录要有 `index.ts`，否则没人能「合法地」引用它。
 * 4. 目标域必须存在：`@/features/<拼错或已改名>` 直接失败。
 * 5. `features/` 不得反向 import `@/app/`：页面装配 feature，反过来就是分层倒置。
 * 6. 跨域不得各存一份**完全同值**的枚举词表：两份定义 = 两个真相源，后端加一个枚举值时
 *    只改一处，另一处就静默显示原始值（0 报错）。已实际发生过一次：admin 的
 *    `features/billing` 与 `features/tenant` 各有一份账单状态中文标签。
 *
 * 用脚本而非 eslint 规则的原因与 check-src-line-limit.mjs 相同：脚本能跨工程、跨目录
 * 统一生效（eslint 只在各端 lint 覆盖的目录里有效），且零第三方依赖 —— 不依赖
 * `eslint-plugin-import` 这类当前只是传递依赖、随时可能消失的插件。
 *
 * 运行：`node ui/scripts/check-feature-boundaries.mjs`（纯 Node，无第三方依赖）。
 */

import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

/** 参与检查的工程（相对 ui/）。新增端时在此追加。 */
const PROJECTS = ["workbench", "admin"];

/** 只扫源码文件。 */
const EXTENSIONS = new Set([".ts", ".tsx"]);

/** 扫描面防呆下限：低于此值说明路径或 glob 已失效，此时零违规是假绿。 */
const MIN_FEATURES = 5;
const MIN_FILES = 100;

/** 脚本位于 ui/scripts/，UI_ROOT = ui/ */
const UI_ROOT = resolve(fileURLToPath(new URL(".", import.meta.url)), "..");

/** 从 `from "..."` / `import "..."` / `import("...")` 里抠出说明符。 */
const SPECIFIER_PATTERNS = [/(?:^|\s)from\s+["']([^"']+)["']/, /^\s*import\s+["']([^"']+)["']/, /\bimport\s*\(\s*["']([^"']+)["']\s*\)/];

function isDir(p) {
  try {
    return statSync(p).isDirectory();
  } catch {
    return false;
  }
}

function* walk(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      yield* walk(full);
    } else if (entry.isFile() && EXTENSIONS.has(extname(entry.name))) {
      yield full;
    }
  }
}

/** 注释行不参与判定（文档里常写示例 import）。 */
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

/** `@/features/<name>/rest` → `{ name, rest }`；不是该形态则返回 null。 */
function aliasFeature(specifier) {
  const prefix = "@/features/";
  if (!specifier.startsWith(prefix)) return null;
  const remainder = specifier.slice(prefix.length);
  const [name, ...tail] = remainder.split("/");
  return { name, rest: tail.join("/") };
}

/** 相对说明符解析后落在 `features/<name>/` 时返回 `{ name, rest }`，否则 null。 */
function relativeFeature(specifier, fromFile, featuresRoot) {
  if (!specifier.startsWith(".")) return null;
  const target = resolve(dirname(fromFile), specifier);
  const rel = relative(featuresRoot, target);
  if (rel.startsWith("..") || rel === "") return null;
  const [name, ...tail] = rel.split(sep);
  return { name, rest: tail.join("/") };
}

/** 判据 6：跨域重复词表的最小规模（少于这个数，同值更像巧合而非复制）。 */
const DUPLICATE_MAP_MIN_ENTRIES = 4;

/** barrel 本体：空路径或 `index` / `index.ts`。 */
function isBarrel(rest) {
  return rest === "" || rest === "index" || rest === "index.ts";
}

/**
 * 从源码里抠出「对象字面量常量」的键值对（只取纯字符串值）。
 *
 * 用花括号配对而非正则贪婪匹配：嵌套对象（如 `{ a: { b: 1 } }`）在贪婪正则下会把
 * 边界吞错，而这里必须精确到单个常量。解析失败一律跳过 —— 宁可漏报，不可误报。
 */
function stringMapConsts(source) {
  const maps = [];
  const declRe = /(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*(?::\s*[^=]+)?=\s*\{/g;
  for (const decl of source.matchAll(declRe)) {
    const start = decl.index + decl[0].length - 1; // 指向 `{`
    let depth = 0;
    let end = -1;
    for (let index = start; index < source.length; index += 1) {
      const char = source[index];
      if (char === "{") depth += 1;
      else if (char === "}") {
        depth -= 1;
        if (depth === 0) {
          end = index;
          break;
        }
      }
    }
    if (end === -1) continue;
    const body = source.slice(start + 1, end);
    // 只接受「扁平的字符串映射」：出现二级花括号说明是嵌套结构，跳过。
    if (body.includes("{")) continue;
    const pairs = [...body.matchAll(/(?:^|\n)\s*["']?([\w.$-]+)["']?\s*:\s*"([^"]*)"/g)].map((pair) => `${pair[1]}=${pair[2]}`);
    if (pairs.length >= DUPLICATE_MAP_MIN_ENTRIES) {
      maps.push({ name: decl[1], pairs: [...pairs].sort() });
    }
  }
  return maps;
}

/**
 * 判据 6：同一工程内，两个不同 feature 定义了完全同值的词表 → 失败。
 *
 * 只判「同值」而非「同键」：同键不同值是正常的（两个不同的枚举恰好都叫 active）。
 */
function duplicateMaps(featuresRoot, project) {
  const groups = new Map(); // 值集合 → [{feature, name}]
  for (const feature of readdirSync(featuresRoot, { withFileTypes: true })) {
    if (!feature.isDirectory()) continue;
    for (const file of walk(join(featuresRoot, feature.name))) {
      for (const map of stringMapConsts(readFileSync(file, "utf8"))) {
        const key = map.pairs.join("|");
        const list = groups.get(key) ?? [];
        list.push({ feature: feature.name, name: map.name, file: relative(UI_ROOT, file) });
        groups.set(key, list);
      }
    }
  }

  const duplicates = [];
  for (const [, list] of groups) {
    const features = new Set(list.map((item) => item.feature));
    if (features.size < 2) continue;
    duplicates.push({ project, entries: list, size: list[0] ? list[0].file : "" });
  }
  return duplicates;
}

function main() {
  const violations = [];
  const duplicates = []; // 判据 6 命中
  const features = new Map(); // project -> Set<name>
  let filesScanned = 0;

  for (const project of PROJECTS) {
    const featuresRoot = join(UI_ROOT, project, "features");
    if (!isDir(featuresRoot)) {
      violations.push({ file: project, line: 0, message: `扫描目录不存在（防止扫描面静默失效）：${join(project, "features")}` });
      continue;
    }
    const names = new Set(
      readdirSync(featuresRoot, { withFileTypes: true })
        .filter((entry) => entry.isDirectory())
        .map((entry) => entry.name),
    );
    features.set(project, names);
    if (names.size < MIN_FEATURES) {
      violations.push({ file: project, line: 0, message: `只发现 ${names.size} 个 feature 目录（预期 >= ${MIN_FEATURES}），扫描面疑似失效` });
    }

    // 判据 3：每个域都要有 barrel，否则「经 barrel 引用」这条路不存在。
    for (const name of [...names].sort()) {
      if (!existsSync(join(featuresRoot, name, "index.ts"))) {
        violations.push({
          file: `${project}/features/${name}`,
          line: 0,
          message: "缺少 index.ts barrel —— 其他域无法在不深 import 的前提下引用本域",
        });
      }
    }

    // 判据 6：跨域重复词表。
    duplicates.push(...duplicateMaps(featuresRoot, project));

    for (const file of walk(featuresRoot)) {
      filesScanned += 1;
      const self = relative(featuresRoot, file).split(sep)[0];
      if (!self || self.startsWith("..")) continue; // features/ 根下的散文件，不属于任何域
      const lines = readFileSync(file, "utf8").split("\n");
      lines.forEach((line, index) => {
        const specifier = specifierOf(line);
        if (!specifier) return;
        const lineno = index + 1;
        const where = relative(UI_ROOT, file);

        const viaAlias = aliasFeature(specifier);
        const viaRelative = viaAlias ? null : relativeFeature(specifier, file, featuresRoot);
        const hit = viaAlias ?? viaRelative;
        if (!hit) {
          // 判据 5：features 不得反向依赖页面装配层。
          if (specifier.startsWith("@/app/")) {
            violations.push({ file: where, line: lineno, message: `features 反向依赖页面装配层：${specifier}（依赖方向应为 app → features）` });
          }
          return;
        }

        // 判据 4：目标域必须存在。
        if (!names.has(hit.name)) {
          violations.push({ file: where, line: lineno, message: `引用了不存在的域 "${hit.name}"：${specifier}（拼错或已改名？）` });
          return;
        }
        if (hit.name === self) return; // 域内自有文件随便引

        // 判据 1 / 2：跨域必须且只能走 barrel。
        if (isBarrel(hit.rest)) {
          if (viaRelative) {
            violations.push({ file: where, line: lineno, message: `跨域请用别名 @/features/${hit.name}，不要用相对路径：${specifier}` });
          }
          return;
        }
        violations.push({
          file: where,
          line: lineno,
          message: `跨域深 import：${specifier} —— 应改为 "@/features/${hit.name}"（先在对方 index.ts 导出）`,
        });
      });
    }
  }

  if (filesScanned < MIN_FILES) {
    violations.push({ file: "features/", line: 0, message: `只扫描到 ${filesScanned} 个源文件（预期 >= ${MIN_FILES}），扫描面疑似失效` });
  }

  if (duplicates.length > 0) {
    for (const group of duplicates) {
      const detail = group.entries.map((item) => `      ${item.feature}/${item.name}  (${item.file})`).join("\n");
      violations.push({
        file: `${group.project}/features`,
        line: 0,
        message: `跨域重复词表（完全同值，${DUPLICATE_MAP_MIN_ENTRIES} 项以上）：\n${detail}\n    两份定义即两个真相源，枚举增减时只改一处会静默显示原始值；请下沉 lib/ 或 ui/shared 后由两侧复用`,
      });
    }
  }

  if (violations.length === 0) {
    const summary = [...features].map(([project, names]) => `${project} ${names.size} 个域`).join("，");
    console.log(`OK: 跨域 import 全部经 barrel，无跨域重复词表（${summary}，共 ${filesScanned} 个源文件）`);
    return 0;
  }

  console.error(`ERROR: features 边界违规 ${violations.length} 处（`.concat("规则见 .cursorrules § feature 目录约定）:"));
  for (const item of violations.sort((a, b) => a.file.localeCompare(b.file) || a.line - b.line)) {
    const loc = item.line ? `${item.file}:${item.line}` : item.file;
    console.error(`  ${loc}\n    ${item.message}`);
  }
  return 1;
}

process.exitCode = main();
