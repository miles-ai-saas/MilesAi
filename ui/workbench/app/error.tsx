"use client";

import Link from "next/link";

/** 工作台路由级错误边界：渲染异常时给出重试与回退出口，而不是整页白屏。 */
export default function ErrorPage({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <div className="mx-auto flex min-h-[60vh] max-w-md flex-col items-center justify-center gap-3 text-center">
      <p role="alert" className="rounded-full bg-rose-50 px-3 py-1 text-xs font-medium text-rose-700">
        页面出现异常
      </p>
      <h1 className="text-lg font-semibold text-ink">这部分内容没能正常渲染</h1>
      <p className="text-sm text-ink-muted">可以先重试；如果反复失败，请把当前页面和错误编号反馈给管理员。</p>
      {error.digest ? <p className="font-mono text-xs text-ink-faint">错误编号：{error.digest}</p> : null}
      <div className="mt-2 flex flex-wrap items-center justify-center gap-2">
        <button type="button" className="btn-primary text-sm" onClick={() => reset()}>
          重试
        </button>
        <Link href="/workbench/dashboard" className="btn-secondary text-sm">
          返回工作台
        </Link>
      </div>
    </div>
  );
}
