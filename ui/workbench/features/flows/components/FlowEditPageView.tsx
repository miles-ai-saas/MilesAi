"use client";

/**
 * 流程画布编辑视图（链路 §6）：graph、属性面板、调试运行。
 *
 * 从 `app/workbench/flows/edit/detail-content.tsx` 移入 —— 原位置属「页面目录里放业务组件」。
 * `FlowCanvas` 必须动态导入（`ssr: false`）：画布依赖浏览器 API，静态导出时不能预渲染。
 */

import dynamic from "next/dynamic";
import { useFlowEditPage } from "../hooks/use-flow-edit-page";
import { FlowEditHeader } from "./FlowEditHeader";
import { FlowMetaDialog } from "./FlowMetaDialog";
import { FlowRunPanel } from "./FlowRunPanel";
import { FlowVersionHistoryDialog } from "./FlowVersionHistoryDialog";

const FlowCanvas = dynamic(() => import("./FlowCanvas").then((module) => module.FlowCanvas), { ssr: false });

export function FlowEditPageView({ id }: { id: string }) {
  const vm = useFlowEditPage(id);

  return (
    <div ref={vm.shellRef} className={`flex h-full min-h-0 w-full flex-1 flex-col overflow-hidden bg-surface ${vm.isFullscreen ? "max-h-[100dvh]" : ""}`}>
      <FlowEditHeader
        flowName={vm.flowName}
        flowDescription={vm.flowDescription}
        flowId={vm.id}
        currentVersion={vm.currentVersion}
        busy={vm.busy}
        msg={vm.msg}
        isFullscreen={vm.isFullscreen}
        onToggleFullscreen={() => void vm.toggleFullscreen()}
        onEditMeta={() => vm.setMetaOpen(true)}
        onSave={() => void vm.save()}
        onPublish={() => void vm.publish()}
        onHistory={() => vm.setHistoryOpen(true)}
        onCompile={() => void vm.checkCompile()}
        onRun={() => void vm.runTest()}
        runBusyLabel={vm.generativeRun.busyRunLabel}
      />

      <FlowMetaDialog
        open={vm.metaOpen}
        initialName={vm.flowName}
        initialDescription={vm.flowDescription}
        initialTagIds={vm.flowTagIds}
        busy={vm.busy}
        onClose={() => vm.setMetaOpen(false)}
        onSave={vm.saveFlowMeta}
      />

      <div className="relative min-h-0 flex-1 bg-surface-muted">
        {vm.initialGraph === undefined ? (
          <div className="flex h-full items-center justify-center text-sm text-ink-muted">加载画布…</div>
        ) : (
          <FlowCanvas
            canvasRef={vm.canvasRef}
            initialGraph={vm.initialGraph}
            onGraphChange={vm.onGraphChange}
            currentFlowId={vm.id}
            kbs={vm.kbs}
            models={vm.models}
            prompts={vm.prompts}
            toolCatalog={vm.toolCatalog}
            className="h-full"
          />
        )}
      </div>

      <FlowRunPanel
        flowId={vm.id || undefined}
        kbs={vm.kbs}
        selectedKbIds={vm.selectedKbIds}
        onKbIdsChange={vm.setSelectedKbIds}
        query={vm.testQuery}
        onQueryChange={vm.setTestQuery}
        runState={vm.runState}
        busy={vm.busy}
        pendingMedia={vm.runMedia}
        onPendingMediaChange={vm.setRunMedia}
        collapsed={!vm.debugPanelOpen}
        onToggleCollapsed={() => vm.setDebugPanelOpen((value) => !value)}
        onSelectCompileNode={(nodeId) => vm.canvasRef.current?.selectNode(nodeId)}
        onRun={() => void vm.runTest()}
        runBusyLabel={vm.generativeRun.busyRunLabel}
        generativeHint={vm.generativeRun.preRunMessage}
        generativePollMsg={vm.generativePollMsg}
        generativeProgressPercent={vm.generativeProgress}
        canCancelGenerative={vm.canCancelGenerative}
        onCancelGenerativeJobs={vm.cancelGenerativeJobs}
        extraArtifacts={vm.extraRunArtifacts}
      />

      <FlowVersionHistoryDialog
        flowId={vm.id}
        open={vm.historyOpen}
        currentVersion={vm.currentVersion}
        onClose={() => vm.setHistoryOpen(false)}
        onRestored={vm.restoreVersion}
      />
    </div>
  );
}
