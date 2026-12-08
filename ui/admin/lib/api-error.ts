import { getApiErrorMessage as sharedGetApiErrorMessage, type ApiErrorOptions } from "@milesai/ui-shared/lib/api-error";

export type { ApiErrorOptions };

const API_ENV_VAR = "NEXT_PUBLIC_ADMIN_API_URL";

export function getApiErrorMessage(err: unknown, options?: ApiErrorOptions): string {
  return sharedGetApiErrorMessage(err, { apiEnvVar: API_ENV_VAR, ...options });
}
