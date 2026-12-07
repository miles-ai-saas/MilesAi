/**
 * 统一解析后端 / 网络错误文案（两端共用）。
 *
 * 响应拦截器、列表 hook、表单 catch 都应走 `getApiErrorMessage`，不要各自读
 * `err.response.data.message` —— 后端错误形状有 `message`、`detail` 字符串、
 * `detail` 数组（Pydantic 校验）三种，分散处理必然漂移。
 */

import { isAxiosError } from "axios";

type ErrorBody = {
  message?: unknown;
  detail?: unknown;
  code?: unknown;
};

export interface ApiErrorOptions {
  /** 未能解析出后端文案时的兜底（默认「请求失败」）。 */
  fallback?: string;
  /**
   * 网络不可达提示里引用的环境变量名，例如 `NEXT_PUBLIC_ADMIN_API_URL`。
   * 两端 API 基址变量不同，拼死文案会让用户去改错配置项。
   */
  apiEnvVar?: string;
}

const DEFAULT_FALLBACK = "请求失败";

const VALIDATION_PREFIXES = ["Value error, ", "Assertion failed, "];

function stripValidationPrefix(msg: string): string {
  for (const prefix of VALIDATION_PREFIXES) {
    if (msg.startsWith(prefix)) return msg.slice(prefix.length);
  }
  return msg;
}

/** Pydantic `detail` 可能是字符串，也可能是 `[{msg, loc}]` 数组。 */
function messageFromDetail(detail: unknown): string | null {
  if (typeof detail === "string" && detail.trim()) {
    return stripValidationPrefix(detail.trim());
  }
  if (Array.isArray(detail)) {
    const first = detail[0];
    if (first && typeof first === "object") {
      const row = first as { msg?: unknown; loc?: unknown };
      const msg = typeof row.msg === "string" && row.msg.trim() ? stripValidationPrefix(row.msg.trim()) : "";
      if (!msg) return null;
      // loc 首段是参数来源（body/query/path），对用户无意义，去掉后拼字段路径。
      const loc = Array.isArray(row.loc) ? row.loc.filter((x) => x !== "body" && x !== "query" && x !== "path").join(".") : "";
      return loc ? `${loc}: ${msg}` : msg;
    }
  }
  return null;
}

function messageFromResponseData(data: unknown): string | null {
  if (!data) return null;
  if (typeof data === "string" && data.trim()) return data.trim();
  if (typeof data !== "object") return null;

  const body = data as ErrorBody;
  if (typeof body.message === "string" && body.message.trim()) {
    return stripValidationPrefix(body.message.trim());
  }
  return messageFromDetail(body.detail);
}

function networkFallback(err: { message?: string; code?: string }, apiEnvVar?: string): string | null {
  const msg = err.message?.trim() ?? "";
  if (msg === "Network Error" || err.code === "ERR_NETWORK") {
    return apiEnvVar ? `无法连接 API 服务，请确认后端已启动且 ${apiEnvVar} 配置正确` : "无法连接 API 服务，请确认后端已启动且 API 地址配置正确";
  }
  if (err.code === "ECONNABORTED" || msg.toLowerCase().includes("timeout")) {
    return "请求超时，请稍后重试";
  }
  return null;
}

/** 兼容旧签名 `(err, "保存失败")` 与新的 `(err, { fallback, apiEnvVar })`。 */
function normalizeOptions(fallbackOrOptions?: string | ApiErrorOptions): ApiErrorOptions {
  if (typeof fallbackOrOptions === "string") return { fallback: fallbackOrOptions };
  return fallbackOrOptions ?? {};
}

/**
 * 从 axios / 业务异常中提取可展示文案。
 *
 * 优先级：后端 `message` → 后端 `detail` → 网络 / 超时提示 → HTTP 状态码 → 兜底。
 */
export function getApiErrorMessage(err: unknown, fallbackOrOptions?: string | ApiErrorOptions): string {
  const { fallback = DEFAULT_FALLBACK, apiEnvVar } = normalizeOptions(fallbackOrOptions);

  if (isAxiosError(err)) {
    const fromBody = messageFromResponseData(err.response?.data);
    if (fromBody) return fromBody;

    const net = networkFallback(err, apiEnvVar);
    if (net) return net;

    if (err.response?.status) {
      return `请求失败（HTTP ${err.response.status}）`;
    }
    return err.message?.trim() || fallback;
  }

  if (err instanceof Error && err.message.trim()) {
    const net = networkFallback(err, apiEnvVar);
    if (net) return net;
    return stripValidationPrefix(err.message.trim());
  }

  return fallback;
}
