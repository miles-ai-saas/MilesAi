"use client";

/**
 * 两端共用的登录态「机制」（不含各端 store 定义，也不共享任何登录状态）。
 *
 * ⚠️ 这里共享的是纯函数与 hook，**不是**登录态。两端用独立的 localStorage key，
 * 互不可见、互不影响：
 *
 * | 端 | API 面 | storage key |
 * |----|--------|-------------|
 * | `ui/workbench` | `/api/workbench/v1` + `/api/auth/v1` | `milesai-auth` |
 * | `ui/admin` | `/api/admin/v1` + `/api/auth/v1` | `milesai-admin-auth` |
 *
 * 因此 store 的用户字段形状由各端类型决定，不是待统一的包袱；store 本身留在各端。
 *
 * 抽出来的只是「踩过坑才会写对」的通用逻辑：persist 水合前同步读 token、
 * trailing slash 下的登录跳转、防止 `/login` ↔ `/login/` 死循环。
 */

import { useEffect, useState } from "react";

/** zustand `persist` 中间件暴露的最小结构，避免本包直接依赖 zustand 类型。 */
export interface PersistStoreLike {
  persist: {
    hasHydrated: () => boolean;
    onFinishHydration: (callback: () => void) => () => void;
  };
}

/**
 * 从 localStorage 同步读取 access token。
 *
 * 存在的理由：zustand persist 在首帧尚未水合，此时内存里的 token 为 null，
 * 拦截器若只读 store 会漏挂 Authorization 头。
 */
export function readPersistedToken(storageKey: string): string | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = localStorage.getItem(storageKey);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { state?: { accessToken?: string | null } };
    return parsed.state?.accessToken ?? null;
  } catch {
    // 静默可接受：localStorage 内容被外部写坏时按「未登录」处理，下次登录会覆盖。
    return null;
  }
}

/** 内存 store 有值优先，否则回落到 localStorage（兼容水合前）。 */
export function resolveToken(storageKey: string, fromStore: string | null): string | null {
  return fromStore ?? readPersistedToken(storageKey);
}

/** 等 zustand persist 完成水合后再判定登录态，避免刷新瞬间误跳登录页。 */
export function useStoreHydrated(store: PersistStoreLike): boolean {
  const [hydrated, setHydrated] = useState(false);

  useEffect(() => {
    if (store.persist.hasHydrated()) {
      setHydrated(true);
      return;
    }
    return store.persist.onFinishHydration(() => setHydrated(true));
  }, [store]);

  return hydrated;
}

/** 去掉尾斜杠，兼容 `trailingSlash` + 静态托管的路径比较。 */
export function normalizePath(path: string): string {
  if (!path) return "/";
  const trimmed = path.replace(/\/+$/, "");
  return trimmed === "" ? "/" : trimmed;
}

/** 是否登录页（`/login` 与 `/login/` 均算）。 */
export function isLoginPath(path: string): boolean {
  return normalizePath(path) === "/login";
}

/**
 * 跳转登录页。
 *
 * 静态导出 + `trailingSlash: true` 下必须带尾斜杠；已处于登录页时不再跳，
 * 否则 `/login` ↔ `/login/` 会来回重定向。
 */
export function redirectToLogin(query = "", loginPath = "/login"): void {
  if (typeof window === "undefined") return;
  if (isLoginPath(window.location.pathname)) return;
  const qs = query.startsWith("?") ? query : query ? `?${query}` : "";
  window.location.replace(`${loginPath.replace(/\/+$/, "")}/${qs}`);
}

/** 跳回首页。 */
export function redirectToHome(): void {
  if (typeof window === "undefined") return;
  window.location.replace("/");
}

/** 构造带 `next` 回跳的登录地址。 */
export function loginHref(next?: string): string {
  const path = next || (typeof window !== "undefined" ? window.location.pathname + window.location.search : "/");
  return `/login/?next=${encodeURIComponent(path)}`;
}
