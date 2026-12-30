"use client";

import { renameSession, threadBindingOf } from "../../lib/channels";
import { ChannelIcon } from "../ChannelIcon";
import { HarnessTag } from "../HarnessIcon";
import { sessionHarnesses } from "../../lib/harness";
import type { HarnessKind } from "../../types/mission";
import { useShallow } from "zustand/react/shallow";
import React, { useCallback, useState, useEffect } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMissionStore } from "../../lib/store";
import { SessionData } from "../../types/mission";
import type { SessionsView } from "../../lib/store/types";
import { BrandLink } from "../MajordomeLogo";
import { MajordomeRobot, type RobotPose } from "../brand/MajordomeRobot";
import { OrgSwitcher } from "../OrgSwitcher";
import { ThemeToggle } from "../Theme/ThemeToggle";
import { IconButton } from "../ui/IconButton";
import { NAV_ACTIVE_CLASSES } from "../ui/navActiveStyle";
import { useSession } from "../AuthProvider";
import {
  Trash2,
  Settings,
  PanelLeftClose,
  Edit,
  Pencil,
  Pin,
  PinOff,
  Archive,
  ArchiveRestore,
  GitFork,
  CalendarClock,
  Brain,
  History,
  Building2,
  Users,
  Search,
  PanelLeftOpen,
  Plus,
  CircleAlert,
  Copy,
  Share2,
  Slack,
} from "lucide-react";
import { useConfirm } from "../ui/ConfirmDialog";
import { Kbd } from "../ui/Kbd";
import { buttonClass } from "../ui/Button";
import { SIDE_NAV_TOP_SECTION_GAP } from "../ui/layout";
import { useSessionSearch } from "../../lib/useSessionSearch";
import { ago, groupSessions, STATUS_LABEL, statusOf, type SessionStatus } from "../../lib/session-groups";
import { copyText } from "../../lib/clipboard";
import { isComposing } from "../../lib/composing";

interface SessionSidebarProps {
  onSelectSession?: (session: SessionData) => void;
}

export const SessionSidebar: React.FC<SessionSidebarProps> = ({ onSelectSession }) => {
  const {
    session,
    sessions,
    initDraftSession,
    deleteSession,
    resetAllSessions,
    isLeftSidebarOpen,
    setIsLeftSidebarOpen,
    setSessionFlags,
    fetchSessions,
    loadMoreSessions,
    sessionsNextCursor,
    sessionsScope,
    sessionsView,
    isLoadingSessions,
    setIsMemoryInspectorOpen,
    setIsTurnInspectorOpen,
  } = useMissionStore(
    useShallow((state) => ({ session: state.session, sessions: state.sessions, initDraftSession: state.initDraftSession, deleteSession: state.deleteSession, resetAllSessions: state.resetAllSessions, isLeftSidebarOpen: state.isLeftSidebarOpen, setIsLeftSidebarOpen: state.setIsLeftSidebarOpen, setSessionFlags: state.setSessionFlags, fetchSessions: state.fetchSessions, loadMoreSessions: state.loadMoreSessions, sessionsNextCursor: state.sessionsNextCursor, sessionsScope: state.sessionsScope, sessionsView: state.sessionsView, isLoadingSessions: state.isLoadingSessions, setIsMemoryInspectorOpen: state.setIsMemoryInspectorOpen, setIsTurnInspectorOpen: state.setIsTurnInspectorOpen }))
  );

  const router = useRouter();
  const [showArchived, setShowArchived] = useState(false);
  const [query, setQuery] = useState("");
  // Slack narrows the loaded list in the browser; the other views are listed by the server.
  const [slackOnly, setSlackOnly] = useState(false);
  const [menu, setMenu] = useState<{ id: string; x: number; y: number } | null>(null);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const updateSessionTitle = useMissionStore((state) => state.updateSessionTitle);
  const finishRename = async (sessionId: string, previous: string, next: string | null) => {
    setRenamingId(null);
    const title = next?.trim().slice(0, 120);
    if (!title || title === previous) return;
    updateSessionTitle(sessionId, title);
    if (!(await renameSession(sessionId, title))) updateSessionTitle(sessionId, previous);
  };
  const [clearError, setClearError] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [confirm, confirmDialog] = useConfirm();
  const serverMatches = useSessionSearch(query, { archived: showArchived, scope: sessionsScope });
  const { data: authSession } = useSession();
  const roles = (authSession?.user as unknown as { roles?: string[] })?.roles || [];
  const isAdmin = !authSession || roles.includes("admin") || roles.includes("owner");
  const showingOrganization = sessionsScope === "organization";
  // The view a chip shows as pressed: none while the whole organization is listed.
  const viewing: SessionsView | null = showingOrganization || slackOnly ? null : sessionsView;

  const handleCreateNewSession = useCallback(() => {
    if (typeof window !== "undefined" && window.innerWidth < 768) {
      setIsLeftSidebarOpen(false);
    }
    const draftSession = initDraftSession();
    if (onSelectSession) {
      onSelectSession(draftSession);
    }
    router.push(`/chat/draft`);
  }, [setIsLeftSidebarOpen, initDraftSession, onSelectSession, router]);

  // ⌘⇧O / Ctrl+Shift+O starts a conversation (⌘K is the command palette).
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "o") {
        e.preventDefault();
        handleCreateNewSession();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [handleCreateNewSession]);

  const handleDeleteSession = async (e: React.MouseEvent, sessionId: string) => {
    e.preventDefault();
    e.stopPropagation();
    const confirmed = await confirm({
      title: "Delete this conversation?",
      message: "Its sandbox is torn down and its transcript deleted. This cannot be undone.",
      confirmLabel: "Delete",
      tone: "danger",
    });
    if (confirmed) {
      const remaining = sessions.filter((s) => s.session_id !== sessionId);
      setDeleteError(null);
      const refusal = await deleteSession(sessionId);
      if (refusal) {
        setDeleteError(refusal);
      } else if (session?.session_id === sessionId) {
        if (remaining.length > 0) {
          router.push(`/chat/${remaining[0].session_id}`);
        } else {
          router.push(`/`);
        }
      }
    }
  };

  const handleToggleFlag = async (
    e: React.MouseEvent,
    sessionId: string,
    flags: { is_pinned?: boolean; is_archived?: boolean }
  ) => {
    e.preventDefault();
    e.stopPropagation();
    const ok = await setSessionFlags(sessionId, flags);
    if (!ok) {
      // The server rejected the mutation (offline, permission, stale session): re-fetch
      // so the sidebar never shows a pin/archive state the backend did not accept.
      await fetchSessions();
    }
  };

  const handleToggleArchivedView = async () => {
    const next = !showArchived;
    setShowArchived(next);
    await fetchSessions(next);
  };

  const handleToggleOrganizationView = async () => {
    setSlackOnly(false);
    await fetchSessions(showArchived, showingOrganization ? "mine" : "organization");
  };

  // Mine is the default; Team and Shared are one click away, and a second click comes back.
  const showView = async (view: SessionsView) => {
    setSlackOnly(false);
    await fetchSessions(showArchived, "mine", view);
  };
  const toggleView = (view: SessionsView) => void showView(viewing === view ? "personal" : view);
  const toggleSlack = async () => {
    const next = !slackOnly;
    await fetchSessions(showArchived, "mine", next ? "all" : "personal");
    setSlackOnly(next);
  };

  const handleClearOwnSessions = async () => {
    const question =
      "Delete all of your sessions, archived ones included, and their sandboxes? " +
      "Sessions of other members and sessions shared with you are kept.";
    if (!(await confirm({ title: "Clear your conversations?", message: question, confirmLabel: "Delete all", tone: "danger" }))) return;
    setClearError(null);
    const fresh = await resetAllSessions();
    if (fresh) {
      router.push(`/chat/${fresh.session_id}`);
    } else {
      setClearError("Your sessions could not be cleared. Try again.");
    }
  };

  // Sessions bound to a chat thread (Slack, Teams, Mattermost): the "Chat" filter.
  const isSlackSession = (s: SessionData) => {
    const platform = threadBindingOf(s)?.platform;
    return platform === "slack" || platform === "teams" || platform === "mattermost";
  };

  // The loaded page answers at once; the server's matches add the conversations not loaded yet.
  const loaded = new Set(sessions.map((s) => s.session_id));
  const visibleSessions = [...sessions, ...serverMatches.filter((s) => !loaded.has(s.session_id))]
    .filter((s) => !s.is_draft && s.session_id !== "draft" && s.session_id !== "new")
    // Archived sessions are listed only in their own view, and leave the default one the moment
    // they are archived instead of waiting for the next fetch.
    .filter((s) => Boolean(s.is_archived) === showArchived)
    .filter((s) => (slackOnly ? isSlackSession(s) : true))
    .filter((s) => {
      const words = query.toLowerCase().split(/\s+/).filter(Boolean);
      const haystack = `${s.title ?? ""} ${s.git_repo ?? ""}`.toLowerCase();
      return words.every((word) => haystack.includes(word));
    });
  const groups = groupSessions(visibleSessions);
  const needingYou = sessions.filter((s) => statusOf(s) === "needs_you").length;

  // Closed, the sidebar is a rail on wide screens (new conversation, what needs you, places) and
  // nothing on a phone, where the header opens it as a drawer.
  if (!isLeftSidebarOpen) {
    return (
      <aside
        data-testid="session-rail"
        aria-label="Conversations"
        className="hidden h-full w-14 shrink-0 flex-col items-center gap-2 border-r border-surface-border bg-surface-sidebar py-3 md:flex"
      >
        <IconButton label="Open conversations" onClick={() => setIsLeftSidebarOpen(true)}>
          <PanelLeftOpen className="h-4 w-4" />
        </IconButton>
        <IconButton label="New conversation" onClick={handleCreateNewSession}>
          <Plus className="h-4 w-4 text-brand" />
        </IconButton>
        <button
          type="button"
          onClick={() => setIsLeftSidebarOpen(true)}
          title={needingYou ? `${needingYou} conversation${needingYou === 1 ? "" : "s"} need you` : "Search conversations"}
          aria-label={needingYou ? `${needingYou} conversations need you` : "Search conversations"}
          className="relative rounded-lg p-2 text-neutral-600 hover:bg-surface-elevated hover:text-foreground dark:text-neutral-300"
        >
          {needingYou ? <CircleAlert className="h-4 w-4 text-amber-500" /> : <Search className="h-4 w-4" />}
          {needingYou > 0 && (
            <span className="absolute -right-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-amber-500 px-1 text-[11px] font-semibold text-white">
              {needingYou}
            </span>
          )}
        </button>
        <div className="mt-auto flex flex-col items-center gap-1">
          <Link href="/missions" aria-label="Missions" title="Missions" className="rounded-lg p-2 text-neutral-600 hover:bg-surface-elevated hover:text-foreground dark:text-neutral-300">
            <CalendarClock className="h-4 w-4 text-brand" />
          </Link>
          <Link href="/settings" aria-label="Settings" title="Settings" className="rounded-lg p-2 text-neutral-600 hover:bg-surface-elevated hover:text-foreground dark:text-neutral-300">
            <Settings className="h-4 w-4 text-brand" />
          </Link>
        </div>
      </aside>
    );
  }

  const chip = (active: boolean) =>
    `rounded-full border px-2.5 py-1 text-[12px] cursor-pointer transition-colors ${
      active
        ? // On the tint, the darker shade keeps the label at 4.5:1 in light mode.
          "border-brand/50 bg-brand/10 text-brand-hover dark:text-brand"
        : "border-surface-border text-neutral-600 hover:text-foreground dark:text-neutral-300"
    }`;

  return (
    <>
      {/* Mobile Backdrop */}
      <div
        className="fixed inset-0 bg-black/60 backdrop-blur-sm z-40 md:hidden"
        onClick={() => setIsLeftSidebarOpen(false)}
        aria-hidden="true"
      />

      <aside
        data-testid="session-sidebar"
        className="fixed inset-y-0 left-0 z-50 w-72 max-w-[85vw] md:relative md:w-64 md:inset-auto md:z-30 flex-shrink-0 bg-surface-sidebar border-r border-surface-border flex flex-col justify-between h-full select-none shadow-2xl md:shadow-none transition-all duration-200"
      >
        <div className="flex flex-col h-full overflow-hidden">
          {/* Brand & Toggle Header */}
          <div className="flex items-center justify-between border-b border-surface-borderSubtle px-3 py-2.5">
            <BrandLink />
            <button
              type="button"
              onClick={() => setIsLeftSidebarOpen(false)}
              aria-label="Collapse sidebar"
              className="p-1.5 text-neutral-500 hover:text-foreground dark:text-neutral-400 dark:hover:text-white hover:bg-surface-elevated rounded-md transition-colors cursor-pointer"
              title="Collapse Sidebar"
            >
              <PanelLeftClose className="w-4 h-4" />
            </button>
          </div>

          {/* Quick Action: New Thread (with ⌘⇧O indicator) */}
          <div className={`px-3 pt-3 pb-2 ${SIDE_NAV_TOP_SECTION_GAP}`}>
            <OrgSwitcher />
            <button
              type="button"
              data-testid="new-conversation-btn"
              onClick={handleCreateNewSession}
              className={buttonClass("secondary", "md", {
                fullWidth: true,
                // Matches the org-switcher pill right above it: same horizontal inset, so the
                // two stacked controls' content lines up instead of each picking its own.
                className: "!justify-between !gap-1 !px-2.5 !text-[13px] group",
              })}
            >
              <span className="flex min-w-0 items-center gap-2">
                <Edit className="w-3.5 h-3.5 shrink-0 text-brand" />
                <span className="truncate">New conversation</span>
              </span>
              <Kbd keys="⌘⇧O" className="bg-surface-base py-0.5" />
            </button>

            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-neutral-500" aria-hidden="true" />
              <input
                type="search"
                data-testid="session-search"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="Search conversations"
                aria-label="Search conversations"
                className="w-full rounded-lg border border-surface-border bg-surface-card py-1.5 pl-8 pr-2 text-xs text-foreground placeholder:text-neutral-500 focus:border-brand/60 focus:outline-none"
              />
            </div>

            <div className="flex items-center gap-1.5" role="group" aria-label="Filter conversations">
              <button
                type="button"
                data-testid="sessions-view-personal"
                aria-pressed={viewing === "personal"}
                title="Mine: the conversations you started"
                onClick={() => void showView("personal")}
                className={chip(viewing === "personal")}
              >
                Mine
              </button>
              <IconButton
                label="Team"
                title="Team: your teams' conversations, such as their missions' runs"
                data-testid="sessions-view-team"
                pressed={viewing === "team"}
                onClick={() => toggleView("team")}
                className="h-7 w-7"
              >
                <Users className="h-3.5 w-3.5" />
              </IconButton>
              <IconButton
                label="Shared"
                title="Shared: other people's conversations shared with you or the organization"
                data-testid="sessions-view-shared"
                pressed={viewing === "shared"}
                onClick={() => toggleView("shared")}
                className="h-7 w-7"
              >
                <Share2 className="h-3.5 w-3.5" />
              </IconButton>
              <IconButton
                label="Slack"
                title="Slack: every conversation started from Slack"
                pressed={slackOnly}
                onClick={() => void toggleSlack()}
                className="h-7 w-7"
              >
                <Slack className="h-3.5 w-3.5" />
              </IconButton>
              <IconButton
                label="Archived"
                title={showArchived ? "Archived: back to your active conversations" : "Archived: show only archived conversations"}
                data-testid="toggle-archived-btn"
                pressed={showArchived}
                onClick={handleToggleArchivedView}
              >
                <Archive className="h-3.5 w-3.5" />
              </IconButton>
              {isAdmin && (
                <IconButton
                  label="Everyone"
                  title={showingOrganization ? "Everyone: back to your sessions and those shared with you" : "Everyone: show every session in the organization"}
                  data-testid="toggle-org-sessions-btn"
                  pressed={showingOrganization}
                  onClick={handleToggleOrganizationView}
                >
                  <Building2 className="h-3.5 w-3.5" />
                </IconButton>
              )}
            </div>
          </div>

          {/* Conversations, grouped by what needs you and by when they last moved */}
          <div className="flex-1 overflow-y-auto px-2 py-2">
            {isLoadingSessions && groups.length === 0 ? (
              <div className="space-y-2 px-2 py-4" data-testid="sessions-loading-skeleton">
                {[1, 2, 3, 4, 5].map((i) => (
                  <div key={i} className="flex items-center gap-2.5 rounded-lg px-2 py-2">
                    <div className="h-4 w-4 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
                    <div className="flex-1 space-y-1.5">
                      <div className="h-3.5 w-3/4 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
                      <div className="h-2.5 w-1/3 animate-pulse rounded bg-neutral-200/60 dark:bg-neutral-800/60" />
                    </div>
                  </div>
                ))}
              </div>
            ) : groups.length === 0 ? (
              <p className="px-3 py-6 text-center text-xs text-neutral-500">
                {showArchived ? "No archived conversations." : query || viewing !== "personal" ? "No conversation matches." : "No conversations yet. Start one above."}
              </p>
            ) : null}
            {groups.map((group) => (
              <section key={group.name} aria-label={group.name} className="mb-3">
                <h3 className={`px-2 pb-1 text-[12px] font-semibold ${group.name === "Needs you" ? "text-amber-800 dark:text-amber-400" : "text-neutral-500 dark:text-neutral-400"}`}>
                  {group.name}
                  <span className="ml-1 font-normal">({group.sessions.length})</span>
                </h3>
                <nav className="space-y-0.5" aria-label={group.name}>
                  {group.sessions.map((s) => (
                    <SessionRow
                      key={s.session_id}
                      session={s}
                      selected={session?.session_id === s.session_id}
                      showOwner={showingOrganization}
                      onOpen={() => {
                        if (typeof window !== "undefined" && window.innerWidth < 768) setIsLeftSidebarOpen(false);
                        if (onSelectSession) onSelectSession(s);
                      }}
                      onFlag={handleToggleFlag}
                      onDelete={handleDeleteSession}
                      onMenu={(x, y) => setMenu({ id: s.session_id, x, y })}
                      renaming={renamingId === s.session_id}
                      onRenamed={(title) => void finishRename(s.session_id, s.title, title)}
                    />
                  ))}
                </nav>
              </section>
            ))}

            {sessionsNextCursor && (
              <button
                type="button"
                data-testid="load-more-sessions-btn"
                disabled={isLoadingSessions}
                onClick={() => void loadMoreSessions()}
                className="w-full mt-1 px-2.5 py-1.5 text-[12px] text-neutral-600 hover:text-foreground border border-dashed border-surface-border rounded-md transition-colors cursor-pointer disabled:opacity-50 dark:text-neutral-300"
              >
                {isLoadingSessions ? "Loading…" : "Load more"}
              </button>
            )}

            {sessions.length > 0 && (
              <button
                type="button"
                data-testid="clear-all-sessions-btn"
                title="Delete all of your own sessions"
                onClick={handleClearOwnSessions}
                className="mt-3 w-full text-center text-[12px] text-neutral-500 hover:text-rose-500"
              >
                Clear my conversations
              </button>
            )}
            {clearError && (
              <p role="alert" data-testid="clear-sessions-error" className="mt-2 text-center text-[12px] text-rose-600 dark:text-rose-400">
                {clearError}
              </p>
            )}
          </div>

          {deleteError && (
            <p role="alert" data-testid="delete-session-error" className="flex items-start gap-2 border-t border-surface-border px-3 py-2 text-[12px] text-rose-700 dark:text-rose-300">
              <span className="min-w-0 flex-1">{deleteError}</span>
              <button type="button" aria-label="Dismiss" onClick={() => setDeleteError(null)} className="shrink-0 rounded px-1 hover:bg-surface-elevated">
                ×
              </button>
            </p>
          )}

          {/* Navigation footer: the places outside the conversation */}
          <div className="space-y-1 border-t border-surface-border bg-surface-sidebar/50 p-2">
            <div className="grid grid-cols-2 gap-1">
              <Link
                href="/missions"
                data-testid="sidebar-missions-link"
                className="flex items-center gap-2 rounded-lg px-2.5 py-2 text-sm text-neutral-700 transition-colors hover:bg-surface-elevated hover:text-foreground dark:text-neutral-300"
              >
                <CalendarClock className="h-4 w-4 text-brand" aria-hidden="true" />
                <span>Missions</span>
              </Link>
              <Link
                href="/settings"
                data-testid="sidebar-settings-link"
                className="flex items-center gap-2 rounded-lg px-2.5 py-2 text-sm text-neutral-700 transition-colors hover:bg-surface-elevated hover:text-foreground dark:text-neutral-300"
              >
                <Settings className="h-4 w-4 text-brand" aria-hidden="true" />
                <span>Settings</span>
              </Link>
            </div>
            {/* The header carries these on wider screens; on a phone they live here. */}
            <div className="flex items-center gap-1 sm:hidden">
              <ThemeToggle />
              <IconButton
                label="Open memory inspector"
                onClick={() => {
                  setIsMemoryInspectorOpen(true);
                  setIsLeftSidebarOpen(false);
                }}
              >
                <Brain className="h-4 w-4" />
              </IconButton>
              <IconButton
                label="Turn Inspector"
                onClick={() => {
                  setIsTurnInspectorOpen(true);
                  setIsLeftSidebarOpen(false);
                }}
              >
                <History className="h-4 w-4" />
              </IconButton>
            </div>
          </div>
        </div>
      </aside>

      {confirmDialog}
      {menu && (
        <SessionContextMenu
          x={menu.x}
          y={menu.y}
          session={sessions.find((s) => s.session_id === menu.id)}
          onClose={() => setMenu(null)}
          onFlag={handleToggleFlag}
          onDelete={handleDeleteSession}
          onRename={() => setRenamingId(menu.id)}
        />
      )}
    </>
  );
};

// Rocky's pose for each state; an idle conversation shows none.
const POSE: Record<Exclude<SessionStatus, "idle">, RobotPose> = {
  needs_you: "needs_you",
  working: "working",
  waiting: "waiting",
  failed: "failed",
};

const StatusDot: React.FC<{ status: SessionStatus }> = ({ status }) => {
  if (status === "idle") return null;
  const label = STATUS_LABEL[status];
  return (
    <span data-testid="session-status" data-status={status} title={label} className="mr-1 flex shrink-0 items-center">
      <MajordomeRobot pose={POSE[status]} size={18} />
      <span className="sr-only">{label}</span>
    </span>
  );
};

interface SessionRowProps {
  session: SessionData;
  selected: boolean;
  showOwner: boolean;
  onOpen: () => void;
  onFlag: (e: React.MouseEvent, sessionId: string, flags: { is_pinned?: boolean; is_archived?: boolean }) => void;
  onDelete: (e: React.MouseEvent, sessionId: string) => void;
  onMenu: (x: number, y: number) => void;
  renaming: boolean;
  /** The new title, or null when renaming was cancelled. */
  onRenamed: (title: string | null) => void;
}

const SessionRow: React.FC<SessionRowProps> = ({ session: s, selected, showOwner, onOpen, onFlag, onDelete, onMenu, renaming, onRenamed }) => {
  const fallbackTitle = s.session_id.startsWith("session_") ? `Chat ${s.session_id.slice(8, 16)}` : `Chat ${s.session_id.slice(0, 8)}`;
  const binding = threadBindingOf(s);
  const agentId = typeof s.metadata?.agent_id === "string" ? s.metadata.agent_id : "";
  const agentHarness = useMissionStore((state) => state.availableAgents.find((a) => a.id === agentId)?.harness ?? null);
  const harnesses = sessionHarnesses(s.metadata, agentHarness);
  const forkedFrom = s.forked_from ?? (s.metadata?.forked_from as { session_id?: string } | undefined);
  const repo = (s.git_repo ?? "").split("/").pop();
  const detail = [repo, ago(s)].filter(Boolean).join(" · ");
  const title = s.title || fallbackTitle;

  return (
    <Link
      href={`/chat/${s.session_id}`}
      data-testid="session-row"
      data-session-id={s.session_id}
      data-pinned={s.is_pinned ? "true" : "false"}
      data-archived={s.is_archived ? "true" : "false"}
      aria-current={selected ? "page" : undefined}
      title={`${title}${detail ? `\n${detail}` : ""}${showOwner ? `\nOwner: ${s.tenant_user_id}` : ""}`}
      onClick={onOpen}
      onContextMenu={(e) => {
        e.preventDefault();
        onMenu(e.clientX, e.clientY);
      }}
      // One tab stop a conversation: the arrows reach its buttons, Shift+F10 its menu.
      aria-keyshortcuts="ArrowRight Shift+F10"
      onKeyDown={(e) => {
        if (renaming || (e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
        e.preventDefault();
        const stops = [e.currentTarget, ...e.currentTarget.querySelectorAll<HTMLElement>("button")];
        const at = stops.indexOf(document.activeElement as HTMLElement);
        stops[Math.max(0, Math.min(stops.length - 1, at + (e.key === "ArrowRight" ? 1 : -1)))].focus();
      }}
      className={`group flex items-center justify-between rounded-md px-2.5 py-1.5 text-xs transition-colors ${
        selected ? NAV_ACTIVE_CLASSES : "text-neutral-700 hover:bg-surface-card hover:text-foreground dark:text-neutral-300 dark:hover:text-neutral-100"
      }`}
    >
      <div className="mr-1 flex min-w-0 flex-1 items-center">
        <StatusDot status={statusOf(s)} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center">
            {s.is_pinned && (
              <span data-testid="session-pinned-indicator" title="Pinned" className="mr-1 shrink-0 text-brand">
                <Pin className="h-3 w-3" />
              </span>
            )}
            {binding && (
              <span className="mr-1.5 flex shrink-0 items-center" data-testid="session-platform" data-platform={binding.platform}>
                {binding.url ? (
                  // A button, not a link: a link inside the row's link is invalid HTML and the
                  // browser opened the session instead of the thread.
                  <button
                    type="button"
                    title={`Open in ${binding.label}`}
                    aria-label={`Open in ${binding.label}`}
                    data-testid="open-thread-from-row"
                    tabIndex={-1}
                    onClick={(e) => {
                      e.preventDefault();
                      e.stopPropagation();
                      window.open(binding.url ?? "", "_blank", "noopener,noreferrer");
                    }}
                    className="rounded p-0.5 transition-opacity hover:bg-surface-elevated"
                  >
                    <ChannelIcon platform={binding.platform} />
                  </button>
                ) : (
                  <span title={binding.label}>
                    <ChannelIcon platform={binding.platform} />
                  </span>
                )}
              </span>
            )}
            {harnesses.map((kind) => (
              <HarnessTag
                key={kind}
                spec={agentHarness?.kind === kind ? agentHarness : { kind: kind as HarnessKind }}
                label="none"
                testId="session-harness"
                className="mr-1.5 text-neutral-600 dark:text-neutral-300"
              />
            ))}
            {renaming ? (
              <input
                autoFocus
                aria-label="Session title"
                data-testid="session-rename-input"
                defaultValue={title}
                maxLength={120}
                onClick={(e) => e.preventDefault()}
                onKeyDown={(e) => {
                  if (isComposing(e)) return;
                  if (e.key === "Enter") onRenamed(e.currentTarget.value);
                  if (e.key === "Escape") onRenamed(null);
                }}
                onBlur={(e) => onRenamed(e.currentTarget.value)}
                className="min-w-0 flex-1 rounded border border-brand/50 bg-surface-card px-1 text-xs text-foreground outline-none"
              />
            ) : (
              <span className="flex-1 truncate">{title}</span>
            )}
            {forkedFrom?.session_id && (
              <span data-testid="session-fork-indicator" title={`Forked from ${forkedFrom.session_id}`} className="ml-1 shrink-0 text-neutral-500">
                <GitFork className="h-3 w-3" />
              </span>
            )}
            {s.is_archived && (
              <span data-testid="session-archived-indicator" title="Archived" className="ml-1 shrink-0 text-[10px] text-neutral-500">
                ARCH
              </span>
            )}
          </div>
          {detail && <div className="truncate text-[11px] font-normal text-neutral-500 dark:text-neutral-400">{detail}</div>}
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity focus-within:opacity-100 group-hover:opacity-100 [@media(hover:none)]:opacity-100">
        <button
          type="button"
          data-testid="pin-session-btn"
          tabIndex={-1}
          aria-label={s.is_pinned ? "Unpin session" : "Pin session"}
          title={s.is_pinned ? "Unpin session" : "Pin session"}
          onClick={(e) => onFlag(e, s.session_id, { is_pinned: !s.is_pinned })}
          className="p-0.5 text-neutral-500 hover:text-brand"
        >
          {s.is_pinned ? <PinOff className="h-3.5 w-3.5" /> : <Pin className="h-3.5 w-3.5" />}
        </button>
        <button
          type="button"
          data-testid="archive-session-btn"
          tabIndex={-1}
          aria-label={s.is_archived ? "Unarchive session" : "Archive session"}
          title={s.is_archived ? "Unarchive session" : "Archive session"}
          onClick={(e) => onFlag(e, s.session_id, { is_archived: !s.is_archived })}
          className="p-0.5 text-neutral-500 hover:text-amber-500"
        >
          {s.is_archived ? <ArchiveRestore className="h-3.5 w-3.5" /> : <Archive className="h-3.5 w-3.5" />}
        </button>
        <button
          type="button"
          data-testid="delete-session-btn"
          tabIndex={-1}
          aria-label="Delete session"
          title="Delete session"
          onClick={(e) => onDelete(e, s.session_id)}
          className="p-0.5 text-neutral-500 hover:text-rose-500"
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      </div>
    </Link>
  );
};

/** Right-click menu of one conversation: the row's actions plus copying its link. */
const SessionContextMenu: React.FC<{
  x: number;
  y: number;
  session?: SessionData;
  onClose: () => void;
  onFlag: SessionRowProps["onFlag"];
  onDelete: SessionRowProps["onDelete"];
  onRename: () => void;
}> = ({ x, y, session, onClose, onFlag, onDelete, onRename }) => {
  useEffect(() => {
    const close = () => onClose();
    const escape = (event: KeyboardEvent) => event.key === "Escape" && onClose();
    window.addEventListener("click", close);
    window.addEventListener("scroll", close, true);
    window.addEventListener("keydown", escape);
    return () => {
      window.removeEventListener("click", close);
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("keydown", escape);
    };
  }, [onClose]);
  if (!session) return null;
  const item = "flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs text-foreground hover:bg-surface-elevated";
  return (
    <ul
      role="menu"
      data-testid="session-context-menu"
      style={{ left: Math.min(x, window.innerWidth - 200), top: Math.min(y, window.innerHeight - 180) }}
      className="fixed z-[70] w-48 overflow-hidden rounded-lg border border-surface-border bg-surface-base py-1 shadow-xl"
    >
      <li role="none">
        <button role="menuitem" type="button" className={item} onClick={(e) => onFlag(e, session.session_id, { is_pinned: !session.is_pinned })}>
          <Pin className="h-3.5 w-3.5" /> {session.is_pinned ? "Unpin" : "Pin"}
        </button>
      </li>
      <li role="none">
        <button role="menuitem" type="button" className={item} onClick={(e) => onFlag(e, session.session_id, { is_archived: !session.is_archived })}>
          <Archive className="h-3.5 w-3.5" /> {session.is_archived ? "Unarchive" : "Archive"}
        </button>
      </li>
      <li role="none">
        <button role="menuitem" type="button" className={item} onClick={onRename} data-testid="rename-session">
          <Pencil className="h-3.5 w-3.5" /> Rename
        </button>
      </li>
      <li role="none">
        <button
          role="menuitem"
          type="button"
          className={item}
          onClick={() => void copyText(`${window.location.origin}/chat/${session.session_id}`)}
        >
          <Copy className="h-3.5 w-3.5" /> Copy link
        </button>
      </li>
      <li role="none">
        <button role="menuitem" type="button" className={`${item} text-rose-600 dark:text-rose-400`} onClick={(e) => onDelete(e, session.session_id)}>
          <Trash2 className="h-3.5 w-3.5" /> Delete
        </button>
      </li>
    </ul>
  );
};
