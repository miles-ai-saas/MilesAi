"use client";

import Link from "next/link";
import { useState } from "react";
import { ChatArtifactMedia } from "@/features/agents";
import type { FlowRunPanelProps } from "@/features/flows/components/FlowRunPanel";

type FlowStep = Record<string, unknown>;
type StepRecord = Record<string, unknown>;

export type FlowCompileErrorDetail = {
  code: string;
  message: string;
  node_id?: string | null;
};

function stepOutputLine(s: FlowStep): string {
  const art = s.artifact;
  if (art && typeof art === "object") {
    const kind = (art as Record<string, unknown>).kind;
    const id = (art as Record<string, unknown>).attachment_id;
    if (kind === "image" || kind === "video") {
      const short = typeof id === "string" && id.length > 8 ? `${id.slice(0, 8)}…` : id;
      return `\n  → 已生成${kind === "video" ? "视频" : "图片"}（${short}，见上方预览）`;
    }
  }
  const childSteps = s.child_steps;
  if (Array.isArray(childSteps) && childSteps.length > 0) {
    const count = typeof s.child_step_count === "number" ? s.child_step_count : childSteps.length;
    return `\n  → 子流程 ${String(s.child_flow_id ?? "").slice(0, 8)}… · ${count} 步（摘要 ${childSteps.length} 条）`;
  }
  return s.output_preview ? `\n  ${s.output_preview}` : "";
}

export function formatFlowSteps(steps: FlowStep[]): string {
  return steps
    .map((s, i) => {
      const t = String(s.type ?? "step");
      const nid = s.node_id ? ` · ${s.node_id}` : "";
      const nt = s.node_type ? ` (${s.node_type})` : "";
      return `${i + 1}. [${t}]${nid}${nt}${stepOutputLine(s)}`;
    })
    .join("\n");
}

export type FlowRunArtifact = {
  attachmentId: string;
  kind: "image" | "video";
  mimeType?: string | null;
  nodeId?: string;
  nodeType?: string;
  label?: string;
};

function pushArtifact(out: FlowRunArtifact[], seen: Set<string>, item: FlowRunArtifact) {
  const key = `${item.kind}:${item.attachmentId}`;
  if (seen.has(key)) return;
  seen.add(key);
  out.push(item);
}

function artifactFromDict(raw: Record<string, unknown>, meta: { nodeId?: string; nodeType?: string }): FlowRunArtifact | null {
  const id = raw.attachment_id;
  const kind = raw.kind;
  if (typeof id !== "string" || (kind !== "image" && kind !== "video")) {
    return null;
  }
  const nodeType = meta.nodeType;
  const nodeId = meta.nodeId;
  const label = nodeType && nodeId ? `${nodeType} · ${nodeId.length > 8 ? `${nodeId.slice(0, 8)}…` : nodeId}` : nodeType;
  return {
    attachmentId: id,
    kind,
    mimeType: typeof raw.mime_type === "string" ? raw.mime_type : null,
    nodeId,
    nodeType,
    label,
  };
}

function parsePreviewArtifact(preview: string): FlowRunArtifact | null {
  const idMatch = preview.match(/['"]attachment_id['"]\s*:\s*['"]([^'"]+)['"]/);
  const kindMatch = preview.match(/['"]kind['"]\s*:\s*['"](image|video)['"]/);
  if (!idMatch || !kindMatch) return null;
  const mimeMatch = preview.match(/['"]mime_type['"]\s*:\s*['"]([^'"]+)['"]/);
  return {
    attachmentId: idMatch[1],
    kind: kindMatch[1] as "image" | "video",
    mimeType: mimeMatch?.[1] ?? null,
  };
}

export function extractFlowRunArtifacts(steps: StepRecord[] | undefined | null): FlowRunArtifact[] {
  if (!steps?.length) return [];

  const out: FlowRunArtifact[] = [];
  const seen = new Set<string>();

  for (const s of steps) {
    const nodeId = typeof s.node_id === "string" ? s.node_id : undefined;
    const nodeType = typeof s.node_type === "string" ? s.node_type : undefined;
    const meta = { nodeId, nodeType };

    const single = s.artifact;
    if (single && typeof single === "object") {
      const item = artifactFromDict(single as Record<string, unknown>, meta);
      if (item) pushArtifact(out, seen, item);
    }

    const many = s.artifacts;
    if (Array.isArray(many)) {
      for (const raw of many) {
        if (raw && typeof raw === "object") {
          const item = artifactFromDict(raw as Record<string, unknown>, meta);
          if (item) pushArtifact(out, seen, item);
        }
      }
    }

    if (!single && typeof s.output_preview === "string") {
      const fromPreview = parsePreviewArtifact(s.output_preview);
      if (fromPreview) {
        pushArtifact(out, seen, {
          ...fromPreview,
          ...meta,
          label: nodeType && nodeId ? `${nodeType} · ${nodeId.slice(0, 8)}…` : nodeType,
        });
      }
    }
  }

  return out;
}

function FlowRunArtifactsPreview({ artifacts }: { artifacts: FlowRunArtifact[] }) {
  if (!artifacts.length) return null;

  return (
    <div className="shrink-0 border-b border-line px-4 py-3">
      <div className="mb-3 flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-ink-muted">
          生成物预览
          <span className="ml-1 font-normal text-ink-faint">({artifacts.length})</span>
        </span>
        <Link href="/workbench/media-assets" className="text-xs text-brand hover:underline">
          打开生成素材库
        </Link>
      </div>
      <div className="flex max-h-[420px] flex-wrap gap-4 overflow-y-auto">
        {artifacts.map((a) => (
          <div key={`${a.kind}-${a.attachmentId}`} className="flex flex-col items-center rounded-lg bg-surface-subtle p-3">
            {a.label && <p className="mb-2 max-w-[16rem] truncate text-xs text-ink-faint">{a.label}</p>}
            <ChatArtifactMedia kind={a.kind} attachmentId={a.attachmentId} mimeType={a.mimeType} caption={a.kind === "image" ? "流程生图" : "流程生视频"} />
          </div>
        ))}
      </div>
    </div>
  );
}

export function FlowRunPanelCollapsedBar({
  onToggleCollapsed,
  hasArtifacts,
  hasOutput,
  hasSteps,
}: {
  onToggleCollapsed?: () => void;
  hasArtifacts: boolean;
  hasOutput: boolean;
  hasSteps: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onToggleCollapsed}
      className="flex w-full shrink-0 items-center justify-between border-t border-line bg-surface px-4 py-1.5 text-left text-sm text-ink-muted hover:bg-surface-muted"
    >
      <span>展开调试面板</span>
      <span className="text-xs text-ink-faint">{hasArtifacts ? "有生成物" : hasOutput ? "有输出" : hasSteps ? "有步骤" : "配置 KB 与 query 后运行"}</span>
    </button>
  );
}

export function FlowRunPanelErrors({
  runState,
  onSelectCompileNode,
}: {
  runState: FlowRunPanelProps["runState"];
  onSelectCompileNode?: (nodeId: string) => void;
}) {
  const hasErrors = (runState?.compileErrorDetails?.length ?? 0) > 0 || Boolean(runState?.error);
  if (!hasErrors && !runState?.compileInfo) return null;

  return (
    <div className="shrink-0 border-b border-line px-3 py-2">
      {runState?.compileErrorDetails && runState.compileErrorDetails.length > 0 ? (
        <ul className="max-h-20 space-y-1 overflow-y-auto text-xs text-rose-700">
          {runState.compileErrorDetails.map((e, i) => (
            <li key={`${e.code}-${i}`}>
              {e.node_id && onSelectCompileNode ? (
                <button type="button" className="text-left hover:underline" onClick={() => onSelectCompileNode(e.node_id!)}>
                  [{e.node_id}] {e.message}
                </button>
              ) : (
                <span>
                  {e.node_id ? `[${e.node_id}] ` : ""}
                  {e.message}
                </span>
              )}
            </li>
          ))}
        </ul>
      ) : (
        runState?.compileInfo && <p className="text-xs leading-relaxed text-ink-muted whitespace-pre-wrap">{runState.compileInfo}</p>
      )}
      {runState?.error && (
        <p className="mt-1 text-xs text-rose-600" role="alert">
          {runState.error}
        </p>
      )}
    </div>
  );
}

type ResultTab = "steps" | "output";

export function FlowRunPanelResults({
  runState,
  runArtifacts,
}: {
  runState: FlowRunPanelProps["runState"];
  runArtifacts: ReturnType<typeof extractFlowRunArtifacts>;
}) {
  const [tab, setTab] = useState<ResultTab>("output");

  const hasSteps = (runState?.steps?.length ?? 0) > 0;
  const hasOutput = Boolean(runState?.output);
  const hasArtifacts = runArtifacts.length > 0;

  return (
    <>
      {hasArtifacts && <FlowRunArtifactsPreview artifacts={runArtifacts} />}
      <div className="flex min-h-0 flex-1 flex-col">
        <div className="flex shrink-0 gap-1 border-b border-line px-3 pt-2">
          <button
            type="button"
            className={`rounded-t-md px-3 py-1.5 text-xs font-medium ${tab === "output" ? "bg-surface-muted text-brand" : "text-ink-muted hover:text-ink"}`}
            onClick={() => setTab("output")}
          >
            输出
            {(hasOutput || hasArtifacts) && <span className="ml-1 text-ink-faint">●</span>}
          </button>
          <button
            type="button"
            className={`rounded-t-md px-3 py-1.5 text-xs font-medium ${tab === "steps" ? "bg-surface-muted text-brand" : "text-ink-muted hover:text-ink"}`}
            onClick={() => setTab("steps")}
          >
            执行步骤
            {hasSteps && <span className="ml-1 text-ink-faint">●</span>}
          </button>
        </div>
        <pre className="min-h-[80px] flex-1 overflow-auto bg-surface-muted px-3 py-2 font-mono text-xs leading-relaxed text-ink">
          {tab === "output" ? runState?.output || "运行后展示最终输出" : runState?.steps?.length ? formatFlowSteps(runState.steps) : "运行后展示逐步 steps"}
        </pre>
      </div>
    </>
  );
}
