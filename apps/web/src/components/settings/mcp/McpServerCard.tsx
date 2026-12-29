"use client";

import React from "react";
import { OwnerBadge } from "../Owner";
import { Badge, type BadgeTone } from "../../ui/Badge";
import {
    ExternalLink,
  Globe,
  Pencil,
  Radio,
  RefreshCw,
  Server,
  Terminal,
  Trash2,
  Zap,
} from "lucide-react";
import { McpMemberEnv } from "./McpMemberEnv";
import { McpToolChangesPanel } from "./McpToolChangesPanel";
import { MarkdownRenderer } from "../../MarkdownRenderer";
import { Disclosure } from "../../ui/Disclosure";
import { triggerOf } from "../../../lib/mcp-guidance";
import { McpRunnerStatus, McpServerConfig } from "../../../types/mission";

export function TransportIcon({ transport: t }: { transport: string }) {
  switch (t) {
    case "stdio":
      return <Terminal className="w-3.5 h-3.5 text-amber-400" />;
    case "sse":
      return <Radio className="w-3.5 h-3.5 text-cyan" />;
    case "streamable_http":
    case "http":
      return <Globe className="w-3.5 h-3.5 text-blue-400" />;
    case "websocket":
      return <Zap className="w-3.5 h-3.5 text-emerald-400" />;
    default:
      return <Server className="w-3.5 h-3.5 text-neutral-400" />;
  }
}

export const STATUS_TONE: Record<McpServerConfig["status"], BadgeTone> = {
  connected: "success",
  needs_sign_in: "warning",
  awaits_caller: "neutral",
  error: "danger",
  probing: "neutral",
  offline: "neutral",
};

/** The words a server's status is shown with. */
export function statusLabel(status: McpServerConfig["status"]): string {
  if (status === "awaits_caller") return "waits for its caller";
  return status === "needs_sign_in" ? "sign-in required" : status;
}

interface McpServerCardProps {
  server: McpServerConfig;
  canManage: boolean;
  probing: boolean;
  onProbe: (id: string) => void;
  onDelete: (id: string, name: string) => void;
  /** Open the edit form. */
  onEdit: (server: McpServerConfig) => void;
  onAuthorize: (id: string) => void;
  /** The MCP runner, for command servers (null while unknown). */
  runner: McpRunnerStatus | null;
  /** The member's own environment values changed. */
  onMemberEnvChanged: () => void;
  /** Changed tools were accepted. */
  onToolsAccepted: () => void;
}

/** One connected MCP server, in the right pane of Settings → MCP servers: its status, tools and
 *  the actions its owner may take. */
export const McpServerCard: React.FC<McpServerCardProps> = ({
  server,
  canManage,
  probing,
  onProbe,
  onDelete,
  onEdit,
  onAuthorize,
  runner,
  onMemberEnvChanged,
  onToolsAccepted,
}) => {
  const isOAuth = server.auth_type === "oauth2";

  return (
    <div
      data-testid="mcp-server-card"
      data-server-name={server.name}
      className="space-y-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/60 pb-3">
        <div className="flex items-center gap-3 flex-1 min-w-0">
          <div className="p-2 rounded-lg bg-surface-elevated border border-border shrink-0">
            <TransportIcon transport={server.transport} />
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className="text-xs font-semibold text-foreground truncate">
                {server.name}
              </span>
              <OwnerBadge owned={server} />
              <Badge tone="neutral" shape="tag">{server.transport}</Badge>
              <Badge tone={STATUS_TONE[server.status] ?? "neutral"} shape="pill">
                <span
                  className={`w-1 h-1 rounded-full ${
                    server.status === "connected" ? "bg-emerald-400" : "bg-neutral-400"
                  }`}
                />
                {statusLabel(server.status)}
              </Badge>
            </div>
            <p className="text-[11px] text-muted-foreground truncate mt-0.5">
              {server.endpoint_or_command}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {isOAuth && (canManage || server.oauth_mode === "member") && (
            <button
              type="button"
              onClick={() => onAuthorize(server.id)}
              className="px-2 py-1 rounded-lg border border-brand/30 bg-brand/10 hover:bg-brand/20 text-brand text-[11px] font-semibold transition-all flex items-center gap-1 cursor-pointer"
              title="Authenticate via OAuth 2.1 PKCE"
            >
              <ExternalLink className="w-3 h-3" />
              <span data-testid="mcp-sign-in-button">
                {server.oauth_mode === "member"
                  ? server.oauth_status === "connected"
                    ? "Reconnect my account"
                    : "Sign in with my account"
                  : server.oauth_status === "connected" && server.status !== "needs_sign_in"
                    ? "Reconnect"
                    : "Sign in"}
              </span>
            </button>
          )}

          <button
            type="button"
            onClick={() => onProbe(server.id)}
            disabled={probing}
            className="px-2 py-1 rounded-lg border border-border bg-surface-elevated hover:bg-surface-elevated/80 text-[11px] text-neutral-300 transition-all flex items-center gap-1 cursor-pointer disabled:opacity-50"
            title="Refresh / probe active tools"
          >
            <RefreshCw
              className={`w-3 h-3 ${probing ? "animate-spin text-brand" : ""}`}
            />
            <span>{server.tools_count ?? 0} TOOLS</span>
          </button>

          {canManage && !server.is_builtin && (
            <button
              type="button"
              onClick={() => onEdit(server)}
              className="p-1 rounded-lg hover:bg-surface-elevated text-neutral-500 hover:text-foreground transition-colors cursor-pointer"
              title="Edit server"
              aria-label={`Edit ${server.name}`}
            >
              <Pencil className="w-3.5 h-3.5" />
            </button>
          )}

          {canManage && (
            <button
              type="button"
              onClick={() => onDelete(server.id, server.name)}
              className="p-1 rounded-lg hover:bg-rose-950/40 text-neutral-500 hover:text-rose-400 transition-colors cursor-pointer"
              title="Remove server"
            >
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          )}

        </div>
      </div>

      <div className="space-y-3">
          {server.transport === "stdio" && (
            <div data-testid="command-details" className="space-y-1.5 text-xs text-neutral-600 dark:text-neutral-300">
              <p>
                Command server: started on the MCP runner for each turn that uses it and stopped when the turn ends.
                {(server.scope === "org" || server.scope === "team") && (server.overridable_env?.length ?? 0) > 0 &&
                  ` Members can set their own ${server.overridable_env?.join(", ")}.`}
              </p>
              {runner && !runner.available && (
                <p role="status" className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-2 text-amber-700 dark:text-amber-300">
                  {runner.detail} Its tools are unavailable until the runner is.
                </p>
              )}
              {canManage && server.install_command && (
                <pre className="max-h-32 overflow-auto rounded-lg border border-border/60 bg-surface-card p-2 font-mono text-[12px]">
                  {server.install_command}
                </pre>
              )}
            </div>
          )}
          {server.transport === "stdio" && (server.scope === "org" || server.scope === "team") && (server.overridable_env?.length ?? 0) > 0 && (
            <McpMemberEnv serverId={server.id} onChanged={onMemberEnvChanged} />
          )}
          {server.guidance && (
            <Disclosure
              summary={
                <span className="text-xs">
                  <span className="font-medium text-neutral-600 dark:text-neutral-300">Agent guidance:</span>{" "}
                  <span data-testid="mcp-guidance-trigger" className="text-neutral-600 dark:text-neutral-400">
                    {triggerOf(server.guidance)}
                  </span>
                </span>
              }
              testId="mcp-guidance-card-toggle"
            >
              <div className="rounded-lg border border-border/60 bg-surface-card p-3 text-sm" data-testid="mcp-guidance-body">
                <MarkdownRenderer content={server.guidance} />
              </div>
            </Disclosure>
          )}

          {server.tool_changes && (
            <McpToolChangesPanel
              serverId={server.id}
              changes={server.tool_changes}
              canManage={canManage}
              shared={server.scope === "org" || server.scope === "team"}
              onAccepted={onToolsAccepted}
            />
          )}
          {server.tools_truncated && (
            <p role="status" className="text-xs text-amber-700 dark:text-amber-300">
              This server offers more tools than are read: only the first ones reach the agent.
            </p>
          )}

          <div>
            <div className="text-xs font-medium text-neutral-600 dark:text-neutral-300 mb-1.5">
              Exposed Tool Schemas ({server.tools?.length || 0}):
            </div>
            {server.tools && server.tools.length > 0 ? (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 max-h-48 overflow-y-auto">
                {server.tools.map((t, idx) => (
                  <div
                    key={idx}
                    className="p-2 rounded-lg bg-surface-card/80 border border-border/60 text-xs space-y-0.5"
                  >
                    <div className="font-semibold text-brand flex items-center gap-1.5">
                      <Zap className="w-3 h-3 text-brand" />
                      <span>{t.name}</span>
                    </div>
                    <p className="text-[11px] text-muted-foreground line-clamp-2">
                      {t.description || "No description provided"}
                    </p>
                    {t.parameters_summary && (
                      <div className="text-[10px] text-neutral-400 truncate">
                        {t.parameters_summary}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <div className="text-xs text-neutral-500 py-1 italic">
                No tools currently indexed. Run live probe to sync.
              </div>
            )}
          </div>
      </div>
    </div>
  );
};
