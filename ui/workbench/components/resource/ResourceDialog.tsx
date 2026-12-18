"use client";

/** 创建/编辑弹窗壳（链路 §3）：档位见 design.md §5.7；业务表单作为 children 传入。 */

import { useId, useRef } from "react";
import type { ReactNode } from "react";
import { useDialogEffects } from "@/hooks/use-dialog-effects";

type PanelSize = "md" | "lg" | "sheet" | "drawer" | "fullscreen";

/** 弹窗右上角关闭按钮：固定方形容器保证触控命中区，不随字号变形 */
const closeBtnClass =
  "inline-flex h-8 w-8 items-center justify-center rounded-lg text-ink-faint transition hover:bg-brand-light hover:text-brand focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/30 focus-visible:ring-offset-1";

type Props = {
  open: boolean;
  title: string;
  description?: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  /** md: 居中小窗；lg: 居中宽窗；sheet: 顶栏下铺满；drawer: 右侧滑出；fullscreen: 铺满视口 */
  size?: PanelSize;
  /** sheet / fullscreen 内容区最大宽度，默认 max-w-5xl */
  contentMaxWidth?: string;
};

function PanelChrome({
  title,
  description,
  titleId,
  descId,
  onClose,
  children,
  footer,
  contentMaxWidth = "max-w-5xl",
}: {
  title: string;
  description?: string;
  titleId: string;
  descId?: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  contentMaxWidth?: string;
}) {
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-4 py-4 sm:px-6">
        <div className="min-w-0">
          <h2 id={titleId} className="text-lg font-semibold text-ink">
            {title}
          </h2>
          {description && (
            <p id={descId} className="mt-1 text-sm text-ink-muted">
              {description}
            </p>
          )}
        </div>
        <button type="button" onClick={onClose} className={`${closeBtnClass} shrink-0`} aria-label="关闭">
          ✕
        </button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-5 sm:px-6 sm:py-6">
          <div className={`mx-auto w-full ${contentMaxWidth}`}>{children}</div>
        </div>
        {footer && (
          <footer className="shrink-0 border-t border-line bg-surface px-4 py-3 sm:px-6 sm:py-4">
            <div className={`mx-auto flex w-full flex-wrap items-center justify-end gap-2 ${contentMaxWidth}`}>{footer}</div>
          </footer>
        )}
      </div>
    </div>
  );
}

export function ResourceDialog({ open, title, description, onClose, children, footer, size = "md", contentMaxWidth = "max-w-5xl" }: Props) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const descId = description ? `${titleId}-desc` : undefined;
  useDialogEffects(open, onClose, dialogRef);

  if (!open) return null;

  const ariaProps = {
    role: "dialog" as const,
    "aria-modal": true,
    "aria-labelledby": titleId,
    "aria-describedby": descId,
    tabIndex: -1,
  };
  const focusClass = "outline-none";

  if (size === "sheet") {
    return (
      <div
        ref={dialogRef}
        {...ariaProps}
        className={`fixed inset-x-0 bottom-0 top-14 z-40 flex flex-col border-t border-line bg-surface shadow-panel ${focusClass}`}
      >
        <PanelChrome
          title={title}
          description={description}
          titleId={titleId}
          descId={descId}
          onClose={onClose}
          footer={footer}
          contentMaxWidth={contentMaxWidth}
        >
          {children}
        </PanelChrome>
      </div>
    );
  }

  if (size === "drawer") {
    return (
      <div className="fixed inset-0 z-50 flex justify-end" role="presentation">
        <button type="button" className="absolute inset-0 bg-ink/30" aria-label="关闭弹窗" onClick={onClose} />
        <div
          ref={dialogRef}
          {...ariaProps}
          className={`fixed bottom-0 right-0 top-14 z-10 flex w-full max-w-md flex-col border-l border-line bg-surface shadow-panel sm:max-w-[28rem] ${focusClass}`}
        >
          <PanelChrome title={title} description={description} titleId={titleId} descId={descId} onClose={onClose} footer={footer} contentMaxWidth="max-w-none">
            {children}
          </PanelChrome>
        </div>
      </div>
    );
  }

  if (size === "fullscreen") {
    return (
      <div ref={dialogRef} {...ariaProps} className={`fixed inset-0 z-50 flex flex-col bg-surface ${focusClass}`}>
        <PanelChrome
          title={title}
          description={description}
          titleId={titleId}
          descId={descId}
          onClose={onClose}
          footer={footer}
          contentMaxWidth={contentMaxWidth}
        >
          {children}
        </PanelChrome>
      </div>
    );
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-4">
      <button type="button" className="absolute inset-0 bg-ink/30" aria-label="关闭弹窗" onClick={onClose} />
      <div
        ref={dialogRef}
        {...ariaProps}
        className={`relative z-10 flex max-h-[90vh] w-full flex-col rounded-xl border border-line bg-surface p-4 shadow-panel sm:p-5 ${focusClass} ${
          size === "lg" ? "max-w-3xl" : "max-w-lg"
        }`}
      >
        <div className="mb-4 flex shrink-0 items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 id={titleId} className="text-lg font-semibold text-ink">
              {title}
            </h2>
            {description && (
              <p id={descId} className="mt-1 text-sm text-ink-muted">
                {description}
              </p>
            )}
          </div>
          <button type="button" onClick={onClose} className={`${closeBtnClass} shrink-0`} aria-label="关闭">
            ✕
          </button>
        </div>
        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto">{children}</div>
        {footer && <div className="mt-5 flex shrink-0 flex-wrap items-center justify-end gap-2">{footer}</div>}
      </div>
    </div>
  );
}
