"use client";

/** 新建内置模型视图：详情页头 + 编辑器，状态全部来自 `useModelCatalogNewPage`。 */

import { AdminDetailHeader } from "@/components/layout/AdminDetailHeader";
import { useModelCatalogNewPage } from "../hooks/use-model-catalog-new-page";
import { ModelCatalogEditor } from "./ModelCatalogEditor";

export function ModelCatalogNewPageView() {
  const { ready, form, err, saving, onPatch, onCreate } = useModelCatalogNewPage();

  if (!ready) return null;

  return (
    <div className="space-y-6">
      <AdminDetailHeader
        backHref="/model-catalog"
        backLabel="返回模型列表"
        title="新建内置模型"
        description="创建后为草稿状态，可在详情页继续编辑并发布上架。"
        action={
          <button type="button" className="btn-primary" disabled={saving} onClick={() => void onCreate()}>
            {saving ? "创建中…" : "创建并继续编辑"}
          </button>
        }
      />

      {err && <p className="text-sm text-rose-600">{err}</p>}

      <div className="max-w-3xl">
        <ModelCatalogEditor form={form} onChange={onPatch} isCreate />
      </div>
    </div>
  );
}
