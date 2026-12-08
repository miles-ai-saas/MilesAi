"use client";

/** 知识库详情页：ID 取自 URL query `?id=xxx`；视图见 `features/kb`。 */

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { KbDetailPageView } from "@/features/kb";

export default function KbDetailPage() {
  return (
    <Suspense fallback={null}>
      <KbDetailPageContent />
    </Suspense>
  );
}

function KbDetailPageContent() {
  const searchParams = useSearchParams();
  return <KbDetailPageView id={searchParams.get("id") ?? "_"} />;
}
