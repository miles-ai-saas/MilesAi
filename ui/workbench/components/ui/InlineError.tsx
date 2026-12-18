type Props = {
  message: string;
  onRetry?: () => void;
  size?: "sm" | "md";
  className?: string;
};

/** 行内错误条：一句原因 + 可选重试，统一红色提示的圆角 / 间距 / role。 */
export function InlineError({ message, onRetry, size = "md", className = "" }: Props) {
  return (
    <div
      role="alert"
      className={`flex flex-wrap items-center justify-between gap-2 rounded-lg bg-rose-50 px-3 py-2 text-rose-700 ${size === "sm" ? "text-xs" : "text-sm"} ${className}`.trim()}
    >
      <span className="min-w-0 flex-1">{message}</span>
      {onRetry ? (
        <button type="button" className="shrink-0 text-xs font-medium underline underline-offset-2 hover:text-rose-900" onClick={onRetry}>
          重试
        </button>
      ) : null}
    </div>
  );
}
