"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "@/lib/api";
import { getApiErrorMessage } from "@/lib/api-error";
import { useRequireAuth } from "@/lib/auth-store";
import { useKbMeta } from "@/features/kb";
import { useMonitorMeta } from "@/features/monitor/hooks/use-monitor-meta";
import type { AgentSlaReport, AlertConfig, ModelUsageReport, MonitorReport, MonitorTrends } from "@/lib/types";

export type MonitorTab = "overview" | "trends" | "usage" | "sla" | "health" | "alerts";

export type MonitorHealthPayload = {
  healthy?: boolean;
  status?: string;
  components?: Record<string, unknown>;
};

/** 被缓存的 Tab 数据加载状态 */
type TabLoadingMap = Partial<Record<MonitorTab, boolean>>;

/** 各 Tab 最近一次加载失败原因（切 Tab 后仍保留各自错误，重试成功即清除） */
type TabErrorMap = Partial<Record<MonitorTab, string>>;

export function useMonitorPage() {
  const { ready } = useRequireAuth();
  const monitorMeta = useMonitorMeta(ready);
  const kbMeta = useKbMeta(ready);
  const [trendDays, setTrendDays] = useState(7);
  const [tab, setTab] = useState<MonitorTab>("overview");

  // ── 各 Tab 数据 ──
  const [report, setReport] = useState<MonitorReport | null>(null);
  const [trends, setTrends] = useState<MonitorTrends | null>(null);
  const [modelUsage, setModelUsage] = useState<ModelUsageReport | null>(null);
  const [agentSla, setAgentSla] = useState<AgentSlaReport | null>(null);
  const [health, setHealth] = useState<MonitorHealthPayload | null>(null);
  const defaultAlerts: AlertConfig = {
    enabled: false,
    webhook_url: "",
    email_notify_to: "",
    notify_on_task_failed: true,
    notify_on_health_degraded: true,
    notify_on_tokens_monthly_threshold: true,
    tokens_monthly_warn_percent: 80,
  };
  const [alerts, setAlerts] = useState<AlertConfig>(defaultAlerts);
  const [alertMsg, setAlertMsg] = useState("");
  const [redisInfo, setRedisInfo] = useState<Record<string, unknown> | null>(null);
  const [workerInfo, setWorkerInfo] = useState<Record<string, unknown> | null>(null);

  // ── 各 Tab 独立 loading / error 状态 ──
  const [tabLoading, setTabLoading] = useState<TabLoadingMap>({});
  const [tabError, setTabError] = useState<TabErrorMap>({});
  const [alertsBusy, setAlertsBusy] = useState<"save" | "test" | null>(null);

  const clearTabError = useCallback((key: MonitorTab) => {
    setTabError((p) => (p[key] == null ? p : { ...p, [key]: undefined }));
  }, []);
  const setTabFailure = useCallback((key: MonitorTab, e: unknown, fallback: string) => {
    setTabError((p) => ({ ...p, [key]: getApiErrorMessage(e, fallback) }));
  }, []);

  /** 标记哪些 Tab 的数据已加载完成（避免重复请求） */
  const loaded = useRef(new Set<MonitorTab>());

  // ── Tab 级加载函数（幂等：已加载则跳过） ──

  const loadOverview = useCallback(async () => {
    if (loaded.current.has("overview")) return;
    setTabLoading((p) => ({ ...p, overview: true }));
    clearTabError("overview");
    try {
      const [r, t] = await Promise.all([api.getMonitorReport(), api.getMonitorTrends(trendDays)]);
      setReport(r);
      setTrends(t);
      loaded.current.add("overview");
      clearTabError("overview");
    } catch (e) {
      // 加载失败不写 loaded：下次进入该 Tab 或点击重试会重新拉取
      setTabFailure("overview", e, "概览加载失败，请稍后重试");
    } finally {
      setTabLoading((p) => ({ ...p, overview: false }));
    }
  }, [trendDays, clearTabError, setTabFailure]);

  const loadTrends = useCallback(async () => {
    if (loaded.current.has("trends")) return;
    setTabLoading((p) => ({ ...p, trends: true }));
    clearTabError("trends");
    try {
      // trends 数据在 loadOverview 时已拉取，这里保证 report 也已加载
      const [r, t] = await Promise.all([api.getMonitorReport(), api.getMonitorTrends(trendDays)]);
      if (!loaded.current.has("overview")) {
        setReport(r);
        loaded.current.add("overview");
      }
      setTrends(t);
      loaded.current.add("trends");
      clearTabError("trends");
    } catch (e) {
      setTabFailure("trends", e, "趋势数据加载失败，请稍后重试");
    } finally {
      setTabLoading((p) => ({ ...p, trends: false }));
    }
  }, [trendDays, clearTabError, setTabFailure]);

  const loadUsage = useCallback(async () => {
    if (loaded.current.has("usage")) return;
    setTabLoading((p) => ({ ...p, usage: true }));
    clearTabError("usage");
    try {
      const u = await api.getMonitorModelUsage(trendDays);
      setModelUsage(u);
      loaded.current.add("usage");
      clearTabError("usage");
    } catch (e) {
      setTabFailure("usage", e, "模型用量加载失败，请稍后重试");
    } finally {
      setTabLoading((p) => ({ ...p, usage: false }));
    }
  }, [trendDays, clearTabError, setTabFailure]);

  const loadSla = useCallback(async () => {
    if (loaded.current.has("sla")) return;
    setTabLoading((p) => ({ ...p, sla: true }));
    clearTabError("sla");
    try {
      const s = await api.getMonitorAgentSla(trendDays);
      setAgentSla(s);
      loaded.current.add("sla");
      clearTabError("sla");
    } catch (e) {
      setTabFailure("sla", e, "SLA 数据加载失败，请稍后重试");
    } finally {
      setTabLoading((p) => ({ ...p, sla: false }));
    }
  }, [trendDays, clearTabError, setTabFailure]);

  const loadHealth = useCallback(async () => {
    if (loaded.current.has("health")) return;
    setTabLoading((p) => ({ ...p, health: true }));
    clearTabError("health");
    try {
      const h = await api.getMonitorHealth();
      setHealth(h);
      void api
        .getRedisInfo()
        .then(setRedisInfo)
        .catch(() => {});
      void api
        .getWorkerInfo()
        .then(setWorkerInfo)
        .catch(() => {});
      loaded.current.add("health");
      clearTabError("health");
    } catch (e) {
      setTabFailure("health", e, "系统健康状态加载失败，请稍后重试");
    } finally {
      setTabLoading((p) => ({ ...p, health: false }));
    }
  }, [clearTabError, setTabFailure]);

  const loadAlerts = useCallback(async () => {
    if (loaded.current.has("alerts")) return;
    setTabLoading((p) => ({ ...p, alerts: true }));
    clearTabError("alerts");
    try {
      const a = await api.getAlertConfig();
      setAlerts({ ...defaultAlerts, ...a });
      loaded.current.add("alerts");
      clearTabError("alerts");
    } catch (e) {
      setTabFailure("alerts", e, "告警配置加载失败，请稍后重试");
    } finally {
      setTabLoading((p) => ({ ...p, alerts: false }));
    }
  }, [clearTabError, setTabFailure]);

  // ── 页面挂载／Tab 切换／趋势天数变化时按需加载 ──

  // 页面首次就绪：只加载概览 Tab 数据
  useEffect(() => {
    if (!ready) return;
    void loadOverview();
  }, [ready, loadOverview]);

  // Tab 切换时：按需加载目标 Tab 数据
  useEffect(() => {
    if (!ready) return;
    switch (tab) {
      case "overview":
        void loadOverview();
        break;
      case "trends":
        void loadTrends();
        break;
      case "usage":
        void loadUsage();
        break;
      case "sla":
        void loadSla();
        break;
      case "health":
        void loadHealth();
        break;
      case "alerts":
        void loadAlerts();
        break;
    }
  }, [ready, tab, loadOverview, loadTrends, loadUsage, loadSla, loadHealth, loadAlerts]);

  // 趋势天数变化：只刷新 trends / modelUsage / sla（如果对应 Tab 已加载过）
  useEffect(() => {
    if (!ready) return;
    // 标记对应 Tab 为未加载，下次切换时会自动刷新
    loaded.current.delete("overview");
    loaded.current.delete("trends");
    loaded.current.delete("usage");
    loaded.current.delete("sla");
    // 如果当前正在看这些 Tab，立即刷新
    if (tab === "overview") void loadOverview();
    else if (tab === "trends") void loadTrends();
    else if (tab === "usage") void loadUsage();
    else if (tab === "sla") void loadSla();
  }, [trendDays]); // eslint-disable-line react-hooks/exhaustive-deps

  // 手动刷新：重置所有标记，重新加载当前 Tab
  const reload = useCallback(() => {
    loaded.current.clear();
    // 触发当前 Tab 重新加载
    setTabLoading((p) => ({ ...p, [tab]: true }));
    clearTabError(tab);
    (async () => {
      try {
        switch (tab) {
          case "overview": {
            const [r, t] = await Promise.all([api.getMonitorReport(), api.getMonitorTrends(trendDays)]);
            setReport(r);
            setTrends(t);
            loaded.current.add("overview");
            break;
          }
          case "trends": {
            const [r, t] = await Promise.all([api.getMonitorReport(), api.getMonitorTrends(trendDays)]);
            setReport(r);
            setTrends(t);
            loaded.current.add("trends");
            break;
          }
          case "usage": {
            const u = await api.getMonitorModelUsage(trendDays);
            setModelUsage(u);
            loaded.current.add("usage");
            break;
          }
          case "sla": {
            const s = await api.getMonitorAgentSla(trendDays);
            setAgentSla(s);
            loaded.current.add("sla");
            break;
          }
          case "health": {
            const h = await api.getMonitorHealth();
            setHealth(h);
            void api
              .getRedisInfo()
              .then(setRedisInfo)
              .catch(() => {});
            void api
              .getWorkerInfo()
              .then(setWorkerInfo)
              .catch(() => {});
            loaded.current.add("health");
            break;
          }
          case "alerts": {
            const a = await api.getAlertConfig();
            setAlerts({ ...defaultAlerts, ...a });
            loaded.current.add("alerts");
            break;
          }
        }
        clearTabError(tab);
      } catch (e) {
        setTabFailure(tab, e, "加载失败，请稍后重试");
      } finally {
        setTabLoading((p) => ({ ...p, [tab]: false }));
      }
    })();
  }, [tab, trendDays, clearTabError, setTabFailure]);

  const onSaveAlerts = async () => {
    if (alertsBusy) return;
    setAlertsBusy("save");
    setAlertMsg("");
    try {
      await api.saveAlertConfig(alerts);
      setAlertMsg("告警配置已保存");
    } catch (e) {
      setAlertMsg(getApiErrorMessage(e, "保存告警配置失败，请稍后重试"));
    } finally {
      setAlertsBusy(null);
    }
  };

  const onTestAlert = async () => {
    if (alertsBusy) return;
    setAlertsBusy("test");
    setAlertMsg("");
    try {
      const res = await api.testAlertConfig(alerts);
      setAlertMsg(res.ok ? "测试通知已发送" : res.message || "发送失败");
    } catch (e) {
      setAlertMsg(getApiErrorMessage(e, "发送测试通知失败，请稍后重试"));
    } finally {
      setAlertsBusy(null);
    }
  };

  const statCards = useMemo(() => {
    if (!report) return [];
    return [
      { label: "知识库", value: String(report.stats.knowledge_bases), hint: "租户内知识库总数" },
      { label: "文档", value: String(report.stats.documents), hint: "已上传文档数量" },
      { label: "智能体", value: String(report.stats.agents), hint: "已创建智能体" },
      { label: "流程", value: String(report.stats.flows), hint: "流程编排数量" },
      { label: "今日拦截", value: String(report.stats.intercept_logs_today), hint: "合规拦截次数" },
      { label: "待处理文档", value: String(report.stats.pending_documents), hint: "排队或处理中" },
      { label: "应用安装", value: String(report.marketplace_installs), hint: "应用市场安装数" },
      {
        label: "异步任务",
        value: String(report.tasks.total),
        hint: `成功 ${report.tasks.success} · 失败 ${report.tasks.failed} · 运行 ${report.tasks.running}`,
      },
    ];
  }, [report]);

  const onTabChange = (k: string) => {
    setTab(k as MonitorTab);
    setAlertMsg("");
  };

  /** 统合 loading：页面初始 loading 或当前 Tab 正在加载 */
  const loading = ready ? (tabLoading[tab] ?? false) : true;
  /** 当前 Tab 的加载失败原因；切到其他 Tab 不会串台 */
  const error = tabError[tab] ?? null;

  return {
    monitorMeta,
    kbMeta,
    trendDays,
    setTrendDays,
    tab,
    setTab,
    tabLoading,
    loading,
    error,
    alertsBusy,
    report,
    trends,
    modelUsage,
    agentSla,
    health,
    alerts,
    setAlerts,
    alertMsg,
    setAlertMsg,
    redisInfo,
    workerInfo,
    reload,
    onSaveAlerts,
    onTestAlert,
    statCards,
    onTabChange,
  };
}

export type MonitorPageVm = ReturnType<typeof useMonitorPage>;
