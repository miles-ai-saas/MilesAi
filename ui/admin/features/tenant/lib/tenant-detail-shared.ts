import type { AdminTenantDetail, BillingPlan } from "@/lib/api";

// 账单状态与 `features/billing` 共用同一份词表，避免两侧各自维护后漂移。
export { BILL_STATUS_LABEL as TENANT_BILL_STATUS_LABEL } from "@/lib/bill-status";

export const TENANT_STATUS_LABEL: Record<string, string> = {
  active: "活跃",
  trial: "试用",
  suspended: "已停用",
};

export function tenantUsagePct(used: number, max: number) {
  return max > 0 ? Math.min(100, Math.round((used / max) * 100)) : 0;
}

export function tenantStatusBadgeClass(status: string) {
  if (status === "active") return "bg-emerald-50 text-emerald-700";
  if (status === "trial") return "bg-sky-50 text-sky-700";
  return "bg-surface-muted text-ink-muted";
}

export function applyPlanQuotas(tenant: AdminTenantDetail, plan: BillingPlan): AdminTenantDetail {
  return {
    ...tenant,
    max_tokens_monthly: plan.max_tokens_monthly,
    max_storage_mb: plan.max_storage_mb,
    max_knowledge_bases: plan.max_knowledge_bases,
    max_agents: plan.max_agents,
    max_flows: plan.max_flows,
  };
}
