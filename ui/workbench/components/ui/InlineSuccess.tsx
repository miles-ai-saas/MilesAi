type Props = {
  message: string;
  size?: "sm" | "md";
  className?: string;
};

/** 行内成功提示：操作完成后的一句确认，统一绿色底纹与无障碍播报。 */
export function InlineSuccess({ message, size = "md", className = "" }: Props) {
  return (
    <p
      role="status"
      aria-live="polite"
      className={`break-words rounded-lg bg-emerald-50 px-3 py-2 text-emerald-700 ${size === "sm" ? "text-xs" : "text-sm"} ${className}`.trim()}
    >
      {message}
    </p>
  );
}
