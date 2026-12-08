"use client";

/** 流程画布编辑页：ID 取自 URL query `?id=xxx`；视图见 `features/flows`。 */

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { FlowEditPageView } from "@/features/flows";

export default function FlowEditPage() {
  return (
    <Suspense fallback={null}>
      <FlowEditPageContent />
    </Suspense>
  );
}

function FlowEditPageContent() {
  const searchParams = useSearchParams();
  return <FlowEditPageView id={searchParams.get("id") ?? "_"} />;
}
