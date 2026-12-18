import type { ReactNode } from "react";

type Props = {
  title: string;
  hint?: string;
  action?: ReactNode;
  className?: string;
};

/** 列表空态：一句主提示 + 可选的下一步说明 / 动作。 */
export function EmptyState({ title, hint, action, className = "" }: Props) {
  return (
    <div className={`card px-4 py-14 text-center ${className}`.trim()}>
      <p className="text-sm text-ink-muted">{title}</p>
      {hint ? <p className="mt-1 text-xs text-ink-faint">{hint}</p> : null}
      {action ? <div className="mt-4 flex justify-center">{action}</div> : null}
    </div>
  );
}
