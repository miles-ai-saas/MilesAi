"use client";

import type { ReactNode } from "react";

type Props = {
  active: boolean;
  onClick: () => void;
  label?: string;
  children?: ReactNode;
};

/** 筛选 Tab 芯片（支持 label 或 children） */
export function FilterChip({ active, onClick, label, children }: Props) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={`rounded-lg px-3 py-1.5 text-xs transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/30 focus-visible:ring-offset-1 ${
        active ? "bg-brand-light font-medium text-brand" : "text-ink-muted hover:bg-surface hover:text-ink"
      }`}
    >
      {children ?? label}
    </button>
  );
}
