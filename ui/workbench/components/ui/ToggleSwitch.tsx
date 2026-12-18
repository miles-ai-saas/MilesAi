"use client";

type Props = {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: string;
  /** 屏幕阅读器用的完整语境名（如「服务 xxx 上架状态」）；不传时使用可见 label */
  ariaLabel?: string;
  disabled?: boolean;
};

export function ToggleSwitch({ checked, onChange, label, ariaLabel, disabled }: Props) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="inline-flex shrink-0 items-center gap-1.5 rounded-full text-xs leading-none disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/30 focus-visible:ring-offset-1"
    >
      <span className={`relative inline-flex h-[18px] w-8 shrink-0 items-center rounded-full p-0.5 transition-colors ${checked ? "bg-brand" : "bg-line"}`}>
        <span
          className={`inline-block h-3.5 w-3.5 rounded-full bg-surface shadow-sm ring-1 ring-black/5 transition-transform ${
            checked ? "translate-x-3.5" : "translate-x-0"
          }`}
        />
      </span>
      {label && <span className={`font-medium transition-colors ${checked ? "text-ink" : "text-ink-faint"}`}>{label}</span>}
    </button>
  );
}
