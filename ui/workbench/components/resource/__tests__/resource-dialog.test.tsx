import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import { ResourceDialog } from "../ResourceDialog";

describe("ResourceDialog", () => {
  it("提供对话框语义与标题 / 描述关联", async () => {
    render(
      <ResourceDialog open title="编辑预算档" description="编码不可修改" onClose={vi.fn()}>
        <input aria-label="档位名" />
      </ResourceDialog>,
    );

    const dialog = screen.getByRole("dialog");
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    expect(dialog.getAttribute("aria-labelledby")).toBeTruthy();
    expect(dialog.getAttribute("aria-describedby")).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(dialog));
  });

  it("按 Esc 关闭，关闭后焦点还给触发按钮", async () => {
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>
            打开
          </button>
          <ResourceDialog open={open} title="标题" onClose={() => setOpen(false)}>
            <button type="button">确认</button>
          </ResourceDialog>
        </>
      );
    }
    render(<Harness />);
    const trigger = screen.getByRole("button", { name: "打开" });
    trigger.focus();
    fireEvent.click(trigger);
    await waitFor(() => expect(screen.getByRole("dialog")).toBeTruthy());

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(document.activeElement).toBe(trigger);
  });

  it("Tab 焦点在弹层内循环", async () => {
    render(
      <ResourceDialog open title="标题" onClose={vi.fn()} footer={<button type="button">保存</button>}>
        <input aria-label="字段" />
      </ResourceDialog>,
    );
    const dialog = screen.getByRole("dialog");
    await waitFor(() => expect(document.activeElement).toBe(dialog));

    const closeBtn = screen.getByRole("button", { name: "关闭" });
    const saveBtn = screen.getByRole("button", { name: "保存" });

    // 从头开始按 Tab：焦点先落在首个可聚焦控件（关闭按钮）
    fireEvent.keyDown(window, { key: "Tab" });
    expect(document.activeElement).toBe(closeBtn);

    // 在最后一个控件上按 Tab：绕回第一个
    saveBtn.focus();
    fireEvent.keyDown(window, { key: "Tab" });
    expect(document.activeElement).toBe(closeBtn);

    // 在第一个控件上按 Shift+Tab：绕回最后一个
    closeBtn.focus();
    fireEvent.keyDown(window, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(saveBtn);
  });
});
