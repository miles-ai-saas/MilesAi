/**
 * HTTP 客户端与请求原语（供各域 api 模块复用）。
 *
 * 实例由 `@milesai/ui-shared/lib/http-client` 工厂创建（与 admin 共用同一套
 * Bearer 注入、401 处理与信封解包）；本文件只负责注入工作台口径：
 * API 基址、token 来源、401 后的清态与跳转，并保留 `postWithTrace` 等本地原语。
 */

import { createHttpClient } from "@milesai/ui-shared/lib/http-client";

import type { ApiResponse } from "../types";
import { getAccessToken, redirectToLogin, useAuthStore } from "../auth-store";

const baseURL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1";

const client = createHttpClient({
  baseURL,
  apiEnvVar: "NEXT_PUBLIC_API_URL",
  getToken: getAccessToken,
  // 仅在「当前令牌」失效时触发（工厂内部已按请求头比对，旧令牌的迟到 401 不会走到这里）。
  onUnauthorized: () => {
    useAuthStore.getState().logout();
    redirectToLogin();
  },
});

export const http = client.http;
export const unwrap = client.unwrap;
export const get = client.get;
export const getPage = client.getPage;
export const post = client.post;
export const put = client.put;
export const patch = client.patch;

function readTraceId(headers: Record<string, unknown>, body: ApiResponse<unknown>): string | undefined {
  const fromHeader = headers["x-trace-id"];
  if (typeof fromHeader === "string" && fromHeader.trim()) return fromHeader.trim();
  if (typeof body.trace_id === "string" && body.trace_id.trim()) return body.trace_id.trim();
  return undefined;
}

/** POST 并把 trace_id 并进返回值（后端同时写响应头与信封，优先取头）。 */
export async function postWithTrace<T extends object>(url: string, data?: unknown): Promise<T & { trace_id?: string }> {
  const res = await http.post<ApiResponse<T>>(url, data);
  const payload = unwrap(res.data);
  const trace_id = readTraceId(res.headers as Record<string, unknown>, res.data);
  return trace_id ? { ...payload, trace_id } : payload;
}
