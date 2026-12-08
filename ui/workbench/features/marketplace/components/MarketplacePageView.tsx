"use client";

/**
 * 应用市场页视图：主视图分发 + 弹窗/抽屉装配。
 *
 * 这些 `*Dialog` / `*Drawer` 全是本域的视图，装配代码放这里是「谁定义谁装配」；
 * 之前挂在 `app/` 页面里，页面既拿了 120 行 prop 转接，又得深 import 域内组件
 * （`@/features/marketplace/components/...`），薄壳约束形同虚设。
 */

import { PromptDialog } from "@/components/resource/PromptDialog";
import { useMarketplacePage } from "../hooks/use-marketplace-page";
import { MarketplaceAppDetailDrawer } from "./MarketplaceAppDetailDrawer";
import { MarketplaceInstallsView } from "./MarketplaceInstallsView";
import { MarketplaceMineView } from "./MarketplaceMineView";
import { MarketplacePlazaView } from "./MarketplacePlazaView";
import { MarketplacePublishView } from "./MarketplacePublishView";
import { MarketplaceReviewView } from "./MarketplaceReviewView";
import { MarketplaceUpgradeDialog } from "./MarketplaceUpgradeDialog";

export function MarketplacePageView() {
  const vm = useMarketplacePage();

  const overlays = (
    <>
      <MarketplaceAppDetailDrawer
        open={vm.detailAppId !== null}
        loading={vm.detailLoading}
        detail={vm.detail}
        ratings={vm.detailRatings}
        installingId={vm.installing}
        rateScore={vm.rateScore}
        rateComment={vm.rateComment}
        rateSaving={vm.rateSaving}
        marketplaceMeta={vm.marketplaceMeta}
        onClose={vm.closeDetail}
        onInstall={vm.onInstall}
        onRateScoreChange={vm.setRateScore}
        onRateCommentChange={vm.setRateComment}
        onSaveRating={() => void vm.onSaveRating()}
        onDeleteRating={() => void vm.onDeleteRating()}
      />
      <MarketplaceUpgradeDialog
        open={vm.upgradeTarget !== null}
        loading={vm.upgradePreviewLoading}
        preview={vm.upgradePreview}
        upgrading={vm.upgrading !== null}
        onClose={vm.closeUpgradeDialog}
        onConfirm={() => void vm.onConfirmUpgrade()}
        mode="upgrade"
      />
      <MarketplaceUpgradeDialog
        open={vm.rollbackTarget !== null}
        loading={vm.rollbackPreviewLoading}
        preview={vm.rollbackPreview}
        upgrading={vm.rollingBack !== null}
        onClose={vm.closeRollbackDialog}
        onConfirm={() => void vm.onConfirmRollback()}
        mode="rollback"
      />
      <PromptDialog
        open={vm.rejectTarget !== null}
        title="驳回应用"
        description="驳回原因将展示给发布方。"
        label="驳回原因（可选）"
        placeholder="请填写驳回原因"
        confirmLabel="确认驳回"
        destructive
        loading={vm.rejectLoading}
        onClose={() => {
          if (!vm.rejectLoading) vm.setRejectTarget(null);
        }}
        onConfirm={vm.onConfirmReject}
      />
    </>
  );

  if (vm.mainView === "plaza") {
    return (
      <>
        <MarketplacePlazaView vm={vm} />
        {overlays}
      </>
    );
  }

  if (vm.mainView === "installs") {
    return (
      <>
        <MarketplaceInstallsView vm={vm} />
        {overlays}
      </>
    );
  }

  if (vm.mainView === "mine") {
    return (
      <>
        <MarketplaceMineView vm={vm} />
        {overlays}
      </>
    );
  }

  if (vm.mainView === "review" && vm.showReviewTab) {
    return (
      <>
        <MarketplaceReviewView vm={vm} />
        {overlays}
      </>
    );
  }

  return (
    <>
      <MarketplacePublishView vm={vm} />
      {overlays}
    </>
  );
}
