"use client";

import { useConfirm } from "../../../components/ui/ConfirmDialog";
import { SettingsPage } from "../../../components/settings/SettingsPage";

import React, { useState, useEffect, useCallback } from "react";
import { McpRunnerStatus, McpServerConfig } from "../../../types/mission";
import { Server, CheckCircle2, AlertCircle } from "lucide-react";
import { McpServerCard, STATUS_TONE, TransportIcon, statusLabel } from "../../../components/settings/mcp/McpServerCard";
import { McpServerForm } from "../../../components/settings/mcp/McpServerForm";
import { SchemaSettingsForm } from "../../../components/settings/SchemaSettingsForm";
import { ResourceBrowser } from "../../../components/settings/resources/ResourceBrowser";
import { Badge } from "../../../components/ui/Badge";
import { useMoveConfirmation } from "../../../components/settings/Owner";
import { hasCapability } from "../../../lib/access";
import { useOwnedSections } from "../../../lib/useOwnedSections";
import { canManageOwner, ownerKey, type OwnerKey } from "../../../lib/ownership";

const SIGN_IN_MESSAGE = "majordome-mcp-sign-in";

export default function McpSettingsPage() {
  const [confirm, confirmDialog] = useConfirm();
  const [confirmMove, moveDialog] = useMoveConfirmation();

  const [servers, setServers] = useState<McpServerConfig[]>([]);
  const [runner, setRunner] = useState<McpRunnerStatus | null>(null);
  const [probingId, setProbingId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // The registration form is mounted fresh each time it opens, so it needs no reset.
  const [showAddForm, setShowAddForm] = useState(false);
  const [editingServer, setEditingServer] = useState<McpServerConfig | null>(null);
  const [formOwner, setFormOwner] = useState<OwnerKey>("me");

  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [successBanner, setSuccessBanner] = useState<string | null>(null);

  const fetchServers = useCallback(async () => {
    try {
      const res = await fetch("/v1/mcp/servers");
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data)) setServers(data);
      }
    } catch (err) {
      console.warn("Failed fetching MCP servers:", err);
    }
  }, []);

  useEffect(() => {
    fetchServers();
  }, [fetchServers]);

  // A sign-in finishes in its own tab: that tab reports to the settings page that opened it and
  // closes; reached directly (no opener), it shows the outcome itself.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const status = params.get("status");
    if (!status) return;
    const outcome = { type: SIGN_IN_MESSAGE, status, error: params.get("error") };
    if (window.opener && window.opener !== window) {
      window.opener.postMessage(outcome, window.location.origin);
      window.close();
      return;
    }
    window.history.replaceState(null, "", window.location.pathname);
    showSignInOutcome(outcome.status, outcome.error);
     
  }, []);

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin || event.data?.type !== SIGN_IN_MESSAGE) return;
      showSignInOutcome(event.data.status, event.data.error);
      fetchServers();
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
     
  }, [fetchServers]);

  const showSignInOutcome = (status: string, error: string | null) => {
    if (status === "connected") {
      setSuccessBanner("Signed in: the server's tools are available to your sessions.");
      setTimeout(() => setSuccessBanner(null), 5000);
    } else if (status === "no_tools") {
      setErrorBanner(
        `Signed in, but the server's tools could not be listed: ${error || "it did not answer"}. Probe it to try again.`
      );
    } else {
      setErrorBanner(`Sign-in did not complete: ${error || "the provider refused it"}`);
    }
  };

  useEffect(() => {
    fetch("/v1/mcp/runner")
      .then((res) => (res.ok ? res.json() : null))
      .then((status) => setRunner(status))
      .catch(() => setRunner(null));
  }, []);

  const sections = useOwnedSections(servers);
  const { access } = sections;
  const isAdmin = access.isAdmin;
  // Registering a personal server needs the capability; a team's or the organization's needs managing it.
  const owners = sections.creatable.filter((key) => key !== "me" || hasCapability(access, "register_mcp") || isAdmin);

  const handleOpenAddForm = () => {
    setFormOwner(sections.startOwner && owners.includes(sections.startOwner) ? sections.startOwner : (owners[0] ?? "me"));
    setShowAddForm(true);
  };

  const showSuccess = (message: string) => {
    setSuccessBanner(message);
    setTimeout(() => setSuccessBanner(null), 4000);
  };

  // A server was added (by the form): list it and check what it exposes.
  const handleServerAdded = (server: McpServerConfig, message: string) => {
    setServers((prev) =>
      prev.some((s) => s.id === server.id)
        ? prev.map((s) => (s.id === server.id ? server : s))
        : [...prev, server]
    );
    setShowAddForm(false);
    setEditingServer(null);
    setSelectedId(server.id);
    showSuccess(message);
    handleProbe(server.id);
  };

  const handleProbe = async (id: string) => {
    setProbingId(id);
    try {
      const res = await fetch(`/v1/mcp/servers/${id}/probe`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || "Probe failed");
      }
      setServers((prev) =>
        prev.map((s) =>
          s.id === id
            ? {
                ...s,
                status: data.status || "connected",
                last_probed: data.last_probed || "Just now",
                tools_count: data.tools_count ?? s.tools_count,
                tools: data.tools || s.tools,
                tool_changes: data.tool_changes,
                tools_truncated: data.tools_truncated,
              }
            : s
        )
      );
      setSuccessBanner(`Probed '${data.name || id}': ${data.tools_count || 0} tools active`);
      setTimeout(() => setSuccessBanner(null), 3000);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Live probe failed";
      setErrorBanner(msg);
      setTimeout(() => setErrorBanner(null), 5000);
    } finally {
      setProbingId(null);
    }
  };

  const handleDeleteServer = async (id: string, name: string) => {
    if (!(await confirm({ title: `Remove the MCP server “${name}”?`, message: "Agents lose its tools from their next turn.", confirmLabel: "Remove", tone: "danger" }))) return;
    try {
      const res = await fetch(`/v1/mcp/servers/${id}`, { method: "DELETE" });
      if (res.ok) {
        setServers((prev) => prev.filter((s) => s.id !== id));
        setSelectedId(null);
        setSuccessBanner(`Removed server '${name}'`);
        setTimeout(() => setSuccessBanner(null), 3000);
      } else {
        const err = await res.json().catch(() => ({}));
        setErrorBanner(err.detail || "Failed to delete MCP server");
      }
    } catch {
      setErrorBanner("Failed to delete MCP server");
    }
  };

  const handleOAuthAuthorize = (id: string) => {
    // In a tab of its own: this page stays, and hears back when the sign-in is done.
    window.open(`/v1/mcp/servers/${id}/oauth/authorize`, "_blank");
  };

  const selected = servers.find((s) => s.id === selectedId) ?? null;
  const detail = selected ? (
    <McpServerCard
      key={selected.id}
      server={selected}
      canManage={canManageOwner(access, sections.teams, ownerKey(selected))}
      probing={probingId === selected.id}
      onProbe={handleProbe}
      onDelete={handleDeleteServer}
      onEdit={(target) => setEditingServer(target)}
      onAuthorize={handleOAuthAuthorize}
      runner={runner}
      onMemberEnvChanged={fetchServers}
      onToolsAccepted={fetchServers}
    />
  ) : (
    <div className="flex h-full min-h-48 flex-col items-center justify-center gap-2 text-center text-xs text-muted-foreground" data-testid="mcp-detail-empty">
      <Server className="h-6 w-6 text-neutral-500" aria-hidden="true" />
      <p>Choose a server to see its status, tools and guidance, sign in to it or probe it again.</p>
    </div>
  );

  return (
    <SettingsPage
      section="Build"
      wide
      title="MCP servers"
      icon={<Server className="h-5 w-5" aria-hidden="true" />}
      description="Connect tool providers over HTTP, SSE or as a command. Secrets are encrypted and never shown again."
    >
      {confirmDialog}
      {moveDialog}
      {errorBanner && (
        <div className="flex items-center gap-2 p-3 rounded-lg bg-rose-950/60 border border-rose-800/60 text-rose-400 text-xs">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{errorBanner}</span>
        </div>
      )}

      {successBanner && (
        <div className="flex items-center gap-2 p-3 rounded-lg bg-emerald-950/60 border border-emerald-800/60 text-emerald-400 text-xs">
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{successBanner}</span>
        </div>
      )}

      {editingServer && (
        <McpServerForm
          key={editingServer.id}
          owner={ownerKey(editingServer)}
          owners={owners}
          confirmMove={confirmMove}
          isAdmin={isAdmin}
          runner={runner}
          editing={editingServer}
          onSaved={handleServerAdded}
          onCancel={() => setEditingServer(null)}
        />
      )}

      {showAddForm && (
        <McpServerForm
          owner={formOwner}
          owners={owners}
          isAdmin={isAdmin}
          runner={runner}
          onSaved={handleServerAdded}
          onCancel={() => setShowAddForm(false)}
        />
      )}


      <ResourceBrowser<McpServerConfig>
        noun={{ one: "MCP server", many: "MCP servers" }}
        items={servers}
        idOf={(server) => server.id}
        rowOf={(server) => ({
          title: server.name,
          subtitle: server.description || server.endpoint_or_command,
          icon: <TransportIcon transport={server.transport} />,
          badges: (
            <>
              <Badge tone={STATUS_TONE[server.status] ?? "neutral"} shape="pill" data-testid="mcp-row-status">
                {statusLabel(server.status)}
              </Badge>
              <Badge tone="neutral" shape="tag" title={`${server.tools_count ?? 0} tools`}>
                {server.tools_count ?? 0}
              </Badge>
            </>
          ),
        })}
        searchTextOf={(server) => [server.endpoint_or_command, server.transport, ...(server.tools ?? []).map((t) => t.name)].join(" ")}
        selectedId={selectedId}
        onSelect={(server) => setSelectedId(server.id)}
        testIdPrefix="mcp"
        create={{ label: "Add server", onClick: handleOpenAddForm, disabled: owners.length === 0 }}
        detail={detail}
      />

      {isAdmin && (
        <SchemaSettingsForm
          domain="mcp"
          mode="org"
          title="MCP policy"
          description="Which transports members may use and how many personal servers each may register."
        />
      )}
    </SettingsPage>
  );
}
