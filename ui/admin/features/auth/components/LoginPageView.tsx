"use client";

/** 管理后台登录视图：左侧品牌区 + 表单；状态全部来自 `useLoginPage`。 */

import { CompanyLogo } from "@/components/brand/company-logo";
import { AdminLoginHero } from "@/components/layout/AdminLoginHero";
import { useLoginPage } from "../hooks/use-login-page";

export function LoginPageView() {
  const { username, password, error, loading, onUsernameChange, onPasswordChange, onSubmit } = useLoginPage();

  return (
    <div className="flex min-h-screen bg-surface-muted">
      <AdminLoginHero />

      <div className="flex flex-1 flex-col justify-center px-6 py-10 sm:px-12 lg:px-16">
        <div className="mx-auto w-full max-w-md">
          <div className="mb-8 lg:hidden">
            <CompanyLogo variant="full" size="md" className="mb-3" />
            <h1 className="mt-1 text-2xl font-bold text-ink">平台管理员登录</h1>
          </div>

          <form onSubmit={(event) => void onSubmit(event)} className="card p-8">
            <h2 className="text-xl font-semibold text-ink">欢迎回来</h2>
            <p className="mt-1 text-sm text-ink-muted">使用平台管理员账号登录管理后台</p>

            <label className="mb-1 mt-6 block text-sm font-medium text-ink">用户名</label>
            <input className="input-field mb-4" value={username} onChange={(event) => onUsernameChange(event.target.value)} autoComplete="username" />

            <label className="mb-1 block text-sm font-medium text-ink">密码</label>
            <input
              type="password"
              className="input-field mb-4"
              value={password}
              onChange={(event) => onPasswordChange(event.target.value)}
              autoComplete="current-password"
            />

            {error && <p className="mb-3 rounded-lg bg-brand-light px-3 py-2 text-sm text-brand-dark">{error}</p>}

            <button type="submit" disabled={loading} className="btn-primary w-full">
              {loading ? "登录中…" : "进入管理后台"}
            </button>
          </form>
        </div>
      </div>
    </div>
  );
}
