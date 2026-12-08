"use client";

/**
 * 新建内置模型页 VM：表单态 + 提交 + 跳转详情。
 *
 * 之前这段在 `app/model-catalog/new/page.tsx` 里，页面直接吃 `adminApi`，
 * 校验、错误语义、跳转目标都困在路由文件里，无法被 feature 测试覆盖。
 */

import { useState } from "react";
import { adminApi } from "@/lib/api";
import { useRequireAdmin } from "@/lib/auth-store";
import { emptyForm, toPayload, type ModelCatalogFormValues } from "../lib/form-utils";

export type ModelCatalogNewPageVm = {
  ready: boolean;
  form: ModelCatalogFormValues;
  err: string;
  saving: boolean;
  onPatch: (patch: Partial<ModelCatalogFormValues>) => void;
  onCreate: () => Promise<void>;
};

export function useModelCatalogNewPage(): ModelCatalogNewPageVm {
  const ready = useRequireAdmin();
  const [form, setForm] = useState<ModelCatalogFormValues>(emptyForm());
  const [err, setErr] = useState("");
  const [saving, setSaving] = useState(false);

  const onPatch = (patch: Partial<ModelCatalogFormValues>) => setForm((current) => ({ ...current, ...patch }));

  const onCreate = async () => {
    if (!form.name.trim() || !form.model_code.trim() || !form.model_name.trim()) {
      setErr("请填写展示名称、模型编码与 API 模型名");
      return;
    }
    setSaving(true);
    setErr("");
    try {
      const created = await adminApi.createModelCatalog(toPayload(form, true));
      window.location.href = `/model-catalog/detail?id=${created.id}`;
    } catch (error) {
      setErr(error instanceof Error ? error.message : "创建失败");
      setSaving(false);
    }
  };

  return { ready, form, err, saving, onPatch, onCreate };
}
