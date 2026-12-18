"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { DEFAULT_PAGE_SIZE, normalizePageResult, totalPages, type PageResult } from "../lib/pagination";

export type UsePagedListOptions = {
  enabled?: boolean;
  resetKey?: string | number;
  pageSize?: number;
  /** 与 ``getApiErrorMessage`` 同签名：可传 options 覆盖兜底文案与提示用的环境变量名。 */
  getErrorMessage?: (error: unknown, options?: { fallback?: string }) => string;
};

function defaultGetErrorMessage(error: unknown, options?: { fallback?: string }): string {
  if (error instanceof Error && error.message.trim()) return error.message;
  return options?.fallback ?? "加载失败";
}

export function usePagedList<T>(fetcher: (page: number, size: number) => Promise<PageResult<T>>, options?: UsePagedListOptions) {
  const enabled = options?.enabled ?? true;
  const resetKey = options?.resetKey ?? "";
  const getErrorMessage = options?.getErrorMessage ?? defaultGetErrorMessage;

  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  const [page, setPage] = useState(1);
  const [size, setSizeState] = useState(options?.pageSize ?? DEFAULT_PAGE_SIZE);
  const [items, setItems] = useState<T[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setPage(1);
  }, [resetKey]);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        const raw = await fetcherRef.current(page, size);
        const res = normalizePageResult<T>(raw);
        if (!cancelled) {
          // 当前页被删空（如删除末页最后一条）：自动退到仍存在的最后一页，而不是停在空页
          const last = totalPages(res.total, size);
          if (res.items.length === 0 && res.total > 0 && page > last) {
            setTotal(res.total);
            setItems([]);
            setPage(last);
            return;
          }
          setItems(res.items);
          setTotal(res.total);
        }
      } catch (e) {
        if (!cancelled) {
          setError(getErrorMessage(e, { fallback: "加载失败" }));
          setItems([]);
          setTotal(0);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [page, size, enabled, resetKey, getErrorMessage]);

  const reload = useCallback(async () => {
    setError(null);
    try {
      const res = normalizePageResult<T>(await fetcherRef.current(page, size));
      const last = totalPages(res.total, size);
      if (res.items.length === 0 && res.total > 0 && page > last) {
        setTotal(res.total);
        setItems([]);
        setPage(last);
        return;
      }
      setItems(res.items);
      setTotal(res.total);
    } catch (e) {
      setError(getErrorMessage(e, { fallback: "加载失败" }));
      throw e;
    }
  }, [page, size, getErrorMessage]);

  const setSize = useCallback((next: number) => {
    setSizeState(next);
    setPage(1);
  }, []);

  const clearError = useCallback(() => setError(null), []);

  return {
    items,
    total,
    page,
    size,
    loading,
    error,
    clearError,
    setPage,
    setSize,
    reload,
  };
}
