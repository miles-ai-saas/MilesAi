#!/usr/bin/env node
/**
 * 门禁：ui 各工程业务源文件单文件不得 >= LIMIT 行。
 *
 * 与 backend/tools/check_src_line_limit.py 同一口径（含 ALLOWLIST 语义）：
 * - 超限且不在 ALLOWLIST → 失败（新增超标、或扩大白名单外体积一律失败）；
 * - ALLOWLIST 中已低于上限 → stale，须从白名单移除；
 * - ALLOWLIST 路径不存在 → 失败（防止白名单随改名/删除失真）；
 * - 扫描目录不存在或一个文件都没扫到 → 失败（防止扫描面静默失效）。
 *
 * 用脚本而非 eslint `max-lines` 的原因：ESLint 只在各端 lint 脚本覆盖的目录生效，
 * 换目录即漏；且脚本能提供「存量豁免 + 新增必拆 + stale 检测」这套与后端一致的门禁。
 *
 * 运行：`node ui/scripts/check-src-line-limit.mjs`（纯 Node，无第三方依赖）。
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { extname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const LIMIT = 500;

//: 相对 ui/ 的路径；拆分后应从本表移除。当前无存量豁免。
const ALLOWLIST = new Set([]);

//: 各工程的业务源码目录（相对 ui/）。构建产物（.next/out/dist）与 node_modules 不扫。
const TARGETS = [
  ["workbench", ["app", "components", "features", "hooks", "lib"]],
  ["admin", ["app", "components", "features", "hooks", "lib"]],
  ["shared", ["brand", "hooks", "lib", "ui"]],
];

const EXTENSIONS = new Set([".ts", ".tsx"]);

//: 脚本位于 ui/scripts/，UI_ROOT = ui/
const UI_ROOT = resolve(fileURLToPath(new URL(".", import.meta.url)), "..");

function isDir(p) {
  try {
    return statSync(p).isDirectory();
  } catch {
    return false;
  }
}

function isFile(p) {
  try {
    return statSync(p).isFile();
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

function countLines(file) {
  const content = readFileSync(file, "utf8");
  if (content === "") return 0;
  // 与后端 `sum(1 for _ in open(...))` 一致：按换行符计，末尾无换行补 1。
  return content.endsWith("\n") ? content.split("\n").length - 1 : content.split("\n").length;
}

function main() {
  const offenders = []; // 超限且不在白名单
  const allowViolations = []; // 白名单内的存量超标（仅提示）
  const staleAllow = []; // 白名单里已低于上限
  const scanned = [];
  let ok = true;

  for (const [project, dirs] of TARGETS) {
    for (const dir of dirs) {
      const abs = join(UI_ROOT, project, dir);
      if (!isDir(abs)) {
        ok = false;
        console.error(`ERROR: 扫描目录不存在（防止扫描面静默失效）：${join(project, dir)}`);
        continue;
      }
      for (const file of walk(abs)) {
        const rel = relative(UI_ROOT, file);
        const lines = countLines(file);
        scanned.push([lines, rel]);
        if (lines >= LIMIT) {
          (ALLOWLIST.has(rel) ? allowViolations : offenders).push([lines, rel]);
        } else if (ALLOWLIST.has(rel)) {
          staleAllow.push(rel);
        }
      }
    }
  }

  const missingAllow = [...ALLOWLIST].filter((rel) => !isFile(join(UI_ROOT, rel)));

  if (offenders.length) {
    ok = false;
    console.error(`ERROR: 以下源文件 >= ${LIMIT} 行且不在 ALLOWLIST（须拆分后再合入）：`);
    for (const [n, rel] of offenders.sort((a, b) => b[0] - a[0])) {
      console.error(`  ${String(n).padStart(5)}  ${rel}`);
    }
  }

  if (staleAllow.length) {
    ok = false;
    console.error("ERROR: ALLOWLIST 中下列文件已低于上限，请从 ui/scripts/check-src-line-limit.mjs 移除：");
    for (const rel of staleAllow.sort()) {
      console.error(`  ${rel}`);
    }
  }

  if (missingAllow.length) {
    ok = false;
    console.error("ERROR: ALLOWLIST 路径不存在：");
    for (const rel of missingAllow.sort()) {
      console.error(`  ${rel}`);
    }
  }

  if (scanned.length === 0) {
    ok = false;
    console.error("ERROR: 未扫描到任何源文件，扫描面已失效");
  }

  if (allowViolations.length) {
    console.log(`NOTE: 存量超标（allowlist，共 ${allowViolations.length}）：`);
    for (const [n, rel] of allowViolations.sort((a, b) => b[0] - a[0])) {
      console.log(`  ${String(n).padStart(5)}  ${rel}`);
    }
  }

  if (ok) {
    const tail = allowViolations.length ? "，存量超标见上" : `（共 ${scanned.length} 个）`;
    console.log(`OK: 无白名单外 ${LIMIT} 行以上源文件${tail}`);
  }
  return ok ? 0 : 1;
}

process.exitCode = main();
