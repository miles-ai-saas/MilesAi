/**
 * 统一解析后端/网络错误文案（链路 §2）。
 * `api` 响应拦截器与 `usePagedList`、表单 catch 均应使用 `getApiErrorMessage`。
 *
 * 实现已下沉 `@milesai/ui-shared/lib/api-error`（与 admin 共用），本文件只保留
 * 工作台口径：网络不可达提示里引用 `NEXT_PUBLIC_API_URL`。
 */

import { getApiErrorMessage as sharedGetApiErrorMessage, type ApiErrorOptions } from "@milesai/ui-shared/lib/api-error";

export type { ApiErrorOptions };

const API_ENV_VAR = "NEXT_PUBLIC_API_URL";

/** 兼容 `(err, "保存失败")` 与 `(err, { fallback, apiEnvVar })` 两种调用。 */
export function getApiErrorMessage(err: unknown, fallbackOrOptions?: string | ApiErrorOptions): string {
  const options: ApiErrorOptions =
    typeof fallbackOrOptions === "string" ? { fallback: fallbackOrOptions, apiEnvVar: API_ENV_VAR } : { apiEnvVar: API_ENV_VAR, ...fallbackOrOptions };
  return sharedGetApiErrorMessage(err, options);
}
