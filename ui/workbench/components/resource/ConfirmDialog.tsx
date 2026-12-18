"use client";

/** 轻量确认弹窗；状态机由 `useConfirmAction` 驱动（链路 §3）。 */

import type { ReactNode } from "react";
import { ResourceDialog } from "@/components/resource/ResourceDialog";

type Props = {
  open: boolean;
  title: string;
  description?: string;
  message?: ReactNode;
  children?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  destructive?: boolean;
  loading?: boolean;
  /** 确认回调失败时的原因：显示在弹窗内并按 alert 播报，弹窗保持打开以便重试 */
  error?: string | null;
  onClose: () => void;
  onConfirm: () => void;
};

export function ConfirmDialog({
  open,
  title,
  description,
  message,
  children,
  confirmLabel = "确认",
  cancelLabel = "取消",
  destructive = false,
  loading = false,
  error = null,
  onClose,
  onConfirm,
}: Props) {
  const body = children ?? (message ? <p className="text-sm text-ink">{message}</p> : null);

  return (
    <ResourceDialog
      open={open}
      title={title}
      description={description}
      onClose={() => {
        if (!loading) onClose();
      }}
      footer={
        <>
          <button type="button" className="btn-secondary" disabled={loading} onClick={onClose}>
            {cancelLabel}
          </button>
          <button type="button" className={destructive ? "btn-danger" : "btn-primary"} disabled={loading} onClick={onConfirm}>
            {loading ? "处理中…" : confirmLabel}
          </button>
        </>
      }
    >
      {body}
      {error ? (
        <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {error}
        </p>
      ) : null}
    </ResourceDialog>
  );
}
