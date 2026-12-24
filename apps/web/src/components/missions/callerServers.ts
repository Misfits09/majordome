"use client";

import { useEffect, useState } from "react";
import type { McpServerConfig } from "../../types/mission";

/** The MCP servers that take their credentials from the caller of a run. */
export function useCallerServers(enabled = true): McpServerConfig[] {
  const [servers, setServers] = useState<McpServerConfig[]>([]);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    fetch("/v1/mcp/servers")
      .then((res) => (res.ok ? res.json() : []))
      .then((list: McpServerConfig[]) => !cancelled && setServers(Array.isArray(list) ? list.filter((s) => s.caller_values?.length) : []))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [enabled]);
  return servers;
}
