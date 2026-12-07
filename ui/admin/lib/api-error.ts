import { getApiErrorMessage as sharedGetApiErrorMessage, type ApiErrorOptions } from "@milesai/ui-shared/lib/api-error";

export type { ApiErrorOptions };

const API_ENV_VAR = "NEXT_PUBLIC_ADMIN_API_URL";

/** 兼容 `(err, "保存失败")` 与 `(err, { fallback, apiEnvVar })` 两种调用。 */
export function getApiErrorMessage(err: unknown, fallbackOrOptions?: string | ApiErrorOptions): string {
  const options: ApiErrorOptions =
    typeof fallbackOrOptions === "string" ? { fallback: fallbackOrOptions, apiEnvVar: API_ENV_VAR } : { apiEnvVar: API_ENV_VAR, ...fallbackOrOptions };
  return sharedGetApiErrorMessage(err, options);
}
