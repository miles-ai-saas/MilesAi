"use client";

import { PageHeader } from "@/components/layout/PageHeader";
import { InlineSuccess } from "@/components/ui/InlineSuccess";
import { SystemUserBatchRolesDialog } from "@/features/system-users/components/SystemUserBatchRolesDialog";
import { SystemUserFormDialog } from "@/features/system-users/components/SystemUserFormDialog";
import { SystemUserResetPasswordDialog } from "@/features/system-users/components/SystemUserResetPasswordDialog";
import { SystemUsersTable } from "@/features/system-users/components/SystemUsersTable";
import type { SystemUsersPageVm } from "@/features/system-users/hooks/use-system-users-page";

const SYSTEM_USERS_PAGE_DESC = "管理当前租户下的用户账号与角色分配";

export function SystemUsersPageView({ vm }: { vm: SystemUsersPageVm }) {
  const { selectedIds, openCreate, onBatchEnable, onBatchDisable, onOpenBatchRoles, onBatchDeactivate, notice, confirmDialog } = vm;

  return (
    <div className="w-full">
      <PageHeader
        title="用户管理"
        description={SYSTEM_USERS_PAGE_DESC}
        action={
          <div className="flex items-center gap-2">
            {selectedIds.length > 0 && (
              <>
                <button type="button" className="btn-ghost text-sm" onClick={onBatchEnable}>
                  批量启用
                </button>
                <button type="button" className="btn-ghost text-sm" onClick={onBatchDisable}>
                  批量禁用
                </button>
                <button type="button" className="btn-ghost text-sm" onClick={onOpenBatchRoles}>
                  分配角色
                </button>
                <button type="button" className="btn-ghost text-rose-600" onClick={onBatchDeactivate}>
                  批量删除 ({selectedIds.length})
                </button>
              </>
            )}
            <button type="button" className="btn-primary" onClick={openCreate}>
              新建用户
            </button>
          </div>
        }
      />
      {notice ? <InlineSuccess className="mb-4" message={notice} /> : null}
      <SystemUsersTable vm={vm} />
      <SystemUserFormDialog vm={vm} />
      <SystemUserResetPasswordDialog vm={vm} />
      <SystemUserBatchRolesDialog vm={vm} />
      {confirmDialog}
    </div>
  );
}
