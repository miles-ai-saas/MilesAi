"use client";

/**
 * 流程节点属性面板的生成类表单：文生图、文生视频与相关性判定。
 *
 * 从 `FlowInspectorNodeForms` 拆出（原文件 818 行，受单文件 500 行门禁约束）。
 */

import { AttachmentIdField } from "@/features/attachments";
import type { ModelConfig } from "@/lib/types";

import { InspectorField, type InspectorFormContext } from "@/features/flows/components/FlowInspectorShared";
import { VIDEO_GENERATE_PARAM_PRESETS, matchVideoGeneratePreset } from "@/features/flows/lib/video-generate-presets";

const IMAGE_SIZE_OPTIONS = ["1024x1024", "1280x720", "720x1280"] as const;
const VIDEO_RESOLUTION_OPTIONS = ["720P", "1080P"] as const;

function filterModelsByType(models: ModelConfig[], modelType: string) {
  return models.filter((m) => m.model_type === modelType);
}

function modelLabel(models: ModelConfig[], id: unknown): string {
  if (!id) return "未选模型";
  const m = models.find((x) => x.id === String(id));
  return m?.name ?? String(id).slice(0, 8);
}

type FieldProps = {
  label: string;
  children: React.ReactNode;
};

function GenerativeInspectorField({ label, children }: FieldProps) {
  return (
    <label className="mb-3 block">
      <span className="mb-1 block text-xs font-medium text-ink-muted">{label}</span>
      {children}
    </label>
  );
}

type ModelSelectProps = {
  models: ModelConfig[];
  modelType: "image_gen" | "video_gen";
  value: string;
  onChange: (id: string | undefined) => void;
  required?: boolean;
};

function GenerativeModelSelect({ models, modelType, value, onChange, required }: ModelSelectProps) {
  const options = filterModelsByType(models, modelType);
  return (
    <select className="input-field w-full text-sm" value={value} onChange={(e) => onChange(e.target.value || undefined)} required={required}>
      <option value="">{required ? "— 请选择 —" : "— 未选择 —"}</option>
      {options.map((m) => (
        <option key={m.id} value={m.id}>
          {m.name}
          {!m.has_api_key ? "（缺 Key）" : ""}
        </option>
      ))}
    </select>
  );
}

export function ImageGenerateInspectorForm({ data, patch, labelField, models }: InspectorFormContext) {
  return (
    <>
      {labelField}
      <GenerativeInspectorField label="生图模型 (image_gen) *">
        <GenerativeModelSelect
          models={models}
          modelType="image_gen"
          value={String(data.model_config_id ?? "")}
          onChange={(id) => patch({ model_config_id: id ?? "" })}
          required
        />
      </GenerativeInspectorField>
      {data.model_config_id && <p className="-mt-2 mb-3 text-[10px] text-ink-muted">已选：{modelLabel(models, data.model_config_id)}</p>}
      <GenerativeInspectorField label="固定 prompt（可选，留空则用上游 prompt/input）">
        <textarea
          className="input-field min-h-[72px] w-full text-sm"
          value={String(data.prompt ?? "")}
          onChange={(e) => patch({ prompt: e.target.value })}
          placeholder="例如：一只在沙滩上的猫"
        />
      </GenerativeInspectorField>
      <GenerativeInspectorField label="尺寸">
        <select className="input-field w-full text-sm" value={String(data.size ?? "1024x1024")} onChange={(e) => patch({ size: e.target.value })}>
          {IMAGE_SIZE_OPTIONS.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </GenerativeInspectorField>
      <GenerativeInspectorField label="生成张数 n">
        <input
          type="number"
          min={1}
          max={4}
          className="input-field w-full text-sm"
          value={Number(data.n ?? 1)}
          onChange={(e) => patch({ n: Math.min(4, Math.max(1, Number(e.target.value) || 1)) })}
        />
      </GenerativeInspectorField>
      <GenerativeInspectorField label="参考图（图生图，可选）">
        <AttachmentIdField
          value={String(data.image_attachment_id ?? "")}
          onChange={(id) => patch({ image_attachment_id: id })}
          uploadPurpose="flow"
          placeholder="选择/上传，或由入边 image_attachment_id 传入"
        />
      </GenerativeInspectorField>
      <p className="text-[10px] leading-relaxed text-ink-muted">
        文生图：prompt/input + image_gen 模型。图生图：另传参考图（豆包 SeedEdit / 万相 ref_image）。
      </p>
    </>
  );
}

export function VideoGenerateInspectorForm({ data, patch, labelField, models }: InspectorFormContext) {
  const presetId = matchVideoGeneratePreset(data.duration, data.resolution);

  return (
    <>
      {labelField}
      <GenerativeInspectorField label="参数配方">
        <select
          className="input-field w-full text-sm"
          value={presetId}
          onChange={(e) => {
            const preset = VIDEO_GENERATE_PARAM_PRESETS.find((p) => p.id === e.target.value);
            if (!preset) return;
            patch({ duration: preset.duration, resolution: preset.resolution });
          }}
        >
          <option value="">自定义（当前值）</option>
          {VIDEO_GENERATE_PARAM_PRESETS.map((p) => (
            <option key={p.id} value={p.id}>
              {p.label}
            </option>
          ))}
        </select>
      </GenerativeInspectorField>
      <GenerativeInspectorField label="生视频模型 (video_gen)">
        <GenerativeModelSelect
          models={models}
          modelType="video_gen"
          value={String(data.model_config_id ?? "")}
          onChange={(id) => patch({ model_config_id: id ?? "" })}
        />
      </GenerativeInspectorField>
      {data.model_config_id && <p className="-mt-2 mb-3 text-[10px] text-ink-muted">已选：{modelLabel(models, data.model_config_id)}（万相优先）</p>}
      {!data.model_config_id && <p className="-mt-2 mb-3 text-[10px] text-ink-muted">未选时运行将使用租户默认 video_gen 模型</p>}
      <GenerativeInspectorField label="固定 prompt（可选）">
        <textarea
          className="input-field min-h-[72px] w-full text-sm"
          value={String(data.prompt ?? "")}
          onChange={(e) => patch({ prompt: e.target.value })}
          placeholder="例如：海浪拍打礁石，慢镜头"
        />
      </GenerativeInspectorField>
      <GenerativeInspectorField label="时长（秒）">
        <input
          type="number"
          min={3}
          max={15}
          className="input-field w-full text-sm"
          value={Number(data.duration ?? 5)}
          onChange={(e) => patch({ duration: Number(e.target.value) || 5 })}
        />
      </GenerativeInspectorField>
      <GenerativeInspectorField label="分辨率">
        <select className="input-field w-full text-sm" value={String(data.resolution ?? "720P")} onChange={(e) => patch({ resolution: e.target.value })}>
          {VIDEO_RESOLUTION_OPTIONS.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
      </GenerativeInspectorField>
      <GenerativeInspectorField label="首帧图（图生视频 / 首尾帧，可选）">
        <AttachmentIdField
          value={String(data.image_attachment_id ?? "")}
          onChange={(id) => patch({ image_attachment_id: id })}
          uploadPurpose="flow"
          placeholder="选择/上传，或由入边传入"
        />
      </GenerativeInspectorField>
      <GenerativeInspectorField label="尾帧图（首尾帧生视频，可选）">
        <AttachmentIdField
          value={String(data.last_frame_attachment_id ?? "")}
          onChange={(id) => patch({ last_frame_attachment_id: id })}
          uploadPurpose="flow"
          placeholder="须与首帧同时提供；或由入边传入"
        />
      </GenerativeInspectorField>
      <p className="text-[10px] leading-relaxed text-ink-muted">
        文生视频仅 prompt。首帧图生视频：首帧 attachment。首尾帧：首帧+尾帧（万相 wan2.7-i2v / 豆包 Seedance lite i2v）。
      </p>
    </>
  );
}

export function RelevanceGradeInspectorForm({ data, patch, labelField, models }: InspectorFormContext) {
  return (
    <>
      {labelField}
      <InspectorField label="相关性阈值">
        <input
          type="number"
          min={0}
          max={1}
          step={0.05}
          className="input-field w-full text-sm"
          value={Number(data.relevance_threshold ?? 0.35)}
          onChange={(e) => patch({ relevance_threshold: Number(e.target.value) })}
        />
      </InspectorField>
      <label className="mb-3 flex items-center gap-2 text-sm text-ink">
        <input type="checkbox" checked={Boolean(data.use_llm_grade)} onChange={(e) => patch({ use_llm_grade: e.target.checked })} />
        使用 LLM 复核（需配置模型）
      </label>
      {data.use_llm_grade && (
        <InspectorField label="评判模型 (可选)">
          <select
            className="input-field w-full text-sm"
            value={String(data.model_config_id ?? "")}
            onChange={(e) =>
              patch({
                model_config_id: e.target.value || undefined,
              })
            }
          >
            <option value="">— 使用运行上下文模型 —</option>
            {models.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
          </select>
        </InspectorField>
      )}
      <p className="text-[10px] leading-relaxed text-ink-muted">出边须连 good / poor / none 三支；good 与 poor 通常接生成链，none 接固定回复。</p>
    </>
  );
}
