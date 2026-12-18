import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useAuthStore } from "@/lib/auth-store";
import { UserMenu } from "../UserMenu";

vi.mock("@/lib/auth-store", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/auth-store")>();
  return {
    ...actual,
    redirectToLogin: vi.fn(),
  };
});

describe("UserMenu 键盘交互", () => {
  beforeEach(() => {
    useAuthStore.setState({
      user: { id: "u1", username: "张三", email: "zhang@example.com", tenant_id: "t1", is_superuser: false, permissions: [] },
    });
  });

  it("打开后焦点进入菜单项，Esc 关闭并把焦点还给触发按钮", async () => {
    render(<UserMenu variant="header" />);
    const trigger = screen.getByRole("button", { name: /张三/ });
    expect(trigger.getAttribute("aria-expanded")).toBe("false");

    fireEvent.click(trigger);
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
    const menu = screen.getByRole("menu", { name: "账户菜单" });
    expect(menu).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "退出登录" })));

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("menu", { name: "账户菜单" })).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("方向键在菜单项间移动", () => {
    render(<UserMenu variant="header" />);
    fireEvent.click(screen.getByRole("button", { name: /张三/ }));
    const item = screen.getByRole("menuitem", { name: "退出登录" });
    expect(document.activeElement).toBe(item);
    fireEvent.keyDown(item, { key: "ArrowDown" });
    expect(document.activeElement).toBe(item);
    fireEvent.keyDown(item, { key: "ArrowUp" });
    expect(document.activeElement).toBe(item);
  });
});
