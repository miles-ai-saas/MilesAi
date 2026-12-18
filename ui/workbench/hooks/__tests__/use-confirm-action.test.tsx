import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useConfirmAction } from "@/hooks/use-confirm-action";

function Harness({ onConfirm }: { onConfirm: () => Promise<void> }) {
  const { requestConfirm, confirmDialog } = useConfirmAction();
  return (
    <>
      <button
        type="button"
        onClick={() =>
          requestConfirm({
            title: "删除模板",
            message: "确定删除？",
            destructive: true,
            confirmLabel: "确认删除",
            onConfirm,
          })
        }
      >
        打开
      </button>
      {confirmDialog}
    </>
  );
}

describe("useConfirmAction", () => {
  it("确认回调失败时在弹窗内提示并保持打开，可再次重试", async () => {
    const onConfirm = vi.fn().mockRejectedValueOnce(new Error("网络异常")).mockResolvedValueOnce(undefined);
    render(<Harness onConfirm={onConfirm} />);

    fireEvent.click(screen.getByRole("button", { name: "打开" }));
    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));

    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("网络异常"));
    expect(screen.getByRole("dialog")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(onConfirm).toHaveBeenCalledTimes(2);
  });
});
