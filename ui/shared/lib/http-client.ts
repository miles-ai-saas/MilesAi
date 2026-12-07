/**
 * 两端共用的 axios 客户端工厂。
 *
 * 抽出这层的动因：workbench / admin 各自维护一份 `axios.create` + Bearer 注入 +
 * 401 登出 + `{code, message, data}` 解包，两份独立演化后行为必然分叉 ——
 * 「旧令牌迟到的并发 401 不该踢掉新登录」这类修复只在一端做过。
 *
 * 各端只需提供「token 从哪来」「401 后做什么」。
 */

import axios, { type AxiosInstance, type AxiosRequestConfig } from "axios";

import { getApiErrorMessage, type ApiErrorOptions } from "./api-error";
import type { ApiResponse } from "./api-types";
import { normalizePageResult, type PageResult } from "./pagination";

/**
 * 从这里转出 axios 关键类型：ui-shared 独立安装依赖、持有自己的 axios 副本，
 * 调用方若从自己包里的 axios 取类型会因「同名不同类型」而不兼容。
 */
export type { AxiosAdapter, InternalAxiosRequestConfig } from "axios";
export type { AxiosInstance, AxiosRequestConfig };

export interface HttpClientOptions {
  /** API 基址，通常由 `NEXT_PUBLIC_*` 环境变量给出。 */
  baseURL: string;
  /** 同步读当前访问令牌（需兼容 zustand persist 水合前）。 */
  getToken: () => string | null;
  /** 401 且有令牌时的处理；默认只做「抛错」，清态与跳转由各端注入。 */
  onUnauthorized?: (error: unknown) => void;
  /** 额外请求头（如多面 API 的 `X-*-Id`）；抛错不应影响请求发出。 */
  extraHeaders?: () => Record<string, string> | null | undefined;
  /** 网络不可达提示里引用的环境变量名。 */
  apiEnvVar?: string;
  timeout?: number;
}

export interface HttpClient {
  /** 底层 axios 实例（需要 blob / 自定义 config 时直接用）。 */
  http: AxiosInstance;
  unwrap: <T>(body: ApiResponse<T>) => T;
  get: <T>(url: string, config?: AxiosRequestConfig) => Promise<T>;
  /** 列表端点：兼容后端分页字段漂移（items/list/records）。 */
  getPage: <T>(url: string, config?: AxiosRequestConfig) => Promise<PageResult<T>>;
  post: <T>(url: string, data?: unknown, config?: AxiosRequestConfig) => Promise<T>;
  put: <T>(url: string, data?: unknown, config?: AxiosRequestConfig) => Promise<T>;
  patch: <T>(url: string, data?: unknown, config?: AxiosRequestConfig) => Promise<T>;
  del: <T = unknown>(url: string, config?: AxiosRequestConfig) => Promise<T>;
}

/** 解析 `Bearer xxx` 中的令牌，用于判断 401 是否由「当前令牌」引起。 */
function bearerFromConfig(headers: unknown): string | null {
  if (!headers || typeof headers !== "object") return null;
  const row = headers as { Authorization?: unknown; authorization?: unknown };
  const raw = row.Authorization ?? row.authorization;
  if (typeof raw !== "string") return null;
  const matched = /^Bearer\s+(.+)$/i.exec(raw.trim());
  return matched?.[1]?.trim() || null;
}

export function createHttpClient(options: HttpClientOptions): HttpClient {
  const { baseURL, getToken, onUnauthorized, extraHeaders, apiEnvVar, timeout = 120000 } = options;

  const errorOptions: ApiErrorOptions = { apiEnvVar };
  const client = axios.create({ baseURL, timeout });

  client.interceptors.request.use((config) => {
    const token = getToken();
    if (token) config.headers.Authorization = `Bearer ${token}`;

    const extra = extraHeaders?.();
    if (extra) {
      for (const [name, value] of Object.entries(extra)) {
        if (value) config.headers[name] = value;
      }
    }
    return config;
  });

  client.interceptors.response.use(
    (res) => res,
    (err) => {
      const status = err.response?.status;
      // 仅当失败请求携带的正是「当前令牌」时才登出：登录成功后，用旧令牌发出的请求
      // 迟到返回 401，不应把新会话冲掉。两端此前都在这里无条件登出。
      // 令牌为空（如登录接口本身 401）时不登出，避免登录失败把页面刷掉。
      if (status === 401 && typeof window !== "undefined") {
        const sent = bearerFromConfig(err.config?.headers);
        const current = getToken();
        const isStaleToken = !!sent && !!current && sent !== current;
        if (!isStaleToken && current) onUnauthorized?.(err);
      }
      return Promise.reject(new Error(getApiErrorMessage(err, errorOptions)));
    },
  );

  function unwrap<T>(body: ApiResponse<T>): T {
    if (body.code !== 0) {
      throw new Error(body.message || "请求失败");
    }
    return body.data as T;
  }

  // 用闭包而非 `this.get`：调用方常解构使用（`const { get, post } = client`），
  // 对象方法里引 `this` 会在解构后丢失绑定。
  async function get<T>(url: string, config?: AxiosRequestConfig): Promise<T> {
    return unwrap((await client.get<ApiResponse<T>>(url, config)).data);
  }

  return {
    http: client,
    unwrap,
    get,
    async getPage<T>(url: string, config?: AxiosRequestConfig): Promise<PageResult<T>> {
      const raw = await get<PageResult<T> | T[]>(url, config);
      return normalizePageResult<T>(raw);
    },
    async post<T>(url: string, data?: unknown, config?: AxiosRequestConfig): Promise<T> {
      return unwrap((await client.post<ApiResponse<T>>(url, data, config)).data);
    },
    async put<T>(url: string, data?: unknown, config?: AxiosRequestConfig): Promise<T> {
      return unwrap((await client.put<ApiResponse<T>>(url, data, config)).data);
    },
    async patch<T>(url: string, data?: unknown, config?: AxiosRequestConfig): Promise<T> {
      return unwrap((await client.patch<ApiResponse<T>>(url, data, config)).data);
    },
    async del<T = unknown>(url: string, config?: AxiosRequestConfig): Promise<T> {
      return unwrap((await client.delete<ApiResponse<T>>(url, config)).data);
    },
  };
}
