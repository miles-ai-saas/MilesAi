import { describe, expect, it } from "vitest";

import { EMPTY_DATETIME, formatClockTime, formatDate, formatDateTime } from "@milesai/ui-shared/lib/datetime";

/**
 * 断言用固定时间戳 + 显式 locale，避免依赖机器时区：
 * 2026-12-08T10:11:00Z 在 UTC+8 是 18:11。
 */
const ISO = "2026-12-08T10:11:00Z";

describe("formatDateTime", () => {
  it("按 zh-CN 渲染，不随浏览器语言漂移", () => {
    // 关键点：结果里出现中文日期格式的斜杠与 24 小时制，而非 en-US 的 AM/PM
    const out = formatDateTime(ISO);
    expect(out).toMatch(/^\d{4}\/\d{1,2}\/\d{1,2}\s\d{1,2}:\d{2}:\d{2}$/);
    expect(out).not.toMatch(/AM|PM/i);
  });

  it("空值返回破折号", () => {
    expect(formatDateTime(null)).toBe(EMPTY_DATETIME);
    expect(formatDateTime(undefined)).toBe(EMPTY_DATETIME);
    expect(formatDateTime("")).toBe(EMPTY_DATETIME);
    expect(formatDateTime(null, "未开始")).toBe("未开始");
  });

  it("非法值原样返回，不伪造可读时间", () => {
    expect(formatDateTime("not-a-date")).toBe("not-a-date");
  });
});

describe("formatDate", () => {
  it("只输出日期部分", () => {
    expect(formatDate(ISO)).toMatch(/^\d{4}\/\d{1,2}\/\d{1,2}$/);
  });

  it("空值与非法值按同一策略处理", () => {
    expect(formatDate(null)).toBe(EMPTY_DATETIME);
    expect(formatDate("nope")).toBe("nope");
  });
});

describe("formatClockTime", () => {
  it("输出两位时分", () => {
    expect(formatClockTime(Date.parse(ISO))).toMatch(/^\d{2}:\d{2}$/);
  });

  it("无效时间戳返回破折号", () => {
    expect(formatClockTime(Number.NaN)).toBe(EMPTY_DATETIME);
  });
});
