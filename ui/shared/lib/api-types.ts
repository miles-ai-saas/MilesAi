/**
 * 后端统一响应信封（两端共用）。
 *
 * 后端 `miles_common.response.ok` 恒返回 `{code, message, data, trace_id}`；
 * `code !== 0` 即业务失败，`data` 此时为 null。
 */

export interface ApiResponse<T> {
  code: number;
  message: string;
  /** 业务失败时后端返回 null，故这里保留可空；解包时由 `unwrap` 断言为非空。 */
  data: T | null;
  trace_id?: string;
}
