"use client";

/**
 * 工具页视图：tab 分发 + 弹窗装配。
 *
 * 与 `MarketplacePageView` 同因：弹窗是本域视图，装配留在这里；页面只挂载。
 * `ToolDetailDialog` 的 `onEdit` / `onTest` 需要「先关详情再开下一个」的顺序，
 * 这类交互顺序属于域内知识，不该散在路由文件里。
 */

import { TagManageDialog } from "@/components/tag/TagManageDialog";
import { useToolsPage } from "../hooks/use-tools-page";
import { ToolCreateDialog } from "./ToolCreateDialog";
import { ToolDetailDialog } from "./ToolDetailDialog";
import { ToolTestDialog } from "./ToolTestDialog";
import { ToolsCatalogTab } from "./ToolsCatalogTab";
import { ToolsLogsTab } from "./ToolsLogsTab";

export function ToolsPageView() {
  const vm = useToolsPage();

  const overlays = (
    <>
      <ToolCreateDialog
        open={vm.dialogOpen}
        mode={vm.dialogMode}
        kindTabs={vm.kindTabs}
        toolKind={vm.toolKind}
        editing={vm.editing}
        slug={vm.slug}
        name={vm.name}
        description={vm.description}
        tagIds={vm.tagIds}
        version={vm.version}
        requireConfirmation={vm.requireConfirmation}
        parameters={vm.parameters}
        url={vm.url}
        method={vm.method}
        headersJson={vm.headersJson}
        bodyMode={vm.bodyMode}
        timeoutSec={vm.timeoutSec}
        scriptSource={vm.scriptSource}
        busy={vm.busy}
        saveError={vm.saveError}
        onClose={() => vm.setDialogOpen(false)}
        onDismissError={() => vm.setSaveError("")}
        onSubmit={vm.onSave}
        onToolKindChange={vm.setToolKind}
        onSlugChange={vm.setSlug}
        onNameChange={vm.onNameChange}
        onDescriptionChange={vm.setDescription}
        onTagIdsChange={vm.setTagIds}
        onVersionChange={vm.setVersion}
        onRequireConfirmationChange={vm.setRequireConfirmation}
        onParametersChange={vm.setParameters}
        onUrlChange={vm.setUrl}
        onMethodChange={vm.setMethod}
        onHeadersJsonChange={vm.setHeadersJson}
        onBodyModeChange={vm.setBodyMode}
        onTimeoutSecChange={vm.setTimeoutSec}
        onScriptSourceChange={vm.setScriptSource}
      />
      <ToolDetailDialog
        open={vm.detailOpen}
        item={vm.detailTool}
        toolsMeta={vm.toolsMeta}
        onClose={() => vm.setDetailOpen(false)}
        onTest={
          vm.detailTool
            ? () => {
                vm.openTest(vm.detailTool!);
              }
            : undefined
        }
        onEdit={
          vm.detailTool?.source === "custom"
            ? () => {
                vm.setDetailOpen(false);
                void vm.openEdit(vm.detailTool!);
              }
            : undefined
        }
      />
      <ToolTestDialog open={vm.testOpen} tool={vm.testTool} onClose={() => vm.setTestOpen(false)} onRun={vm.runTest} />
      <TagManageDialog open={vm.tagManageOpen} onClose={() => vm.setTagManageOpen(false)} />
      {vm.confirmDialog}
    </>
  );

  if (vm.pageTab === "logs") {
    return (
      <>
        <ToolsLogsTab vm={vm} />
        {overlays}
      </>
    );
  }

  return (
    <>
      <ToolsCatalogTab vm={vm} />
      {overlays}
    </>
  );
}
