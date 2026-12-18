type Props = {
  label?: string;
  className?: string;
};

/** 页面 / 列表加载占位：统一文案、pulse 动效与无障碍状态播报。 */
export function PageLoading({ label = "加载中…", className = "" }: Props) {
  return (
    <p role="status" aria-live="polite" className={`animate-pulse text-sm text-ink-muted ${className}`.trim()}>
      {label}
    </p>
  );
}
