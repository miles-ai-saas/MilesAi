"use client";

import { ResourceDialog } from "@/components/resource/ResourceDialog";
import type { KnowledgeBase } from "@/lib/types";

export function MediaAssetPromoteDialog({
  open,
  kbs,
  promoteKbId,
  busy,
  onKbChange,
  onClose,
  onConfirm,
}: {
  open: boolean;
  kbs: KnowledgeBase[];
  promoteKbId: string;
  busy: boolean;
  onKbChange: (id: string) => void;
  onClose: () => void;
  onConfirm: () => void;
}) {
  return (
    <ResourceDialog
      open={open}
      title="加入知识库"
      description="将复制文件到所选知识库并触发解析（占用存储配额）。"
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn-secondary text-sm" disabled={busy} onClick={onClose}>
            取消
          </button>
          <button type="button" className="btn-primary text-sm" disabled={busy || !promoteKbId} onClick={onConfirm}>
            {busy ? "处理中…" : "确认"}
          </button>
        </>
      }
    >
      <label className="block text-xs font-medium text-ink-muted">
        目标知识库
        <select className="input-field mt-1 w-full text-sm" value={promoteKbId} onChange={(e) => onKbChange(e.target.value)}>
          {kbs.map((kb) => (
            <option key={kb.id} value={kb.id}>
              {kb.name}
            </option>
          ))}
        </select>
      </label>
    </ResourceDialog>
  );
}
