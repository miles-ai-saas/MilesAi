/**
 * 守登录页 VM 的三条行为：
 *
 * 1. 成功后按凭证调用 `api.login` 并跳转工作台；
 * 2. 失败后把后端文案透出给用户，且 `loading` 必须复位（否则按钮永久卡在「登录中…」）；
 * 3. 提交时先清上一次错误。
 *
 * 这些行为此前写在 `app/login/page.tsx` 里 —— 路由文件不进任何测试覆盖，
 * 而「loading 复位漏掉」正是这类表单最常见的线上故障（按钮变灰、只能刷新页面）。
 */

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const push = vi.fn();
const login = vi.fn();

vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/api", () => ({ api: { login } }));

const { useLoginPage } = await import("../hooks/use-login-page");

function submitEvent() {
  return { preventDefault: vi.fn() } as unknown as React.FormEvent;
}

describe("useLoginPage", () => {
  beforeEach(() => {
    push.mockReset();
    login.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("登录成功后跳转工作台", async () => {
    login.mockResolvedValueOnce(undefined);
    const { result } = renderHook(() => useLoginPage());

    act(() => {
      result.current.onUsernameChange("alice");
      result.current.onPasswordChange("s3cret");
    });
    await act(async () => {
      await result.current.onSubmit(submitEvent());
    });

    expect(login).toHaveBeenCalledWith("alice", "s3cret");
    expect(push).toHaveBeenCalledWith("/workbench/dashboard");
    expect(result.current.loading).toBe(false);
    expect(result.current.error).toBe("");
  });

  it("登录失败透出后端文案，且 loading 必须复位", async () => {
    login.mockRejectedValueOnce(new Error("用户名或密码错误"));
    const { result } = renderHook(() => useLoginPage());

    await act(async () => {
      await result.current.onSubmit(submitEvent());
    });

    expect(result.current.error).toBe("用户名或密码错误");
    expect(result.current.loading).toBe(false);
    expect(push).not.toHaveBeenCalled();
  });

  it("非 Error 抛出时退化为默认文案", async () => {
    login.mockRejectedValueOnce("boom");
    const { result } = renderHook(() => useLoginPage());

    await act(async () => {
      await result.current.onSubmit(submitEvent());
    });

    expect(result.current.error).toBe("登录失败");
  });

  it("重新提交时先清掉上一次错误", async () => {
    login.mockRejectedValueOnce(new Error("第一次失败"));
    const { result } = renderHook(() => useLoginPage());

    await act(async () => {
      await result.current.onSubmit(submitEvent());
    });
    expect(result.current.error).toBe("第一次失败");

    login.mockRejectedValueOnce(new Error("第二次失败"));
    await act(async () => {
      await result.current.onSubmit(submitEvent());
    });
    expect(result.current.error).toBe("第二次失败");
  });
});
