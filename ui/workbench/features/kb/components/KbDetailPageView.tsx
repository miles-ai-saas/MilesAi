"use client";

/**
 * 知识库详情视图：文档上传/轮询 status、`useKbMeta` 文案、`usePagedList` 文档与检索日志。
 *
 * 从 `app/workbench/kb/detail/detail-content.tsx` 移入。原位置属于「页面目录里放业务组件」——
 * 路由目录不进 feature 测试覆盖，也不受跨域 import 门禁约束。`id` 仍由页面从查询串读入，
 * 本视图保持纯 `id` 入参，便于直接渲染测试。
 */

import { useKbDetailPage } from "../hooks/use-kb-detail-page";
import { KB_DETAIL_TABS } from "../hooks/use-kb-detail-page";
import { DocumentChunksDrawer } from "./DocumentChunksDrawer";
import { KbDetailDocumentsTab } from "./KbDetailDocumentsTab";
import { KbDetailHeader } from "./KbDetailHeader";
import { KbDetailLogsTab } from "./KbDetailLogsTab";
import { KbDetailSearchTab } from "./KbDetailSearchTab";
import { KbDetailSettingsDialog } from "./KbDetailSettingsDialog";
import { KbDetailSkeleton } from "./KbDetailSkeleton";
import { KbPageAlert } from "./KbPageAlert";

export function KbDetailPageView({ id }: { id: string }) {
  const vm = useKbDetailPage(id);

  if (!vm.kb) {
    return <KbDetailSkeleton />;
  }

  return (
    <div className="mx-auto max-w-5xl space-y-5">
      <KbDetailHeader vm={vm} />

      {vm.alert ? <KbPageAlert tone={vm.alert.tone} message={vm.alert.message} onDismiss={() => vm.setAlert(null)} /> : null}

      <div className="flex gap-1 border-b border-line">
        {KB_DETAIL_TABS.map((tab) => (
          <button
            key={tab.key}
            type="button"
            onClick={() => vm.setTab(tab.key)}
            className={`rounded-t-lg px-4 py-2.5 text-sm transition ${
              vm.tab === tab.key
                ? "bg-surface font-medium text-brand shadow-card ring-1 ring-line ring-b-0"
                : "text-ink-muted hover:bg-surface-muted/50 hover:text-ink"
            }`}
          >
            {tab.label}
            {tab.key === "documents" && vm.docs.total > 0 ? <span className="ml-1.5 text-xs text-ink-faint">({vm.docs.total})</span> : null}
          </button>
        ))}
      </div>

      {vm.tab === "documents" ? <KbDetailDocumentsTab vm={vm} /> : null}
      {vm.tab === "search" ? <KbDetailSearchTab vm={vm} /> : null}
      {vm.tab === "logs" ? <KbDetailLogsTab vm={vm} /> : null}

      {vm.confirmDialog}

      <DocumentChunksDrawer kbId={vm.id} doc={vm.chunksDoc} open={!!vm.chunksDoc} onClose={() => vm.setChunksDoc(null)} />

      <KbDetailSettingsDialog vm={vm} />
    </div>
  );
}
