import { defineConfig } from "vitest/config";
import path from "path";

export default defineConfig({
  // Next 的 tsconfig 用 `jsx: preserve`（交给 SWC）；vitest 走 oxc 转译时读到这个值，
  // `.tsx` 测试会以「Unexpected JSX expression」解析失败。测试里改成 automatic 运行时。
  oxc: { jsx: { runtime: "automatic" } },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: [],
    coverage: {
      provider: "v8",
      reporter: ["text-summary", "text", "html"],
      reportsDirectory: "coverage",
      // 只统计业务源码：构建产物、配置与测试自身不计入。
      include: ["app/**/*.{ts,tsx}", "components/**/*.{ts,tsx}", "features/**/*.{ts,tsx}", "hooks/**/*.{ts,tsx}", "lib/**/*.{ts,tsx}"],
      exclude: ["**/*.test.{ts,tsx}", "**/__tests__/**", "**/*.d.ts"],
      // 不设 thresholds：单测只覆盖纯逻辑，页面与 hook 靠构建期类型检查兜底。
    },
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "."),
      // monorepo 软链包（@milesai/ui-shared）在自身 node_modules 下有独立 React，
      // 不固定到本工程副本会触发 Invalid hook call（双 React 实例）。
      react: path.resolve(__dirname, "node_modules/react"),
      "react-dom": path.resolve(__dirname, "node_modules/react-dom"),
    },
    dedupe: ["react", "react-dom"],
  },
});
