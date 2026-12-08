"use client";

/**
 * 控制台页 VM：登录态就绪后拉一次汇总。
 *
 * 之前这段在 `app/page.tsx` 里 —— 页面既做鉴权门、又发请求、又管 loading 语义，
 * 路由文件因此不进任何 feature 测试覆盖。
 */

import { useEffect, useState } from "react";
import { adminApi } from "@/lib/api";
import { useRequireAdmin } from "@/lib/auth-store";

export type DashboardSummary = {
  tenants_total: number;
  tenants_active: number;
  risk_open: number;
  bills_total: number;
  audit_today: number;
};

const EMPTY: DashboardSummary = {
  tenants_total: 0,
  tenants_active: 0,
  risk_open: 0,
  bills_total: 0,
  audit_today: 0,
};

export type DashboardPageVm = {
  ready: boolean;
  stats: DashboardSummary;
};

export function useDashboardPage(): DashboardPageVm {
  const ready = useRequireAdmin();
  const [stats, setStats] = useState<DashboardSummary>(EMPTY);

  useEffect(() => {
    if (!ready) return;
    adminApi.getDashboardSummary().then((summary) =>
      setStats({
        tenants_total: summary.tenants_total,
        tenants_active: summary.tenants_active,
        risk_open: summary.risk_open,
        bills_total: summary.bills_total,
        audit_today: summary.audit_today,
      }),
    );
  }, [ready]);

  return { ready, stats };
}
