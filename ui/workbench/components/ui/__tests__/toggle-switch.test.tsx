import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ToggleSwitch } from "../ToggleSwitch";

describe("ToggleSwitch", () => {
  it("以 switch 角色暴露状态，点击切换", () => {
    const onChange = vi.fn();
    render(<ToggleSwitch checked={false} label="停用" onChange={onChange} />);

    const sw = screen.getByRole("switch");
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    expect(onChange).toHaveBeenCalledWith(true);
  });

  it("传入 ariaLabel 时优先作为可访问名称", () => {
    render(<ToggleSwitch checked label="已上架" ariaLabel="服务 平面设计 上架状态" onChange={vi.fn()} />);

    expect(screen.getByRole("switch", { name: "服务 平面设计 上架状态" })).toBeTruthy();
  });

  it("禁用时不可触发", () => {
    const onChange = vi.fn();
    render(<ToggleSwitch checked={false} label="停用" disabled onChange={onChange} />);

    const sw = screen.getByRole("switch");
    expect(sw.hasAttribute("disabled")).toBe(true);
    fireEvent.click(sw);
    expect(onChange).not.toHaveBeenCalled();
  });
});
