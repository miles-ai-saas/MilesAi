/**
 * 登录态：zustand + localStorage 持久化（链路 §1，见 `lib/chains.ts`）。
 * 受保护页用 `useRequireAuth`；请求头 token 用 `getAccessToken`（兼容 persist 水合前）。
 *
 * 「水合前同步读 token」「水合完成前不判登录」「登录页跳转避免 `/login` ↔ `/login/`
 * 死循环」这些机制与 admin 共用，实现在 `@milesai/ui-shared/lib/auth-store`；
 * 本文件只保留工作台自己的 store（`milesai-auth`）与用户字段形状。
 */

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { create } from "zustand";
import { persist } from "zustand/middleware";

import { resolveToken, useStoreHydrated } from "@milesai/ui-shared/lib/auth-store";

import type { UserInfo } from "./types";

const STORAGE_KEY = "milesai-auth";

/** 路径/跳转工具直接转出，供页面与拦截器使用（实现见 shared）。 */
export { isLoginPath, loginHref, normalizePath, redirectToHome, redirectToLogin } from "@milesai/ui-shared/lib/auth-store";

interface AuthState {
  accessToken: string | null;
  user: UserInfo | null;
  setToken: (token: string | null) => void;
  setUser: (user: UserInfo | null) => void;
  setSession: (token: string, user: UserInfo) => void;
  logout: () => void;
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set) => ({
      accessToken: null,
      user: null,
      setToken: (token) => set({ accessToken: token }),
      setUser: (user) => set({ user }),
      setSession: (token, user) => set({ accessToken: token, user }),
      logout: () => set({ accessToken: null, user: null }),
    }),
    { name: STORAGE_KEY },
  ),
);

/** 从内存或 localStorage 同步读取 token（避免 persist 水合前 token 为空） */
export function getAccessToken(): string | null {
  return resolveToken(STORAGE_KEY, useAuthStore.getState().accessToken);
}

/** zustand persist 从 localStorage 恢复完成前，内存里 token 仍为 null */
export function useAuthHydrated(): boolean {
  return useStoreHydrated(useAuthStore);
}

/** 等水合后再判断登录；未登录则跳转 /login */
export function useRequireAuth(): { ready: boolean; token: string | null; user: UserInfo | null } {
  const hydrated = useAuthHydrated();
  const token = useAuthStore((s) => s.accessToken);
  const user = useAuthStore((s) => s.user);
  const router = useRouter();

  useEffect(() => {
    if (!hydrated) return;
    if (!token) router.replace("/login/");
  }, [hydrated, token, router]);

  return { ready: hydrated && !!token, token: hydrated ? token : null, user };
}
