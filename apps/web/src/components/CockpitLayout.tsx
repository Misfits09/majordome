"use client";

import { HarnessBanner, MissionBanner, ThreadBanner } from "./ThreadBanner";
import React, { useCallback, useEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import { Group, Panel, Separator, useDefaultLayout } from "react-resizable-panels";
import { FlightTelemetryHeader } from "./FlightTelemetryHeader";
import { ConnectionBanner } from "./ConnectionBanner";
import { FlightLogStream } from "./FlightLogStream";
import { IgnitionConsole } from "./IgnitionConsole";
import { InspectorTop } from "./InspectorTop";
import { useSessionStatusPolling } from "../lib/useSessionStatusPolling";
import { useTurnAttention } from "../lib/turn-attention";
import { StreamingTerminal } from "./StreamingTerminal";
import { SessionSidebar } from "./Sidebar/SessionSidebar";
import { TurnInspector } from "./TurnInspector";
import { MemoryInspector } from "./MemoryInspector";
import { MissionWebSocket } from "../lib/websocket";
import { useCockpitSend } from "../lib/cockpit-events";
import { CommandPalette } from "./CommandPalette";
import { newMessageId } from "../lib/message-id";
import { useMissionStore } from "../lib/store";
import { forgetSession } from "../lib/store/sessions";
import type { ApprovalRememberScope, AttachmentInfo } from "../types/mission";
import { useAuth } from "./AuthProvider";
import { GripVertical, X } from "lucide-react";
import { SessionAccessPrompt } from "./SessionAccessPrompt";
import { SessionMissing } from "./SessionMissing";

const CONVERSATION_PANEL = "flight-stream-panel";
const INSPECTOR_PANEL = "telemetry-inspector-panel";

interface CockpitLayoutProps {
  sessionId?: string;
}

export const CockpitLayout: React.FC<CockpitLayoutProps> = ({ sessionId }) => {
  const router = useRouter();
  const wsRef = useRef<MissionWebSocket | null>(null);
  const session = useMissionStore((s) => s.session);
  const hydratedSessionId = useMissionStore((s) => s.hydratedSessionId);
  // The URL names a conversation whose full record has not arrived: text typed now would be saved
  // under whatever was open before, and a sidebar row has no transcript to show.
  const isTargetSession = !!sessionId && sessionId !== "draft" && sessionId !== "new";
  const opening = isTargetSession && (hydratedSessionId !== sessionId || session?.session_id !== sessionId);
  const setSession = useMissionStore((s) => s.setSession);
  const isRightPanelOpen = useMissionStore((s) => s.isRightPanelOpen);
  const fetchSessions = useMissionStore((s) => s.fetchSessions);
  const fetchAgents = useMissionStore((s) => s.fetchAgents);
  const fetchModels = useMissionStore((s) => s.fetchModels);
  const initDraftSession = useMissionStore((s) => s.initDraftSession);
  const createSessionWithPrompt = useMissionStore((s) => s.createSessionWithPrompt);

  const terminalOpen = useMissionStore((s) => s.terminalOpen);
  const terminalActivity = useMissionStore((s) => s.terminalActivity);
  const setTerminalOpen = useMissionStore((s) => s.setTerminalOpen);
  // Shown once something has printed (or when asked for): an empty terminal is wasted room.
  const terminalExpanded = terminalOpen ?? terminalActivity;
  const toggleTerminal = () => setTerminalOpen(!terminalExpanded);

  // The page loads this component in the browser only, so the saved widths can be read while rendering.
  const panelLayout = useDefaultLayout({
    id: "majordome-cockpit-panels",
    panelIds: isRightPanelOpen ? [CONVERSATION_PANEL, INSPECTOR_PANEL] : [CONVERSATION_PANEL],
  });

  const [isMobile, setIsMobile] = React.useState(false);
  const [accessDenied, setAccessDenied] = React.useState<string | null>(null);
  const [missing, setMissing] = React.useState(false);
  // The read of the conversation failed (the socket, which keeps retrying, may still bring it).
  const [unread, setUnread] = React.useState<string | null>(null);
  const [openAttempt, setOpenAttempt] = React.useState(0);
  const openFailed = opening && unread === sessionId;
  const retryOpen = useCallback(() => {
    setUnread(null);
    setOpenAttempt((attempt) => attempt + 1);
    wsRef.current?.connect();
  }, []);

  const setIsLeftSidebarOpen = useMissionStore((s) => s.setIsLeftSidebarOpen);
  const restoreLayoutPreferences = useMissionStore((s) => s.restoreLayoutPreferences);
  useEffect(() => restoreLayoutPreferences(), [restoreLayoutPreferences]);

  useEffect(() => {
    const checkMobile = () => {
      setIsMobile(window.innerWidth < 768);
    };
    checkMobile();
    // On a phone the sidebar is a drawer: start with the conversation, not the list.
    if (window.innerWidth < 768) setIsLeftSidebarOpen(false);
    window.addEventListener("resize", checkMobile);
    return () => window.removeEventListener("resize", checkMobile);
  }, [setIsLeftSidebarOpen]);

  // Opening a conversation from the drawer closes it.
  useEffect(() => {
    if (window.innerWidth < 768) setIsLeftSidebarOpen(false);
  }, [sessionId, setIsLeftSidebarOpen]);

  // Load session list, models, and agent personas on mount
  useEffect(() => {
    fetchSessions();
    fetchAgents();
    fetchModels();
  }, [fetchSessions, fetchAgents, fetchModels]);

  // Sync session from URL parameter if provided
  const onScreen = useRef(true);
  useEffect(() => {
    onScreen.current = true;
    return () => {
      onScreen.current = false;
    };
  }, []);
  useEffect(() => {
    if (!sessionId || sessionId === "draft" || sessionId === "new") {
      if (!session || !session.is_draft) {
        initDraftSession();
      }
      return;
    }
    if (hydratedSessionId === sessionId) return;

    // The socket's snapshot is the baseline (it alone carries a running turn); this read only
    // shows the transcript sooner when the socket is slow, so it asks for the recent tail.
    let failure: ReturnType<typeof setTimeout> | undefined;
    // Said after a moment: the socket usually brings the conversation in that time.
    const failed = () => {
      failure = setTimeout(() => setUnread(sessionId), 1500);
    };
    fetch(`/v1/sessions/${sessionId}?tail=50`, { signal: AbortSignal.timeout(20000) })
      .then((res) => {
        if (res.status === 403) setAccessDenied(sessionId);
        if (res.status === 404) {
          forgetSession(sessionId);
          setMissing(true);
        }
        if (!res.ok && res.status !== 403 && res.status !== 404) failed();
        return res.ok ? res.json() : null;
      })
      .then((data) => {
        // The person opened another conversation meanwhile (leaving this one asks for it again):
        // shown now, it took that one's place and erased what they had started to type.
        if (!onScreen.current) return;
        // Arriving after the snapshot, it would rewind the transcript live events built on.
        if (useMissionStore.getState().hydratedSessionId === sessionId) return;
        if (data && data.session_id === sessionId) {
          setSession(data);
        }
      })
      .catch(failed);
    return () => clearTimeout(failure);
  }, [sessionId, session, hydratedSessionId, openAttempt, setSession, initDraftSession]);

  const { user, refreshUser } = useAuth();
  const token = user?.accessToken || "";
  useSessionStatusPolling(token, user?.user_id ?? "");
  useTurnAttention(session?.title ? `${session.title} · Majordome` : "Majordome");
  const activeSessionId = sessionId || session?.session_id;
  const isDraft = !activeSessionId || activeSessionId === "draft" || activeSessionId === "new" || session?.is_draft;

  // Connect or reconnect WebSocket only when target active session or token changes
  useEffect(() => {
    if (isDraft || !activeSessionId) {
      if (wsRef.current) {
        wsRef.current.disconnect();
        wsRef.current = null;
      }
      return;
    }

    // Preserve existing live socket if already targeting this session and token
    if (wsRef.current) {
      if (
        wsRef.current.getSessionId() === activeSessionId &&
        wsRef.current.getToken() === token &&
        wsRef.current.isConnectedOrConnecting()
      ) {
        return;
      }
      wsRef.current.disconnect();
      wsRef.current = null;
    }

    const ws = new MissionWebSocket(activeSessionId, undefined, token);
    ws.connect();
    wsRef.current = ws;

    return () => {
      ws.disconnect();
      wsRef.current = null;
    };
  }, [activeSessionId, token, isDraft]);

  // The sign-in may have been renewed since (another tab): asked once per refusal, which also goes
  // to the sign-in page when it has ended.
  const liveRefusal = useMissionStore((s) => s.liveRefusal);
  const askedAgainFor = useRef<MissionWebSocket | null>(null);
  useEffect(() => {
    const ws = wsRef.current;
    if (liveRefusal !== "signed_out" || !ws || askedAgainFor.current === ws) return;
    askedAgainFor.current = ws;
    void refreshUser().then((signedIn) => {
      if (signedIn && wsRef.current === ws) ws.connect();
    });
  }, [liveRefusal, refreshUser]);

  const handleIgnite = async (
    prompt: string,
    model?: string,
    messageId?: string,
    attachmentIds?: string[],
    delivery: "steer" | "queue" = "steer",
    files?: File[],
    reasoningEffort?: string
  ) => {
    if (isDraft) {
      const newSession = await createSessionWithPrompt(prompt, model, messageId, files);
      if (newSession) {
        router.push(`/chat/${newSession.session_id}`);
      }
      return;
    }
    wsRef.current?.sendTurn(prompt, model, messageId, attachmentIds, delivery, reasoningEffort);
  };

  const handleCancelPending = (messageId: string) => {
    wsRef.current?.cancelPendingMessage(messageId);
  };

  const handleCancel = () => {
    wsRef.current?.cancelTurn();
  };

  const sendFromCockpit = useCallback(
    (text: string, attachments: AttachmentInfo[]) => {
      const messageId = newMessageId();
      useMissionStore
        .getState()
        .appendOwnUserMessage({ messageId, content: text, authorUserId: user?.user_id ?? null, attachments });
      wsRef.current?.sendTurn(text, undefined, messageId, attachments.map((a) => a.attachmentId), "steer");
    },
    [user?.user_id],
  );
  useCockpitSend(sendFromCockpit);

  const handleRetryTurn = (prompt: string, model?: string) => {
    // Recovery for an interrupted turn: re-dispatch its prompt as a fresh turn,
    // recording the optimistic entry so the echoed broadcast dedupes against it.
    const messageId = newMessageId();
    useMissionStore.getState().appendOwnUserMessage({
      messageId,
      content: prompt,
      authorUserId: user?.user_id ?? null,
    });
    wsRef.current?.sendTurn(prompt, model, messageId);
  };

  const handleAnswerQuestion = (questionId: string, selectedOptions: string[], customText?: string) => {
    wsRef.current?.answerQuestion(questionId, selectedOptions, customText);
  };

  const handleApprove = (actionId: string, remember?: ApprovalRememberScope) => {
    wsRef.current?.submitApproval(actionId, true, remember);
  };

  const handleReject = (actionId: string) => {
    wsRef.current?.submitApproval(actionId, false);
  };

  if (missing) return <SessionMissing />;
  if (accessDenied && accessDenied === sessionId) {
    return <SessionAccessPrompt sessionId={accessDenied} />;
  }

  return (
    <div className="h-full w-full flex flex-col bg-surface-base text-foreground font-sans overflow-hidden">
      {/* First in the tab order: the conversations and the header come before the composer. */}
      <a
        href="#instruction-input"
        onClick={(event) => {
          event.preventDefault();
          document.getElementById("instruction-input")?.focus();
        }}
        className="sr-only z-[70] rounded-md border border-brand bg-surface-base px-3 py-1.5 text-sm font-medium text-foreground focus:not-sr-only focus:absolute focus:left-2 focus:top-2"
      >
        Skip to the message field
      </a>
      <CommandPalette />
      {/* Top Application Header */}
      <FlightTelemetryHeader />
      {!isDraft && <ConnectionBanner key={activeSessionId} />}
      {!isDraft && <ThreadBanner />}
      {!isDraft && <HarnessBanner />}
      {!isDraft && <MissionBanner />}

      {/* Main Cockpit Layout with Collapsible Session Sidebar */}
      <div className="flex-1 flex overflow-hidden">
        {/* Left Navigation Sidebar */}
        <SessionSidebar />

        {/* Cockpit Split Pane */}
        <div className="flex-1 flex overflow-hidden">
          {isMobile ? (
            <div className="flex min-h-0 flex-col h-full w-full bg-surface-base relative">
              <FlightLogStream
                  onAnswerQuestion={handleAnswerQuestion}
                  onApprove={handleApprove}
                  onReject={handleReject}
                  onRetryTurn={handleRetryTurn}
                  opening={opening}
                  onRetryOpen={openFailed ? retryOpen : undefined}
                />
              <IgnitionConsole
                onIgnite={handleIgnite}
                onCancel={handleCancel}
                onCancelPending={handleCancelPending}
                loading={opening}
              />

              {/* Mobile Full-Screen Inspector Sheet */}
              {isRightPanelOpen && (
                <div className="fixed inset-0 z-50 bg-void flex flex-col animate-in fade-in duration-200">
                  <div className="h-12 px-4 border-b border-surface-border flex items-center justify-between bg-surface-sidebar">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-semibold text-foreground">Inspector</span>
                      <span className="text-xs text-neutral-500">Changes, files, processes</span>
                    </div>
                    <button
                      type="button"
                      onClick={() => useMissionStore.getState().setIsRightPanelOpen(false)}
                      className="p-1.5 rounded-md hover:bg-surface-elevated text-neutral-400 hover:text-foreground cursor-pointer"
                      aria-label="Close Inspector"
                    >
                      <X className="w-4 h-4" />
                    </button>
                  </div>
                  <div className="flex-1 flex flex-col overflow-hidden">
                    <div className="min-h-0 flex-1 overflow-hidden border-b border-surface-border">
                      <InspectorTop />
                    </div>
                    <div className={`overflow-hidden bg-void ${terminalExpanded ? "h-2/5" : "h-8"}`}>
                      <StreamingTerminal collapsed={!terminalExpanded} onToggle={toggleTerminal} />
                    </div>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <Group
              orientation="horizontal"
              defaultLayout={panelLayout.defaultLayout}
              onLayoutChanged={panelLayout.onLayoutChanged}
              className="h-full w-full"
            >
              {/* Center Panel: Continuous Flight Stream & Ignition Console */}
              <Panel
                id={CONVERSATION_PANEL}
                defaultSize={isRightPanelOpen ? "50%" : "100%"}
                minSize="30%"
                className="flex flex-col h-full bg-surface-base"
                style={{ overflow: "hidden" }}
              >
                <FlightLogStream
                  onAnswerQuestion={handleAnswerQuestion}
                  onApprove={handleApprove}
                  onReject={handleReject}
                  onRetryTurn={handleRetryTurn}
                  opening={opening}
                  onRetryOpen={openFailed ? retryOpen : undefined}
                />
                <IgnitionConsole
                onIgnite={handleIgnite}
                onCancel={handleCancel}
                onCancelPending={handleCancelPending}
                loading={opening}
              />
              </Panel>

              {/* Draggable Divider Handle */}
              {isRightPanelOpen && (
                <Separator aria-label="Resize the inspector" className="w-1.5 bg-border/60 hover:bg-cyan/50 transition-colors flex items-center justify-center cursor-col-resize group relative select-none">
                  <div className="h-8 w-1 rounded-full bg-muted-foreground/40 group-hover:bg-cyan group-hover:shadow-[0_0_8px_rgba(0,242,254,0.6)] transition-all flex items-center justify-center">
                    <GripVertical className="w-3 h-3 text-transparent group-hover:text-cyan/80" />
                  </div>
                </Separator>
              )}

              {/* Right Panel: Monaco Diff Matrix & Streaming Terminal */}
              {isRightPanelOpen && (
                <Panel
                  id={INSPECTOR_PANEL}
                  defaultSize="50%"
                  minSize="25%"
                  collapsible={true}
                  className="flex flex-col h-full bg-void"
                  style={{ overflow: "hidden" }}
                >
                  {/* Top: the inspector tabs; bottom: the terminal, folded to its title until used */}
                  <div className="min-h-0 flex-1 overflow-hidden">
                    <InspectorTop />
                  </div>
                  <div className={`overflow-hidden border-t border-border ${terminalExpanded ? "h-2/5" : "h-8"}`}>
                    <StreamingTerminal collapsed={!terminalExpanded} onToggle={toggleTerminal} />
                  </div>
                </Panel>
              )}
            </Group>
          )}
        </div>
      </div>

      {/* Modal Settings fallback */}

      {/* Turn Inspector slide-over (persisted turn traces + interrupted-turn retry) */}
      <TurnInspector onRetryTurn={handleRetryTurn} />

      {/* Memory Inspector slide-over (view/forget long-term memory) */}
      <MemoryInspector />
    </div>
  );
};
