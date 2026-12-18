"use client";

/**
 * 危险操作二次确认（链路 §3）：`requestConfirm` 打开 `ConfirmDialog`，`onConfirm` 内调 api 后关窗。
 * 页面 JSX 末尾渲染 `{confirmDialog}`。
 */

import { useCallback, useState, type ReactNode } from "react";
import { ConfirmDialog } from "@/components/resource/ConfirmDialog";
import { getApiErrorMessage } from "@/lib/api-error";

export type ConfirmRequest = {
  title: string;
  description?: string;
  message?: ReactNode;
  children?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  destructive?: boolean;
  onConfirm: () => void | Promise<void>;
};

export function useConfirmAction() {
  const [state, setState] = useState<ConfirmRequest | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const requestConfirm = useCallback((req: ConfirmRequest) => {
    setError(null);
    setState(req);
  }, []);

  const close = useCallback(() => {
    if (loading) return;
    setError(null);
    setState(null);
  }, [loading]);

  const handleConfirm = useCallback(async () => {
    if (!state) return;
    setLoading(true);
    setError(null);
    try {
      await state.onConfirm();
      setState(null);
    } catch (e) {
      // 操作失败时保留弹窗并在窗内提示原因：此前未捕获会让拒绝静默冒泡、弹窗停住却没有反馈
      setError(getApiErrorMessage(e, "操作失败，请稍后重试"));
    } finally {
      setLoading(false);
    }
  }, [state]);

  const confirmDialog = (
    <ConfirmDialog
      open={state !== null}
      title={state?.title ?? ""}
      description={state?.description}
      message={state?.message}
      confirmLabel={state?.confirmLabel}
      cancelLabel={state?.cancelLabel}
      destructive={state?.destructive}
      error={error}
      loading={loading}
      onClose={close}
      onConfirm={handleConfirm}
    >
      {state?.children}
    </ConfirmDialog>
  );

  return { requestConfirm, confirmDialog };
}
