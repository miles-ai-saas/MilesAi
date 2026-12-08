/**
 * 守 `@milesai/ui-shared/lib/http-client` 的两个「只在真实并发下才暴露」的行为：
 *
 * 1. 旧令牌的迟到 401 不得踢掉新会话（两端此前都在这里无条件登出）；
 * 2. 错误文案要覆盖后端三种形状（message / detail 字符串 / detail 数组）与网络不可达。
 *
 * 这些逻辑一旦被搬动或改写，端上只会表现为「偶发掉登录」「提示文案变糊」，很难回查，
 * 故在此直接对着拦截器行为断言。
 *
 * ⚠️ axios 类型必须从 `@milesai/ui-shared/lib/http-client` 取：ui-shared 独立安装依赖、
 * 持有自己的 axios 副本，从 `@/lib` 侧引 axios 类型会因「同名不同类型」而不兼容。
 */

import { afterEach, describe, expect, it, vi } from "vitest";

import { getApiErrorMessage } from "@milesai/ui-shared/lib/api-error";
import { createHttpClient, type InternalAxiosRequestConfig } from "@milesai/ui-shared/lib/http-client";

/**
 * 构造一个 401 拒答。
 *
 * 用普通对象而非 `new AxiosError(...)`：只有 `isAxiosError: true` 会被识别，
 * 而真实 `AxiosError` 需要从 ui-shared 的 axios 副本构造，测试侧拿不到该类。
 */
function unauthorized(config: InternalAxiosRequestConfig): unknown {
  return {
    isAxiosError: true,
    message: "Request failed with status code 401",
    config,
    response: { status: 401, statusText: "Unauthorized", headers: {}, config, data: {} },
  };
}

describe("http-client 401 处理", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("当前令牌的 401 触发登出", async () => {
    const onUnauthorized = vi.fn();
    const client = createHttpClient({
      baseURL: "http://api.test",
      getToken: () => "token-current",
      onUnauthorized,
    });
    client.http.defaults.adapter = async (config) => {
      throw unauthorized(config);
    };

    await expect(client.get("/agents")).rejects.toThrow();
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("旧令牌的迟到 401 不触发登出（登录成功后被冲掉的那个坑）", async () => {
    const onUnauthorized = vi.fn();
    let token: string | null = "token-old";
    const client = createHttpClient({
      baseURL: "http://api.test",
      getToken: () => token,
      onUnauthorized,
    });
    // 请求已带旧令牌发出，随后用户重新登录换成新令牌，响应才回来。
    client.http.defaults.adapter = async (config) => {
      token = "token-new";
      throw unauthorized(config);
    };

    await expect(client.get("/agents")).rejects.toThrow();
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it("未登录时的 401（登录接口本身失败）不触发登出", async () => {
    const onUnauthorized = vi.fn();
    const client = createHttpClient({
      baseURL: "http://api.test",
      getToken: () => null,
      onUnauthorized,
    });
    client.http.defaults.adapter = async (config) => {
      throw unauthorized(config);
    };

    await expect(client.post("/auth/login", {})).rejects.toThrow();
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it("Bearer 头由 getToken 注入", async () => {
    const client = createHttpClient({ baseURL: "http://api.test", getToken: () => "token-abc" });
    let seen: unknown;
    client.http.defaults.adapter = async (config) => {
      seen = config.headers.Authorization;
      throw unauthorized(config);
    };

    await expect(client.get("/agents")).rejects.toThrow();
    expect(seen).toBe("Bearer token-abc");
  });
});

describe("getApiErrorMessage", () => {
  it("优先取后端 message", () => {
    const err = { isAxiosError: true, response: { status: 400, data: { message: "名称已存在" } }, message: "x" };
    expect(getApiErrorMessage(err)).toBe("名称已存在");
  });

  it("解析 Pydantic detail 数组并去掉参数来源前缀", () => {
    const err = {
      isAxiosError: true,
      response: { status: 422, data: { detail: [{ msg: "Value error, 至少 1 个字", loc: ["body", "name"] }] } },
      message: "x",
    };
    expect(getApiErrorMessage(err)).toBe("name: 至少 1 个字");
  });

  it("网络不可达时引用实际使用的环境变量名", () => {
    const err = { isAxiosError: true, message: "Network Error", response: undefined };
    expect(getApiErrorMessage(err, { apiEnvVar: "NEXT_PUBLIC_ADMIN_API_URL" })).toContain("NEXT_PUBLIC_ADMIN_API_URL");
    expect(getApiErrorMessage(err, { fallback: "保存失败" })).toContain("API 地址配置正确");
  });

  it("字符串兜底已由 options 取代", () => {
    expect(getApiErrorMessage({}, { fallback: "保存失败" })).toBe("保存失败");
    expect(getApiErrorMessage(new Error(""), { fallback: "保存失败" })).toBe("保存失败");
  });
});
