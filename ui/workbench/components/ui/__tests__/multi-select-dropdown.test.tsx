import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { MultiSelectDropdown } from "../MultiSelectDropdown";

const options = [
  { value: "a", label: "平面设计" },
  { value: "b", label: "空间设计" },
];

describe("MultiSelectDropdown", () => {
  it("展开面板使用 group 语义并展示复选框", () => {
    render(<MultiSelectDropdown options={options} value={["a"]} onChange={vi.fn()} panelTitle="业务线" />);

    const trigger = screen.getByRole("button", { name: "平面设计" });
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(trigger);
    expect(trigger.getAttribute("aria-expanded")).toBe("true");

    const group = screen.getByRole("group", { name: "业务线" });
    expect(group).toBeTruthy();
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes).toHaveLength(2);
    expect((boxes[0] as HTMLInputElement).checked).toBe(true);
    expect((boxes[1] as HTMLInputElement).checked).toBe(false);
  });

  it("勾选项会回传新数组，移除标签也会回传", () => {
    const onChange = vi.fn();
    render(<MultiSelectDropdown options={options} value={["a"]} onChange={onChange} panelTitle="业务线" />);

    fireEvent.click(screen.getByRole("button", { name: "平面设计" }));
    fireEvent.click(screen.getAllByRole("checkbox")[1]);
    expect(onChange).toHaveBeenLastCalledWith(["a", "b"]);

    fireEvent.click(screen.getByRole("button", { name: "移除 平面设计" }));
    expect(onChange).toHaveBeenLastCalledWith([]);
  });

  it("按 Esc 关闭面板", () => {
    render(<MultiSelectDropdown options={options} value={[]} onChange={vi.fn()} />);
    const trigger = screen.getByRole("button", { name: "请选择" });
    fireEvent.click(trigger);
    expect(screen.getByRole("group")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("group")).toBeNull();
  });
});
