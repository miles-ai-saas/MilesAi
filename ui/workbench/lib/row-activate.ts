import type React from "react";

/**
 * 整行可点击的表格行键盘激活：Enter / Space 等同点击。
 *
 * 只响应落在行本身上的按键，行内按钮 / 链接的键盘事件照常冒泡交给它们自己。
 */
export function rowActivation(onActivate: () => void) {
  return {
    tabIndex: 0,
    onKeyDown: (event: React.KeyboardEvent<HTMLTableRowElement>) => {
      if (event.target !== event.currentTarget) return;
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      onActivate();
    },
  };
}

/** 可点击行的统一聚焦样式（与 hover 同色系）。 */
export const CLICKABLE_ROW_CLASS =
  "cursor-pointer transition-colors hover:bg-surface-muted/40 focus-visible:bg-surface-muted/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand/40";
