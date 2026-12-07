/**
 * 运营端通用类型。`ApiResponse` 与 `PageResult` 已下沉 `@milesai/ui-shared`，
 * 与 workbench 共用同一份声明（此前两端各写一遍，`trace_id` 字段已经分叉过）。
 */

export type { ApiResponse } from "@milesai/ui-shared/lib/api-types";
export type { PageResult } from "@milesai/ui-shared/lib/pagination";
