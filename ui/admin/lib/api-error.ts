import { getApiErrorMessage as sharedGetApiErrorMessage, type ApiErrorOptions } from "@milesai/ui-shared/lib/api-error";

export type { ApiErrorOptions };

const API_ENV_VAR = "NEXT_PUBLIC_ADMIN_API_URL";

export function getApiErrorMessage(err: unknown, fallbackOrOptions?: string | ApiErrorOptions): string {
  const options = typeof fallbackOrOptions === "string" ? { fallback: fallbackOrOptions } : fallbackOrOptions;
  return sharedGetApiErrorMessage(err, { apiEnvVar: API_ENV_VAR, ...options });
}
