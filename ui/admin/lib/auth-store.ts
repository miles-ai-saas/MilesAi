/**
 * 运营端登录态：zustand + localStorage 持久化。
 *
 * 「水合前同步读 token」「水合完成前不判登录」「登录页跳转避免 `/login` ↔ `/login/`
 * 死循环」这些机制与 workbench 共用，实现在 `@milesai/ui-shared/lib/auth-store`；
 * 本文件只保留运营端自己的 store（`milesai-admin-auth`）与管理员字段形状。
 */

import { create } from "zustand";
import { persist } from "zustand/middleware";

import { resolveToken, useStoreHydrated } from "@milesai/ui-shared/lib/auth-store";

const STORAGE_KEY = "milesai-admin-auth";

interface AdminAuthState {
  accessToken: string | null;
  admin: { id: string; username: string; role: string } | null;
  setToken: (token: string | null) => void;
  setAdmin: (admin: AdminAuthState["admin"]) => void;
  logout: () => void;
}

export const useAdminAuthStore = create<AdminAuthState>()(
  persist(
    (set) => ({
      accessToken: null,
      admin: null,
      setToken: (token) => set({ accessToken: token }),
      setAdmin: (admin) => set({ admin }),
      logout: () => set({ accessToken: null, admin: null }),
    }),
    { name: STORAGE_KEY },
  ),
);

export function getAdminToken(): string | null {
  return resolveToken(STORAGE_KEY, useAdminAuthStore.getState().accessToken);
}

/** 路径/跳转工具直接转出，供页面与拦截器使用（实现见 shared）。 */
export { isLoginPath, normalizePath, redirectToHome, redirectToLogin } from "@milesai/ui-shared/lib/auth-store";

export function useAdminHydrated(): boolean {
  return useStoreHydrated(useAdminAuthStore);
}

export function useRequireAdmin(): boolean {
  const hydrated = useAdminHydrated();
  const token = useAdminAuthStore((s) => s.accessToken);
  return hydrated && !!token;
}
