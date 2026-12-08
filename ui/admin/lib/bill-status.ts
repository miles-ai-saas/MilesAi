/**
 * 账单状态中文标签（运营端共用）。
 *
 * 下沉原因：`features/billing` 与 `features/tenant` 各有一份完全相同的映射
 * （`BILL_STATUS_LABEL` / `TENANT_BILL_STATUS_LABEL`）。两份定义意味着两个真相源 ——
 * 后端新增一个状态（如 `overdue`）时只改一处，另一处就会把原始枚举直接显示给用户，
 * 而且不会报错。跨 feature 共用的领域词表放这里，不放任何一侧的 `lib/`。
 */

export const BILL_STATUS_LABEL: Record<string, string> = {
  issued: "待支付",
  paid: "已付",
  void: "已作废",
  draft: "草稿",
};

export function billStatusLabel(status: string): string {
  return BILL_STATUS_LABEL[status] ?? status;
}
