"use client";

import { ResourceDialog } from "@/components/resource/ResourceDialog";
import type { ModelsPageVm } from "@/features/models/hooks/use-models-page";

type FormVm = Pick<
  ModelsPageVm,
  | "dialogOpen"
  | "setDialogOpen"
  | "credDialogOpen"
  | "setCredDialogOpen"
  | "editing"
  | "credTarget"
  | "name"
  | "setName"
  | "vendorField"
  | "setVendorField"
  | "modelName"
  | "setModelName"
  | "modelCode"
  | "setModelCode"
  | "modelTypeField"
  | "setModelTypeField"
  | "description"
  | "setDescription"
  | "apiBase"
  | "setApiBase"
  | "apiKey"
  | "setApiKey"
  | "saveError"
  | "setSaveError"
  | "vendors"
  | "meta"
  | "onSave"
  | "onSaveCred"
  | "confirmDialog"
>;

export function ModelsPageOverlays({ vm }: { vm: FormVm }) {
  return (
    <>
      <ResourceDialog
        open={vm.dialogOpen}
        title={vm.editing ? "编辑自定义模型" : "添加自定义模型"}
        size="lg"
        onClose={() => {
          vm.setDialogOpen(false);
          vm.setSaveError("");
        }}
        footer={
          <>
            <button
              type="button"
              className="btn-ghost"
              onClick={() => {
                vm.setDialogOpen(false);
                vm.setSaveError("");
              }}
            >
              取消
            </button>
            <button type="button" className="btn-primary" onClick={() => void vm.onSave()}>
              保存
            </button>
          </>
        }
      >
        {vm.saveError ? (
          <p className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-sm text-rose-700" role="alert">
            {vm.saveError}
          </p>
        ) : null}
        <p className="text-xs text-ink-muted">自定义模型由本租户自行维护接入参数；新建时必须填写 API Key，编辑时留空表示不修改密钥。</p>
        <input className="input-field w-full" placeholder="展示名称" aria-label="展示名称" value={vm.name} onChange={(e) => vm.setName(e.target.value)} />
        <select className="input-field w-full" aria-label="模型服务商" value={vm.vendorField} onChange={(e) => vm.setVendorField(e.target.value)}>
          {vm.vendors.map((v) => (
            <option key={v.value} value={v.value}>
              {v.label}
            </option>
          ))}
          <option value="other">其它</option>
        </select>
        <input className="input-field w-full" placeholder="模型编码（可选）" aria-label="模型编码" value={vm.modelCode} onChange={(e) => vm.setModelCode(e.target.value)} />
        <input className="input-field w-full" placeholder="请求体 model 参数" aria-label="请求体 model 参数" value={vm.modelName} onChange={(e) => vm.setModelName(e.target.value)} />
        <select className="input-field w-full" aria-label="模型类型" value={vm.modelTypeField} onChange={(e) => vm.setModelTypeField(e.target.value)}>
          {(vm.meta?.model_types ?? []).map((t) => (
            <option key={t.value} value={t.value}>
              {t.label}
            </option>
          ))}
        </select>
        <textarea
          className="input-field w-full min-h-[72px]"
          placeholder="描述（可选）"
          aria-label="描述"
          value={vm.description}
          onChange={(e) => vm.setDescription(e.target.value)}
        />
        <input className="input-field w-full" placeholder="API Base（可选）" aria-label="API Base" value={vm.apiBase} onChange={(e) => vm.setApiBase(e.target.value)} />
        <input
          className="input-field w-full"
          placeholder={vm.editing ? "API Key（留空不修改）" : "API Key（必填）"}
          aria-label="API Key"
          type="password"
          value={vm.apiKey}
          onChange={(e) => vm.setApiKey(e.target.value)}
        />
      </ResourceDialog>

      <ResourceDialog
        open={vm.credDialogOpen}
        title={vm.credTarget ? `租户自有 Key · ${vm.credTarget.name}` : "租户自有 Key"}
        onClose={() => vm.setCredDialogOpen(false)}
        footer={
          <>
            <button type="button" className="btn-ghost" onClick={() => vm.setCredDialogOpen(false)}>
              取消
            </button>
            <button type="button" className="btn-primary" onClick={() => void vm.onSaveCred()}>
              保存
            </button>
          </>
        }
      >
        <p className="text-xs text-ink-muted">
          内置模型默认使用平台统一密钥，无需租户配置。仅在合规或自付账单等场景下，可在此填写自有 Key（BYOK），将优先于平台密钥。
        </p>
        <input
          className="input-field w-full"
          placeholder="API Base（可选，留空用内置默认）"
          aria-label="API Base"
          value={vm.apiBase}
          onChange={(e) => vm.setApiBase(e.target.value)}
        />
        <input
          className="input-field w-full"
          placeholder="租户 API Key（必填）"
          aria-label="本租户 API Key"
          type="password"
          value={vm.apiKey}
          onChange={(e) => vm.setApiKey(e.target.value)}
        />
      </ResourceDialog>
      {vm.confirmDialog}
    </>
  );
}
