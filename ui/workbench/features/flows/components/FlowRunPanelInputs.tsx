"use client";

import { isSubmitEnter } from "@/lib/keyboard";
import type { FlowRunPanelProps } from "@/features/flows/components/FlowRunPanel";
import { useFlowRunPanelMedia } from "@/features/flows/hooks/use-flow-run-panel-media";

/**
 * 调试面板的输入区：知识库多选、query、附图。
 *
 * 从 `FlowRunPanelSections` 拆出：它自带上传/预览状态与键盘提交，
 * 与下面的步骤、产物、报错渲染没有耦合。
 */
export function FlowRunPanelInputs({
  flowId,
  kbs,
  selectedKbIds,
  onKbIdsChange,
  query,
  onQueryChange,
  onRun,
  busy,
  runBusyLabel,
  generativeHint,
  generativePollMsg,
  generativeProgressPercent,
  onCancelGenerativeJobs,
  canCancelGenerative,
  pendingMedia,
  onPendingMediaChange,
  canRun,
}: Pick<
  FlowRunPanelProps,
  | "flowId"
  | "kbs"
  | "selectedKbIds"
  | "onKbIdsChange"
  | "query"
  | "onQueryChange"
  | "onRun"
  | "busy"
  | "runBusyLabel"
  | "generativeHint"
  | "generativePollMsg"
  | "generativeProgressPercent"
  | "onCancelGenerativeJobs"
  | "canCancelGenerative"
  | "pendingMedia"
  | "onPendingMediaChange"
> & { canRun: boolean }) {
  const { uploadingMedia, uploadError, clearUploadError, fileInputRef, onPickImages, removePending } = useFlowRunPanelMedia(
    pendingMedia ?? [],
    onPendingMediaChange,
    flowId,
  );

  const toggleKb = (id: string) => {
    if (selectedKbIds.includes(id)) {
      onKbIdsChange(selectedKbIds.filter((x) => x !== id));
    } else {
      onKbIdsChange([...selectedKbIds, id]);
    }
  };

  return (
    <div className="grid shrink-0 gap-3 border-b border-line px-3 py-3 sm:grid-cols-[1fr_minmax(12rem,20rem)] sm:items-end">
      <div className="min-w-0">
        <p className="mb-1.5 text-xs font-medium text-ink-muted">
          调试知识库
          <span className="ml-1 font-normal text-ink-faint">（未在节点指定 kb_id 时注入）</span>
        </p>
        <div className="flex max-h-24 flex-wrap gap-1.5 overflow-y-auto rounded-lg border border-line bg-surface-muted p-2">
          {kbs.length === 0 ? (
            <span className="text-xs text-ink-faint">暂无知识库</span>
          ) : (
            kbs.map((kb) => {
              const on = selectedKbIds.includes(kb.id);
              return (
                <button
                  key={kb.id}
                  type="button"
                  onClick={() => toggleKb(kb.id)}
                  className={`rounded-md border px-2 py-1 text-xs transition ${
                    on ? "border-brand bg-brand-light text-brand" : "border-line bg-surface text-ink-muted hover:border-brand/40"
                  }`}
                >
                  {kb.name}
                </button>
              );
            })
          )}
        </div>
      </div>
      <div className="min-w-0 space-y-2">
        <label className="block text-xs font-medium text-ink-muted">测试问题 (query)</label>
        {generativeHint && !busy ? (
          <p className="rounded-lg border border-amber-200/80 bg-amber-50/90 px-2.5 py-1.5 text-xs leading-relaxed text-amber-900">{generativeHint}</p>
        ) : null}
        {generativeHint && busy ? <p className="text-xs leading-relaxed text-amber-800">{runBusyLabel}</p> : null}
        {generativePollMsg ? (
          <div className="rounded-lg border border-amber-200/80 bg-amber-50/90 px-2.5 py-1.5 text-xs text-amber-900">
            <div className="flex items-center justify-between gap-2">
              <span>{generativePollMsg}</span>
              {canCancelGenerative && onCancelGenerativeJobs ? (
                <button type="button" className="btn-sm-ghost shrink-0 !px-1.5 text-xs" onClick={onCancelGenerativeJobs}>
                  取消
                </button>
              ) : null}
            </div>
            {generativeProgressPercent != null ? (
              <div className="mt-1.5 h-1 overflow-hidden rounded-full bg-amber-200/60">
                <div className="h-full rounded-full bg-amber-600 transition-all" style={{ width: `${generativeProgressPercent}%` }} />
              </div>
            ) : null}
          </div>
        ) : null}
        {pendingMedia && pendingMedia.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {pendingMedia.map((m) => (
              <div key={m.attachment_id} className="relative">
                <img src={m.local_preview} alt={m.filename ?? "附图"} className="h-14 w-14 rounded-lg object-cover ring-1 ring-line" />
                <button
                  type="button"
                  className="absolute -right-1 -top-1 flex h-5 w-5 items-center justify-center rounded-full bg-ink text-xs text-surface"
                  aria-label="移除"
                  onClick={() => removePending(m.attachment_id)}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        )}
        {uploadError ? (
          <p className="flex items-center justify-between gap-2 rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700" role="alert">
            <span className="min-w-0 flex-1">{uploadError}</span>
            <button type="button" className="btn-compact" onClick={clearUploadError}>
              知道了
            </button>
          </p>
        ) : null}
        <div className="flex gap-2">
          <input
            ref={fileInputRef}
            type="file"
            accept="image/jpeg,image/png,image/webp"
            multiple
            className="hidden"
            onChange={(e) => void onPickImages(e.target.files)}
          />
          <button
            type="button"
            className="btn-sm-outline shrink-0"
            disabled={busy || uploadingMedia || !onPendingMediaChange}
            onClick={() => fileInputRef.current?.click()}
          >
            {uploadingMedia ? "上传…" : "图片"}
          </button>
          <input
            className="input-field min-w-0 flex-1"
            value={query}
            onChange={(e) => onQueryChange(e.target.value)}
            placeholder="输入问题或附图后运行"
            aria-label="运行问题"
            onKeyDown={(e) => {
              if (isSubmitEnter(e, { requireNoShift: true }) && canRun) {
                e.preventDefault();
                onRun?.();
              }
            }}
          />
          {onRun && (
            <button type="button" className="btn-primary hidden shrink-0 sm:inline-flex" disabled={!canRun} onClick={onRun}>
              {busy ? runBusyLabel : "运行"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
