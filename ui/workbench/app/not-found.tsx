import Link from "next/link";

/** 工作台 404 兜底：未知路由不再落到框架默认英文页，给出回到概览的出口。 */
export default function NotFound() {
  return (
    <div className="mx-auto flex min-h-[60vh] max-w-md flex-col items-center justify-center gap-3 text-center">
      <p className="text-5xl font-semibold text-ink-faint" aria-hidden>
        404
      </p>
      <h1 className="text-lg font-semibold text-ink">页面不存在</h1>
      <p className="text-sm text-ink-muted">这个地址可能已被移动或下线。可以从左侧导航重新进入，或返回工作台概览。</p>
      <Link href="/workbench/dashboard" className="btn-primary mt-2 text-sm">
        返回工作台
      </Link>
    </div>
  );
}
