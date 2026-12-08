"use client";

/**
 * 合规页视图：Suspense 边界 + tab 分发。
 *
 * Suspense 放在本组件而非 `app/` 页面的原因：`useCompliancePage` 读查询串
 * （`useSearchParams`），Next 要求它处在 Suspense 之内。让视图自带边界，
 * 页面因此不必知道这个约束 —— 页面只负责挂载。
 */

import { Suspense } from "react";
import { useCompliancePage } from "../hooks/use-compliance-page";
import { ComplianceLogsTab } from "./ComplianceLogsTab";
import { ComplianceTestTab } from "./ComplianceTestTab";
import { ComplianceWordsTab } from "./ComplianceWordsTab";

function ComplianceTabSwitch() {
  const vm = useCompliancePage();
  if (vm.tab === "logs") return <ComplianceLogsTab vm={vm} />;
  if (vm.tab === "test") return <ComplianceTestTab vm={vm} />;
  return <ComplianceWordsTab vm={vm} />;
}

export function CompliancePageView() {
  return (
    <Suspense fallback={<div className="flex min-h-[40vh] items-center justify-center text-sm text-ink-muted">加载合规页面…</div>}>
      <ComplianceTabSwitch />
    </Suspense>
  );
}
