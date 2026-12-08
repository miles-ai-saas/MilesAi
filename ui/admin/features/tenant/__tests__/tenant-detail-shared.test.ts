import { describe, expect, it } from "vitest";

import { applyPlanQuotas, tenantStatusBadgeClass, tenantUsagePct } from "@/features/tenant/lib/tenant-detail-shared";
import type { AdminTenantDetail, BillingPlan } from "@/lib/api";

describe("tenantUsagePct", () => {
  it("正常比例四舍五入", () => {
    expect(tenantUsagePct(50, 200)).toBe(25);
    expect(tenantUsagePct(1, 3)).toBe(33);
    expect(tenantUsagePct(2, 3)).toBe(67);
  });

  it("上限为 0 或负数时返回 0，不做除零", () => {
    expect(tenantUsagePct(10, 0)).toBe(0);
    expect(tenantUsagePct(10, -1)).toBe(0);
  });

  it("超用封顶 100，避免进度条溢出", () => {
    expect(tenantUsagePct(300, 100)).toBe(100);
  });

  it("未用为 0", () => {
    expect(tenantUsagePct(0, 100)).toBe(0);
  });
});

describe("tenantStatusBadgeClass", () => {
  it("已知状态各有配色，未知状态回落中性色", () => {
    expect(tenantStatusBadgeClass("active")).toContain("emerald");
    expect(tenantStatusBadgeClass("trial")).toContain("sky");
    expect(tenantStatusBadgeClass("suspended")).toContain("ink-muted");
    expect(tenantStatusBadgeClass("whatever")).toContain("ink-muted");
  });
});

describe("applyPlanQuotas", () => {
  it("只覆盖配额字段，其余字段原样保留", () => {
    const tenant = {
      id: "t-1",
      name: "租户 A",
      status: "active",
      max_tokens_monthly: 1,
      max_storage_mb: 1,
      max_knowledge_bases: 1,
      max_agents: 1,
      max_flows: 1,
      usage: { tokens_used_month: 7 },
    } as unknown as AdminTenantDetail;
    const plan = {
      max_tokens_monthly: 100,
      max_storage_mb: 200,
      max_knowledge_bases: 3,
      max_agents: 4,
      max_flows: 5,
    } as BillingPlan;

    const out = applyPlanQuotas(tenant, plan);

    expect(out.max_tokens_monthly).toBe(100);
    expect(out.max_storage_mb).toBe(200);
    expect(out.max_knowledge_bases).toBe(3);
    expect(out.max_agents).toBe(4);
    expect(out.max_flows).toBe(5);
    expect(out.name).toBe("租户 A");
    expect(out.usage).toEqual({ tokens_used_month: 7 });
  });

  it("不修改入参（返回新对象）", () => {
    const tenant = { id: "t-1", max_tokens_monthly: 1 } as unknown as AdminTenantDetail;
    const plan = { max_tokens_monthly: 9, max_storage_mb: 0, max_knowledge_bases: 0, max_agents: 0, max_flows: 0 } as BillingPlan;

    applyPlanQuotas(tenant, plan);

    expect(tenant.max_tokens_monthly).toBe(1);
  });
});
