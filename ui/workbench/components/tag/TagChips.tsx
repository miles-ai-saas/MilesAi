/** 资源卡片标签展示（链路 §3）。 */

import type { TagRef } from "@/lib/types";

export function TagChips({ tags }: { tags?: TagRef[] }) {
  if (!tags?.length) return null;
  return (
    <div className="mt-1 flex flex-wrap gap-1">
      {tags.map((t) => (
        <span key={t.id} className="rounded-full bg-surface-muted px-2 py-0.5 text-xs text-ink-muted">
          {t.name}
        </span>
      ))}
    </div>
  );
}
