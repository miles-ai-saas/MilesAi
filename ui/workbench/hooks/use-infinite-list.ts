"use client";

/**
 * 滚动加载更多（链路 §5 对话页智能体列表等）：首屏 replace，后续 append。
 * 与 `usePagedList` 二选一，勿混用同一数据源。
 *
 * 翻页失败必须暴露成可重试的错误态：否则哨兵仍在可视区内，底部观察器会在
 * 「失败 → 停止 loading → 再次触发」之间死循环打接口。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { getApiErrorMessage } from "@/lib/api-error";
import type { PageResult } from "@/lib/types";
import { DEFAULT_PAGE_SIZE, normalizePageResult } from "@/lib/pagination";

export function useInfiniteList<T>(
  fetcher: (page: number, size: number) => Promise<PageResult<T>>,
  options?: { enabled?: boolean; resetKey?: string | number; pageSize?: number },
) {
  const enabled = options?.enabled ?? true;
  const pageSize = options?.pageSize ?? DEFAULT_PAGE_SIZE;
  const resetKey = options?.resetKey ?? "";

  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  /** 每次重置 / 重新加载自增，丢弃旧请求的回包（含还在路上的 loadMore） */
  const generationRef = useRef(0);

  const [page, setPage] = useState(1);
  const [items, setItems] = useState<T[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const hasMore = items.length < total;

  const loadPage = useCallback(
    async (targetPage: number) => {
      const raw = await fetcherRef.current(targetPage, pageSize);
      return normalizePageResult<T>(raw);
    },
    [pageSize],
  );

  useEffect(() => {
    if (!enabled) return;
    const generation = ++generationRef.current;
    setLoading(true);
    setError(null);
    setItems([]);
    setTotal(0);
    setPage(1);
    (async () => {
      try {
        const res = await loadPage(1);
        if (generationRef.current !== generation) return;
        setItems(res.items);
        setTotal(res.total);
      } catch (e) {
        if (generationRef.current !== generation) return;
        setError(getApiErrorMessage(e, "加载失败"));
      } finally {
        if (generationRef.current === generation) setLoading(false);
      }
    })();
    return () => {
      generationRef.current += 1;
    };
  }, [enabled, resetKey, loadPage]);

  const loadMore = useCallback(async () => {
    if (!enabled || loading || loadingMore || !hasMore || error) return;
    const generation = generationRef.current;
    setLoadingMore(true);
    setError(null);
    try {
      const res = await loadPage(page + 1);
      if (generationRef.current !== generation) return;
      setTotal(res.total);
      setPage((prev) => prev + 1);
      setItems((prev) => [...prev, ...res.items]);
    } catch (e) {
      if (generationRef.current !== generation) return;
      setError(getApiErrorMessage(e, "加载更多失败"));
    } finally {
      if (generationRef.current === generation) setLoadingMore(false);
    }
  }, [enabled, loading, loadingMore, hasMore, error, page, loadPage]);

  const reload = useCallback(async () => {
    const generation = ++generationRef.current;
    setLoading(true);
    setError(null);
    try {
      const res = await loadPage(1);
      if (generationRef.current !== generation) return;
      setPage(1);
      setItems(res.items);
      setTotal(res.total);
    } catch (e) {
      if (generationRef.current !== generation) return;
      setError(getApiErrorMessage(e, "加载失败"));
    } finally {
      if (generationRef.current === generation) setLoading(false);
    }
  }, [loadPage]);

  const clearError = useCallback(() => setError(null), []);

  return {
    items,
    total,
    page,
    size: pageSize,
    loading,
    loadingMore,
    hasMore,
    error,
    clearError,
    loadMore,
    reload,
  };
}
