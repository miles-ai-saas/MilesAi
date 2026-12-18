import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useInfiniteList } from "@/hooks/use-infinite-list";

function page(items: string[], total: number) {
  return { items, total, page: 1, size: 20 } as unknown as { items: string[]; total: number; page: number; size: number };
}

describe("useInfiniteList", () => {
  it("首屏加载第 1 页并支持追加下一页", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(page(["a", "b"], 3))
      .mockResolvedValueOnce(page(["c"], 3));
    const { result } = renderHook(() => useInfiniteList(fetcher, { pageSize: 2 }));

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.items).toEqual(["a", "b"]);
    expect(result.current.hasMore).toBe(true);

    await act(async () => {
      await result.current.loadMore();
    });
    expect(result.current.items).toEqual(["a", "b", "c"]);
    expect(result.current.hasMore).toBe(false);
  });

  it("翻页失败进入错误态，错误期间不再继续 loadMore", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(page(["a", "b"], 5)).mockRejectedValueOnce(new Error("网络异常"));
    const { result } = renderHook(() => useInfiniteList(fetcher, { pageSize: 2 }));

    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {
      await result.current.loadMore();
    });
    expect(result.current.error).toBe("网络异常");
    expect(result.current.items).toEqual(["a", "b"]);

    await act(async () => {
      await result.current.loadMore();
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("retry 通过 reload 清空错误并回到第 1 页", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(page(["a", "b"], 5))
      .mockRejectedValueOnce(new Error("超时"))
      .mockResolvedValueOnce(page(["x", "y"], 5));
    const { result } = renderHook(() => useInfiniteList(fetcher, { pageSize: 2 }));

    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {
      await result.current.loadMore();
    });
    expect(result.current.error).toBe("超时");

    await act(async () => {
      result.current.clearError();
      await result.current.reload();
    });
    expect(result.current.error).toBeNull();
    expect(result.current.items).toEqual(["x", "y"]);
    expect(result.current.page).toBe(1);
  });
});
