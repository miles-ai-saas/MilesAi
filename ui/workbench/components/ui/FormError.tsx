"use client";

import { useEffect, useRef } from "react";

type Props = {
  message: string;
  /** 供字段 `aria-describedby` 引用 */
  id?: string;
  size?: "sm" | "md";
  className?: string;
};

/**
 * 弹窗表单级错误提示。
 *
 * 与 `InlineError` 的差别：错误出现或内容变化时把焦点移到提示本身。
 * 弹窗内容较长、用户已经滚到底部点保存时，校验失败也能立刻看到并听到错误，
 * 不用自己在表单里找红字。
 */
export function FormError({ message, id, size = "sm", className = "" }: Props) {
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!message) return;
    ref.current?.focus({ preventScroll: false });
  }, [message]);

  return (
    <div
      ref={ref}
      id={id}
      tabIndex={-1}
      role="alert"
      className={`flex flex-wrap items-center justify-between gap-2 rounded-lg bg-rose-50 px-3 py-2 text-rose-700 outline-none focus-visible:ring-2 focus-visible:ring-rose-300 ${
        size === "sm" ? "text-xs" : "text-sm"
      } ${className}`.trim()}
    >
      <span className="min-w-0 flex-1">{message}</span>
    </div>
  );
}
