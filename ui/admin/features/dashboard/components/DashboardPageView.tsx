"use client";

/** 控制台视图：汇总卡片 + 快捷操作。卡片是人读口径（label/跳转），故留在视图层。 */

import Link from "next/link";
import { PageHeader } from "@/components/layout/PageHeader";
import type { DashboardSummary } from "../hooks/use-dashboard-page";
import { useDashboardPage } from "../hooks/use-dashboard-page";

function summaryCards(stats: DashboardSummary) {
  return [
    { label: "租户总数", value: stats.tenants_total, href: "/tenants" },
    { label: "活跃租户", value: stats.tenants_active, href: "/tenants" },
    { label: "待处理风险", value: stats.risk_open, href: "/risk" },
    { label: "账单记录", value: stats.bills_total, href: "/billing/bills" },
    { label: "今日审计", value: stats.audit_today, href: "/audit" },
  ];
}

export function DashboardPageView() {
  const { stats } = useDashboardPage();

  return (
    <div className="admin-page-stack">
      <PageHeader title="控制台" description="平台租户、计费与风控数据一览" />
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {summaryCards(stats).map((card) => (
          <Link key={card.label} href={card.href} className="card p-5 transition hover:border-brand/40">
            <p className="text-sm text-ink-muted">{card.label}</p>
            <p className="mt-2 text-3xl font-bold stat-value text-brand">{card.value}</p>
          </Link>
        ))}
      </div>
      <section className="card p-5">
        <h2 className="text-sm font-semibold text-ink">快捷操作</h2>
        <div className="mt-4 flex flex-wrap gap-3">
          <Link href="/tenants" className="btn-primary">
            管理租户
          </Link>
          <Link href="/billing/plans" className="btn-ghost">
            套餐管理
          </Link>
          <Link href="/billing/bills" className="btn-ghost">
            账单管理
          </Link>
          <Link href="/risk" className="btn-ghost">
            风控中心
          </Link>
        </div>
      </section>
    </div>
  );
}
