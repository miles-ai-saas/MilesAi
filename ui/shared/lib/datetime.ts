/**
 * 日期时间展示（workbench / admin 共用）。
 *
 * 统一走显式 locale：`toLocaleString()` 不带参数时按**浏览器语言**渲染，
 * 同一个后台 zh-CN 用户看到 `2026/12/8 18:11:00`，en-US 用户看到
 * `12/8/2026, 6:11:00 PM` —— 同一个字段两种格式，日志表还会左右错位。
 *
 * 非法输入返回原字符串而非 "Invalid Date"：后端偶有脏数据，
 * 原样透出比伪造一个可读时间更容易定位问题。
 */

const DATETIME_LOCALE = "zh-CN";

export const EMPTY_DATETIME = "—";

function parse(iso: string): Date {
  return new Date(iso);
}

/** ISO 字符串 → `2026/12/8 18:11:00`；空值返回 `fallback`，非法值原样返回。 */
export function formatDateTime(iso: string | null | undefined, fallback: string = EMPTY_DATETIME): string {
  if (!iso) return fallback;
  const d = parse(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString(DATETIME_LOCALE);
}

/** ISO 字符串 → `2026/12/8`（仅日期）。 */
export function formatDate(iso: string | null | undefined, fallback: string = EMPTY_DATETIME): string {
  if (!iso) return fallback;
  const d = parse(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(DATETIME_LOCALE);
}

/** 毫秒时间戳 → `18:11`（仅时分，用于对话气泡）。 */
export function formatClockTime(ts: number, fallback: string = EMPTY_DATETIME): string {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return fallback;
  return d.toLocaleTimeString(DATETIME_LOCALE, { hour: "2-digit", minute: "2-digit" });
}
