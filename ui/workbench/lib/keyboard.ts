import type { KeyboardEvent } from "react";

/** 中文等输入法组合态下按 Enter 是在选字 / 上屏，不应触发表单提交、发送或失焦。 */
export function isImeComposing(event: KeyboardEvent): boolean {
  return event.nativeEvent.isComposing || event.keyCode === 229;
}

/** 是否应把本次按键当作「Enter 提交」处理。 */
export function isSubmitEnter(event: KeyboardEvent, options?: { requireNoShift?: boolean }): boolean {
  if (event.key !== "Enter" || isImeComposing(event)) return false;
  if (options?.requireNoShift && event.shiftKey) return false;
  return true;
}
