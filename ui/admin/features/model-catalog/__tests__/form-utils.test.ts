import { describe, expect, it } from "vitest";

import { emptyForm, fromRow, statusBadgeClass, toPayload, TYPE_LABEL, VENDOR_LABEL } from "@/features/model-catalog/lib/form-utils";
import type { AdminModelCatalog } from "@/lib/api";

function row(over: Partial<AdminModelCatalog> = {}): AdminModelCatalog {
  return {
    id: "m-1",
    name: "DeepSeek Chat",
    vendor: "deepseek",
    model_name: "deepseek-chat",
    model_code: "DS-CHAT",
    model_type: "llm",
    description: "描述",
    context_window: "64k",
    api_base: null,
    badge: null,
    icon: null,
    sort_order: 3,
    is_featured: true,
    is_active: true,
    status: "published",
    ...over,
  } as AdminModelCatalog;
}

describe("emptyForm", () => {
  it("按 vendor 预填 api_base", () => {
    expect(emptyForm("deepseek").api_base).toBe("https://api.deepseek.com/v1");
    expect(emptyForm("qwen").api_base).toBe("https://dashscope.aliyuncs.com/compatible-mode/v1");
  });

  it("未知 vendor 不猜地址", () => {
    expect(emptyForm("unknown-vendor").api_base).toBe("");
  });

  it("默认值不让密钥与清空标记残留", () => {
    const form = emptyForm();
    expect(form.api_key).toBe("");
    expect(form.clear_api_key).toBe(false);
    expect(form.is_active).toBe(true);
  });
});

describe("fromRow", () => {
  it("api_base 为空时回落到 vendor 默认地址", () => {
    expect(fromRow(row({ api_base: null })).api_base).toBe("https://api.deepseek.com/v1");
  });

  it("后端已有 api_base 时不覆盖", () => {
    expect(fromRow(row({ api_base: "https://custom.example/v1" })).api_base).toBe("https://custom.example/v1");
  });

  it("绝不把密钥回填到表单（后端也不返回）", () => {
    expect(fromRow(row()).api_key).toBe("");
  });

  it('null 文本字段归一为空串而不是 "null"', () => {
    const form = fromRow(row({ description: null, context_window: null, badge: null, icon: null, model_code: null }));
    expect([form.description, form.context_window, form.badge, form.icon, form.model_code]).toEqual(["", "", "", "", ""]);
  });
});

describe("toPayload —— 新建", () => {
  it("model_code 只在新建时提交", () => {
    const form = { ...emptyForm(), name: " 新模型 ", model_name: " m1 ", model_code: " CODE " };
    const body = toPayload(form, true);
    expect(body.model_code).toBe("CODE");
    expect(body.name).toBe("新模型");
    expect(body.model_name).toBe("m1");
  });

  it("空密钥不下发，避免把空串写成密钥", () => {
    expect(toPayload({ ...emptyForm(), api_key: "   " }, true).api_key).toBeUndefined();
  });

  it("有密钥时去除首尾空白", () => {
    expect(toPayload({ ...emptyForm(), api_key: " sk-1 " }, true).api_key).toBe("sk-1");
  });

  it("空文本字段传 null 而非空串（后端按 null 判定未设置）", () => {
    const body = toPayload(emptyForm(), true);
    expect([body.description, body.context_window, body.badge, body.icon]).toEqual([null, null, null, null]);
  });

  it("api_base 沿用 vendor 默认地址时如实提交", () => {
    expect(toPayload(emptyForm("deepseek"), true).api_base).toBe("https://api.deepseek.com/v1");
  });

  it("手动清空 api_base 时传 null", () => {
    expect(toPayload({ ...emptyForm(), api_base: "  " }, true).api_base).toBeNull();
  });
});

describe("toPayload —— 更新", () => {
  it("更新不提交 model_code（标识不可改）", () => {
    expect(toPayload({ ...emptyForm(), model_code: "X" }, false).model_code).toBeUndefined();
  });

  it("clear_api_key 只在更新时透传，且默认不带", () => {
    expect(toPayload(emptyForm(), false).clear_api_key).toBeUndefined();
    expect(toPayload({ ...emptyForm(), clear_api_key: true }, false).clear_api_key).toBe(true);
  });

  it("新建时不透传 clear_api_key", () => {
    expect(toPayload({ ...emptyForm(), clear_api_key: true }, true).clear_api_key).toBeUndefined();
  });
});

describe("statusBadgeClass", () => {
  it("三态各自映射，未知状态归入草稿样式", () => {
    expect(statusBadgeClass("published")).toBe("status-badge-published");
    expect(statusBadgeClass("deprecated")).toBe("status-badge-deprecated");
    expect(statusBadgeClass("draft")).toBe("status-badge-draft");
    expect(statusBadgeClass("weird")).toBe("status-badge-draft");
  });
});

describe("词表完整性", () => {
  it("每个 vendor / model_type 都有标签，避免下拉出现空选项", () => {
    expect(Object.keys(VENDOR_LABEL)).toEqual(["deepseek", "doubao", "qwen"]);
    // 9 种能力 + 其它
    expect(Object.keys(TYPE_LABEL)).toHaveLength(10);
    expect(Object.values(TYPE_LABEL).every((v) => v.length > 0)).toBe(true);
  });
});
