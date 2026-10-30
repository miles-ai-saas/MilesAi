/** 智能体 JSON 包下载与文件名规范化。 */

import type { AgentPackage } from "@/lib/types";

export function agentPackageDownloadName(name: string): string {
  const safe = name.replace(/[^a-zA-Z0-9\u4e00-\u9fff]+/g, "_").replace(/^_|_$/g, "") || "agent";
  return `${safe}.json`;
}

export function downloadAgentPackage(pkg: AgentPackage, name: string): void {
  const blob = new Blob([JSON.stringify(pkg, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = agentPackageDownloadName(name);
  a.click();
  URL.revokeObjectURL(url);
}

export function parseAgentPackageJson(text: string): AgentPackage {
  const raw = JSON.parse(text) as unknown;
  if (!raw || typeof raw !== "object") {
    throw new Error("JSON 格式错误：根节点须为对象");
  }
  const obj = raw as Record<string, unknown>;
  const agent = (obj.agent && typeof obj.agent === "object" ? obj.agent : obj) as Record<string, unknown>;
  if (typeof agent.name !== "string" || !agent.name.trim()) {
    throw new Error("JSON 格式错误：需要 agent.name（或顶层 name）");
  }
  return {
    version: typeof obj.version === "string" ? obj.version : "1.0",
    agent: agent as AgentPackage["agent"],
  };
}
