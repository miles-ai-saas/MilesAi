import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { usePagedList } from "@/hooks/use-paged-list";

function makeFetcher(getTotal: () => number) {
  return vi.fn(async (page: number, size: number) => {
    const total = getTotal();
    const pages = Math.ceil(total / size);
    if (page > pages) return { items: [], total, page, size };
    const count = page < pages ? size : total - (pages - 1) * size;
    return {
      items: Array.from({ length: count }, (_, i) => `p${page}-${i}`),
      total,
      page,
      size,
    };
  });
}

describe("usePagedList", () => {
  it("末页最后一条被删后自动退到上一页，而不是停在空页", async () => {
    let total = 21;
    const fetcher = makeFetcher(() => total);
    const { result } = renderHook(() => usePagedList(fetcher, { pageSize: 10 }));

    await waitFor(() => expect(result.current.loading).toBe(false));
    act(() => result.current.setPage(3));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.page).toBe(3);
    expect(result.current.items).toHaveLength(1);

    total = 20;
    await act(async () => {
      await result.current.reload();
    });
    await waitFor(() => expect(result.current.page).toBe(2));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.items).toHaveLength(10);
    expect(result.current.total).toBe(20);
  });

  it("reload 失败时抛出错误并记录错误文案", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce({ items: ["a"], total: 1, page: 1, size: 10 })
      .mockRejectedValueOnce(new Error("网络异常"));
    const { result } = renderHook(() => usePagedList(fetcher));

    await waitFor(() => expect(result.current.loading).toBe(false));
    await expect(result.current.reload()).rejects.toThrow("网络异常");
    await waitFor(() => expect(result.current.error).toBe("网络异常"));
  });
});
