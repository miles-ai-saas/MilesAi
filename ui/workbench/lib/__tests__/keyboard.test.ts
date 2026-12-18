import { describe, expect, it } from "vitest";
import type { KeyboardEvent } from "react";

import { isImeComposing, isSubmitEnter } from "../keyboard";

function keyEvent(init: { key?: string; shiftKey?: boolean; isComposing?: boolean; keyCode?: number }): KeyboardEvent {
  return {
    key: init.key ?? "Enter",
    shiftKey: init.shiftKey ?? false,
    keyCode: init.keyCode ?? 13,
    nativeEvent: { isComposing: init.isComposing ?? false },
  } as unknown as KeyboardEvent;
}

describe("keyboard helpers", () => {
  it("普通 Enter 视为提交", () => {
    expect(isSubmitEnter(keyEvent({}))).toBe(true);
  });

  it("输入法组合态按 Enter 不触发提交", () => {
    expect(isImeComposing(keyEvent({ isComposing: true }))).toBe(true);
    expect(isSubmitEnter(keyEvent({ isComposing: true }))).toBe(false);
    // Safari 等浏览器仅通过 keyCode=229 标记组合态
    expect(isSubmitEnter(keyEvent({ keyCode: 229 }))).toBe(false);
  });

  it("非 Enter 键不触发提交", () => {
    expect(isSubmitEnter(keyEvent({ key: "a" }))).toBe(false);
  });

  it("requireNoShift 时 Shift+Enter 换行而非提交", () => {
    expect(isSubmitEnter(keyEvent({ shiftKey: true }), { requireNoShift: true })).toBe(false);
    expect(isSubmitEnter(keyEvent({}), { requireNoShift: true })).toBe(true);
  });
});
