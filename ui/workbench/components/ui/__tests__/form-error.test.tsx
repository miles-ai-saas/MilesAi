import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { FormError } from "../FormError";

describe("FormError", () => {
  it("以 alert 角色展示错误并关联 id", () => {
    render(<FormError id="err-1" message="分包名称必填" />);

    const alert = screen.getByRole("alert");
    expect(alert.textContent).toBe("分包名称必填");
    expect(alert.getAttribute("id")).toBe("err-1");
  });

  it("错误出现或变化时把焦点移到提示上", () => {
    const { rerender } = render(<FormError message="" />);
    expect(document.activeElement).toBe(document.body);

    rerender(<FormError message="请填写档位名" />);
    expect(document.activeElement).toBe(screen.getByRole("alert"));

    document.body.focus();
    rerender(<FormError message="编码只能用小写字母" />);
    expect(document.activeElement).toBe(screen.getByRole("alert"));
  });
});
