import { LAST_SESSION_KEY, SESSIONS_CACHE_KEY } from "../browser-data";
import type { StateCreator } from "zustand";
import { postAttachment } from "../attachmentUpload";
import { newMessageId } from "../message-id";
import { detailOf } from "../responseDetail";
import type {
  FlightLogEntry,
  PermissionMode,
  SessionData,
} from "../../types/mission";
import { NO_GATES } from "./gates";
import { convertHistoryToFlightLogs, earlierEntries, formatEventTime, ownPromptEntry, unrecordedPrompts, usableDefaultAgent } from "./helpers";
import { hearDelete, hearUpdate, readSessions, refreshedList, withUpdate } from "./listing";
import type { MissionStore, SessionsScope, SessionsSlice, SessionsView } from "./types";

// Listing requests overlap (switching scope or the archived view while a CLEAR re-lists): only
// the latest one may write the list, or a slow earlier response shows the view just left.
let latestListing = 0;

/** The first page of a listing; the organization-wide view (administrators) is never narrowed. */
function listingParams(scope: SessionsScope, view: SessionsView): URLSearchParams {
  return new URLSearchParams({ limit: "50", scope, view: scope === "organization" ? "all" : view });
}

/** The server answered that it would not: a failure to hear from it leaves open whether it did. */
class Refused extends Error {}

/**
 * Posts something the server takes once for its `message_id`. An answer that is slow or lost says
 * nothing of what became of the request, so it is asked again before calling it a failure.
 */
async function postOnce(url: string, body: Record<string, unknown>): Promise<Response> {
  const post = () =>
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: AbortSignal.timeout(15_000),
      body: JSON.stringify(body),
    });
  const res = await post().catch(post).catch(() => {
    throw new Error("the server did not answer. Sending it again does not start it twice.");
  });
  if (res.ok) return res;
  const reason =
    res.status === 401
      ? "you are signed out. Sign in again."
      : await detailOf(res, `the server answered with an error (${res.status}).`);
  // An error of the server, or of what stands before it, does not say that nothing was started.
  throw res.status < 500 ? new Refused(reason) : new Error(reason);
}

/** Upload the files chosen before the session existed, then start its first turn with them. */
async function startFirstTurnWithFiles(sessionId: string, files: File[], turn: Record<string, unknown>): Promise<void> {
  let keepsSession = false;
  try {
    const uploaded = await Promise.all(files.map((file) => postAttachment(sessionId, file)));
    await postOnce(`/v1/sessions/${sessionId}/turns`, {
      ...turn,
      attachment_ids: uploaded.map((item) => item.attachment_id),
    }).catch((err: unknown) => {
      // The turn may be running: the conversation stays, and sending again finds it.
      if (!(err instanceof Refused)) keepsSession = true;
      throw err;
    });
  } catch (err) {
    // The empty session would otherwise stay in the list with nothing in it.
    if (!keepsSession) await fetch(`/v1/sessions/${sessionId}`, { method: "DELETE" }).catch(() => {});
    throw err;
  }
}

/** The composer's state after a failed first send: the files are staged again, with the reason. */
function restoreStagedFiles(files: File[], err: unknown): Partial<MissionStore> {
  const reason = err instanceof Error ? err.message : String(err);
  return {
    attachmentError: `Could not send with attachments: ${reason}`,
    pendingAttachments: files.map((file, index) => ({
      attachmentId: `pending-${Date.now()}-${index}`,
      name: file.name,
      mime: file.type || "application/octet-stream",
      size: file.size,
      sha256: "",
      workspacePath: "",
      status: "staged" as const,
      file,
    })),
  };
}

/** What one session's context-window readout showed; another session starts without it. */
const NO_CONTEXT_USAGE = {
  contextTokens: null,
  contextLimit: null,
  contextModelLimit: null,
  contextTargetTokens: null,
  contextSource: null,
  contextTier2Tokens: null,
  contextTier3Tokens: null,
};

export { LAST_SESSION_KEY };

function readCachedSessions(): SessionData[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = localStorage.getItem(SESSIONS_CACHE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function writeCachedSessions(sessions: SessionData[]): void {
  if (typeof window === "undefined") return;
  try {
    const lightweight = sessions.slice(0, 50).map((s) => ({
      ...s,
      conversation_history: undefined,
    }));
    localStorage.setItem(SESSIONS_CACHE_KEY, JSON.stringify(lightweight));
  } catch {}
}

/** Drops what this browser remembers of a conversation the server does not have. */
export function forgetSession(sessionId: string): void {
  try {
    if (localStorage.getItem(LAST_SESSION_KEY) === sessionId) localStorage.removeItem(LAST_SESSION_KEY);
  } catch {}
  writeCachedSessions(readCachedSessions().filter((session) => session.session_id !== sessionId));
}

/** Where the messages a session came with start in its whole conversation. */
function firstLoadedIndex(session: SessionData): number {
  if (!session.total_messages || !session.conversation_history) return 0;
  return Math.max(0, session.total_messages - session.conversation_history.length);
}

export const createSessionsSlice: StateCreator<MissionStore, [], [], SessionsSlice> = (set, get) => ({
  session: null,
  sessions: readCachedSessions(),
  isLoadingSessions: false,
  sessionsNextCursor: null,
  sessionsIncludeArchived: false,
  sessionsScope: "mine",
  sessionsView: "personal",
  hasOlderHistory: false,
  isLoadingOlderHistory: false,
  historyStartIndex: 0,
  historyUserTurnsBefore: 0,
  hydratedSessionId: null,
  setSession: (session) => {
    if (!session) {
      set({ session: null, hydratedSessionId: null, hasOlderHistory: false, historyStartIndex: 0, historyUserTurnsBefore: 0 });
      return;
    }
    if (
      typeof window !== "undefined" &&
      session.session_id &&
      !session.is_draft &&
      session.session_id !== "draft" &&
      session.session_id !== "new"
    ) {
      try {
        localStorage.setItem(LAST_SESSION_KEY, session.session_id);
      } catch {}
    }
    const agents = get().availableAgents;
    const meta = (session.metadata as Record<string, unknown>) || {};
    const mode = (session.inference_mode || meta.inference_mode || "agent") as "agent" | "direct";
    const agentId = session.agent_id || (meta.agent_id as string);
    const targetAgent = agents.find((a) => a.id === agentId) || agents[0];
    const targetModel =
      session.selected_model ||
      (meta.selected_model as string) ||
      (mode === "agent" && targetAgent?.model ? targetAgent.model : get().selectedModel);

    // Rehydrate flight log from conversation history with reasoning and tool calls
    const history = session.conversation_history || [];
    const startIndex = firstLoadedIndex(session);
    const initialLogs = convertHistoryToFlightLogs(history, session.session_id, startIndex);

    // A pending human gate must survive re-hydration of the *same* session
    // (reconnect sync / snapshot refetch); only switching sessions clears it. So must a message
    // sent here that the record was read too early to hold.
    const sessionChanged = get().session?.session_id !== session.session_id;
    const ownPrompts = sessionChanged ? [] : unrecordedPrompts(get().pendingSelfPrompts, history);

    const earlier = sessionChanged ? [] : earlierEntries(get().flightLog, session.session_id, startIndex);

    set({
      session,
      hydratedSessionId: session.session_id,
      permissionMode: (meta.permission_mode as PermissionMode | undefined) ?? "",
      inferenceMode: mode,
      activeAgent: targetAgent || get().activeAgent,
      selectedModel: mode === "agent" && targetAgent?.model ? targetAgent.model : targetModel,
      flightLog: [...earlier, ...initialLogs, ...ownPrompts.map(ownPromptEntry)],
      reasoningStream: "",
      isReasoningActive: false,
      isExecuting: false,
      ...(earlier.length > 0
        ? {}
        : {
            hasOlderHistory: Boolean(session.has_older_history),
            historyStartIndex: startIndex,
            historyUserTurnsBefore: session.user_turns_before ?? 0,
          }),
      turnBinding: sessionChanged ? null : get().turnBinding,
      ...(sessionChanged ? { ...NO_GATES, readOnlyReason: null } : {}),
      // A reconnect re-hydrates the same session, so a discontinuity recorded for it
      // must survive; switching sessions starts from a fresh, complete snapshot.
      isStreamContinuous: sessionChanged ? true : get().isStreamContinuous,
      pendingSelfPrompts: ownPrompts,
      pendingMessages: sessionChanged ? [] : get().pendingMessages,
      pendingAttachments: sessionChanged ? [] : get().pendingAttachments,
      attachmentError: sessionChanged ? null : get().attachmentError,
      // Per-session ephemeral state: reset on switch
      fileDiffs: sessionChanged ? [] : get().fileDiffs,
      goal: sessionChanged ? null : get().goal,
      selectedChangePath: sessionChanged ? null : get().selectedChangePath,
      changesVersion: sessionChanged ? get().changesVersion + 1 : get().changesVersion,
      terminalLogs: sessionChanged
        ? "\x1b[38;5;208m[SYSTEM]\x1b[0m Session workspace attached.\r\n"
        : get().terminalLogs,
      terminalBase: sessionChanged ? 0 : get().terminalBase,
      terminalActivity: sessionChanged ? false : get().terminalActivity,
      terminalOpen: sessionChanged ? null : get().terminalOpen,
      inspectorAutoOpened: sessionChanged ? false : get().inspectorAutoOpened,
      runningProcesses: sessionChanged ? 0 : get().runningProcesses,
      terminalEpoch: sessionChanged ? get().terminalEpoch + 1 : get().terminalEpoch,
      liveToolOutput: sessionChanged ? {} : get().liveToolOutput,
      // The pre-fetch below lists this session's artifacts; until then none of another's show.
      ...(sessionChanged ? { artifacts: [], selectedArtifactId: null, ...NO_CONTEXT_USAGE } : {}),
      checklist: session.checklist ?? [],
      suggestedFollowup:
        session.suggested_followup ||
        ((meta.suggested_followup as string) ?? null),
      statusMessage: "System Ready. Standing by for instructions.",
      harnessStatus: null,
    });

    // Pre-fetch the session's artifacts so the list is visible without opening the drawer.
    if (!session.is_draft && session.session_id !== "draft" && session.session_id !== "new") {
      fetch(`/v1/sessions/${session.session_id}/artifacts`)
        .then((res) => (res.ok ? res.json() : null))
        .then((data: unknown) => {
          if (Array.isArray(data) && session.session_id === get().session?.session_id) {
            set({ artifacts: data });
          }
        })
        .catch(() => {});
    }

    // If conversation_history was not pre-loaded on this session object, fetch it from backend
    if (!session.conversation_history) {
      fetch(`/v1/sessions/${session.session_id}?tail=50`)
        .then((res) => (res.ok ? res.json() : null))
        .then((fullData: SessionData | null) => {
          if (fullData && fullData.session_id === get().session?.session_id && fullData.conversation_history) {
            const startIdx = firstLoadedIndex(fullData);
            const rehydrated = convertHistoryToFlightLogs(fullData.conversation_history, fullData.session_id, startIdx);
            const followup =
              fullData.suggested_followup ||
              ((fullData.metadata?.suggested_followup as string) ?? get().suggestedFollowup);
            const shouldSetLogs = !get().isExecuting && get().flightLog.length === 0;
            set({
              ...(shouldSetLogs && rehydrated.length > 0 ? { flightLog: rehydrated } : {}),
              suggestedFollowup: followup,
              hasOlderHistory: Boolean(fullData.has_older_history),
              historyStartIndex: startIdx,
              historyUserTurnsBefore: fullData.user_turns_before ?? 0,
              session: { ...get().session!, conversation_history: fullData.conversation_history },
            });
          }
        })
        .catch(() => {
          // Ignore network errors on background history fetch
        });
    }
  },
  loadOlderHistory: async () => {
    const { session, historyStartIndex, isLoadingOlderHistory, hasOlderHistory } = get();
    if (!session || isLoadingOlderHistory || !hasOlderHistory) return;
    set({ isLoadingOlderHistory: true });
    try {
      const res = await fetch(
        `/v1/sessions/${session.session_id}/messages?before_index=${historyStartIndex}&limit=50`
      );
      if (!res.ok) return;
      const data: {
        messages: NonNullable<SessionData["conversation_history"]>;
        has_more: boolean;
        start_index: number;
        user_turns_before: number;
      } = await res.json();
      // Another session was opened, or this one was read again, while the page was loading: it
      // no longer comes just before what is shown.
      if (get().session?.session_id !== session.session_id || get().historyStartIndex !== historyStartIndex) return;
      if (!Array.isArray(data.messages) || data.messages.length === 0) {
        set({ hasOlderHistory: false });
        return;
      }
      const olderLogs = convertHistoryToFlightLogs(data.messages, session.session_id, data.start_index);
      set({
        flightLog: [...olderLogs, ...get().flightLog],
        hasOlderHistory: data.has_more,
        historyStartIndex: data.start_index,
        historyUserTurnsBefore: data.user_turns_before,
      });
    } catch {
      // Ignore network errors
    } finally {
      set({ isLoadingOlderHistory: false });
    }
  },
  setSessions: (sessions) => set({ sessions }),
  fetchSessions: async (includeArchived = get().sessionsIncludeArchived, scope = get().sessionsScope, view = get().sessionsView) => {
    const ticket = ++latestListing;
    set({ isLoadingSessions: true, sessionsIncludeArchived: includeArchived, sessionsScope: scope, sessionsView: view });
    try {
      // The backend always lists the authenticated identity's organization; the client
      // only chooses between its own sessions and (administrators) the whole organization.
      const params = listingParams(scope, view);
      if (includeArchived) params.set("archived", "true");
      const page = await readSessions(params);
      if (ticket !== latestListing || !page) return;
      set({ sessions: page.sessions, sessionsNextCursor: page.nextCursor });
      if (scope === "mine" && view === "personal") writeCachedSessions(page.sessions);
    } catch {
      // Offline fallback
    } finally {
      if (ticket === latestListing) set({ isLoadingSessions: false });
    }
  },
  refreshSessionStatuses: async () => {
    const { sessionsIncludeArchived, sessionsScope, sessionsView } = get();
    const ticket = latestListing;
    // Only what was shown when the list was asked for can be missing from it: a conversation
    // created since is not one that was deleted.
    const shown = new Set(get().sessions.map((s) => s.session_id));
    try {
      const params = listingParams(sessionsScope, sessionsView);
      if (sessionsIncludeArchived) params.set("archived", "true");
      const page = await readSessions(params);
      // An explicit listing started meanwhile (another scope, a reload) wins.
      if (ticket !== latestListing || !page) return;
      set((state) => {
        const sessions = refreshedList(state.sessions, page, shown);
        // The cache seeds the next page load, which opens on the person's own sessions.
        if (state.sessionsScope === "mine" && state.sessionsView === "personal") writeCachedSessions(sessions);
        return { sessions };
      });
    } catch {
      // The next tick tries again.
    }
  },
  loadMoreSessions: async () => {
    const { sessionsNextCursor, sessionsIncludeArchived, sessionsScope, sessionsView, isLoadingSessions } = get();
    if (!sessionsNextCursor || isLoadingSessions) return;
    const ticket = ++latestListing;
    set({ isLoadingSessions: true });
    try {
      const params = listingParams(sessionsScope, sessionsView);
      params.set("cursor", sessionsNextCursor);
      if (sessionsIncludeArchived) params.set("archived", "true");
      const page = await readSessions(params);
      if (ticket !== latestListing || !page) return;
      set((state) => {
        const known = new Set(state.sessions.map((s) => s.session_id));
        return {
          sessions: [...state.sessions, ...page.sessions.filter((s) => !known.has(s.session_id))],
          sessionsNextCursor: page.nextCursor,
        };
      });
    } catch {
      // Keep the pages already loaded; the button stays available for a retry.
    } finally {
      if (ticket === latestListing) set({ isLoadingSessions: false });
    }
  },
  initDraftSession: () => {
    // A new session starts with the member's default agent when one applies, else the last one.
    const preferred = usableDefaultAgent(get().availableAgents, get().defaultAgentId);
    const active = preferred ?? get().activeAgent;
    const draft: SessionData = {
      session_id: "draft",
      title: "New Conversation",
      tenant_org_id: "default_org",
      tenant_user_id: "default_user",
      sandbox_status: "non_existent",
      agent_id: active.id,
      is_draft: true,
    };
    set({
      session: draft,
      activeAgent: active,
      ...(preferred ? { selectedModel: preferred.model || get().selectedModel } : {}),
      hydratedSessionId: null,
      artifacts: [],
      selectedArtifactId: null,
      ...NO_CONTEXT_USAGE,
      flightLog: [],
      terminalLogs: "[AVIONICS] Ready for prompt dispatch.\r\n",
      terminalBase: 0,
      terminalActivity: false,
      terminalOpen: null,
      inspectorAutoOpened: false,
      runningProcesses: 0,
      terminalEpoch: get().terminalEpoch + 1,
      liveToolOutput: {},
      fileDiffs: [],
      reasoningStream: "",
      isReasoningActive: false,
      isExecuting: false,
      ...NO_GATES,
      readOnlyReason: null,
      pendingMessages: [],
      checklist: [],
      suggestedFollowup: null,
      statusMessage: "System Ready. Standing by for instructions.",
      harnessStatus: null,
    });
    return draft;
  },
  createSessionWithPrompt: async (prompt: string, model?: string, messageId?: string, files: File[] = []) => {
    const active = get().activeAgent;
    const targetAgentId = active.id;
    const cleanPrompt = prompt.trim();
    const promptMessageId = messageId || newMessageId();
    const rawModel = get().inferenceMode === "direct" ? model || get().selectedModel : undefined;
    const effort = get().session?.metadata?.reasoning_effort;
    // What both the creation and a first turn sent after it say.
    const choices = { agent_id: targetAgentId, mode: get().inferenceMode, ...(rawModel ? { model: rawModel } : {}) };
    set({ isExecuting: true, statusMessage: "Initializing mission session and dispatching..." });
    try {
      const res = await postOnce("/v1/sessions", {
        // Files can only be uploaded to a session that exists: with some, the session is
        // created empty and its first turn starts below, once they are uploaded.
        ...(files.length ? {} : { initial_prompt: cleanPrompt }),
        ...choices,
        message_id: promptMessageId,
        ...(effort ? { metadata: { reasoning_effort: effort } } : {}),
        ...(get().permissionMode ? { permission_mode: get().permissionMode } : {}),
        ...(get().selectedSandboxId ? { sandbox_id: get().selectedSandboxId } : {}),
      });
      const newSession: SessionData = await res.json();
      if (files.length) {
        await startFirstTurnWithFiles(newSession.session_id, files, {
          ...choices,
          prompt: cleanPrompt,
          message_id: promptMessageId,
          ...(effort ? { reasoning_effort: effort } : {}),
        });
      }
      const initialLogs: FlightLogEntry[] = [
        {
          id: promptMessageId,
          role: "USER",
          content: cleanPrompt,
          timestamp: formatEventTime(),
          messageId: promptMessageId,
          authorUserId: null,
        },
      ];
      set((state) => ({
        sessions: [
          newSession,
          ...state.sessions.filter(
            (s) => s.session_id !== "draft" && s.session_id !== newSession.session_id
          ),
        ],
        session: newSession,
        // Created here, so already complete: the prompt shows at once, and the snapshot follows.
        hydratedSessionId: newSession.session_id,
        artifacts: [],
        selectedArtifactId: null,
        ...NO_CONTEXT_USAGE,
        flightLog: initialLogs,
        pendingSelfPrompts: [
          ...state.pendingSelfPrompts,
          { messageId: promptMessageId, content: cleanPrompt, authorUserId: null },
        ],
        terminalLogs: `\x1b[38;5;208m[AVIONICS]\x1b[0m Session initialized for ${newSession.session_id}.\r\n`,
        terminalBase: 0,
        terminalActivity: false,
        terminalOpen: null,
        inspectorAutoOpened: false,
        runningProcesses: 0,
        terminalEpoch: get().terminalEpoch + 1,
        liveToolOutput: {},
        fileDiffs: [],
        isExecuting: true,
        statusMessage: "Executing mission turn...",
      }));
      if (typeof window !== "undefined" && newSession.session_id) {
        try {
          localStorage.setItem(LAST_SESSION_KEY, newSession.session_id);
        } catch {}
      }
      return newSession;
    } catch (err) {
      console.error("Failed to create session with prompt:", err);
      set({
        isExecuting: false,
        statusMessage: "Failed to initialize session",
        // Nothing was sent: the message goes back in the box, with the reason beside it.
        flightLog: get().flightLog.filter((entry) => entry.messageId !== promptMessageId),
        pendingSelfPrompts: [],
        composerSeed: { text: cleanPrompt, messageId: promptMessageId, nonce: Date.now() },
        ...(files.length
          ? restoreStagedFiles(files, err)
          : { attachmentError: `Your message was not sent: ${err instanceof Error ? err.message : String(err)}` }),
      });
      return null;
    }
  },
  createSession: async (title?: string, agentId?: string) => {
    const active = get().activeAgent;
    const targetAgentId = agentId || active.id;
    try {
      const res = await fetch("/v1/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: AbortSignal.timeout(8000),
        body: JSON.stringify({
          title: title || "New Session",
          agent_id: targetAgentId,
        }),
      });
      if (res.ok) {
        const newSession: SessionData = await res.json();
        set((state) => ({
          sessions: [newSession, ...state.sessions],
          session: newSession,
          hydratedSessionId: newSession.session_id,
          artifacts: [],
          selectedArtifactId: null,
          ...NO_CONTEXT_USAGE,
          flightLog: [],
          terminalLogs: `\x1b[38;5;208m[AVIONICS]\x1b[0m Workspace initialized for ${newSession.session_id}.\r\n`,
          terminalBase: 0,
          terminalActivity: false,
          terminalOpen: null,
          inspectorAutoOpened: false,
          runningProcesses: 0,
          terminalEpoch: get().terminalEpoch + 1,
          liveToolOutput: {},
          fileDiffs: [],
        }));
        return newSession;
      }
      throw new Error("Backend session creation failed");
    } catch {
      // Local fallback session
      const fallback: SessionData = {
        session_id: `session_${Date.now().toString(36)}`,
        title: title || "New Session",
        tenant_org_id: "default_org",
        tenant_user_id: "default_user",
        sandbox_status: "running",
        agent_id: targetAgentId,
      };
      set((state) => ({
        sessions: [fallback, ...state.sessions],
        session: fallback,
        flightLog: [],
        terminalLogs: `\x1b[38;5;208m[AVIONICS]\x1b[0m Workspace initialized for ${fallback.session_id}.\r\n`,
        terminalBase: 0,
        terminalActivity: false,
        terminalOpen: null,
        inspectorAutoOpened: false,
        runningProcesses: 0,
        terminalEpoch: get().terminalEpoch + 1,
        liveToolOutput: {},
        fileDiffs: [],
      }));
      return fallback;
    }
  },
  deleteSession: async (sessionId: string) => {
    const failed = "The conversation could not be deleted. Check your connection and try again.";
    let res: Response;
    try {
      // Its sandbox is torn down before the server answers.
      res = await fetch(`/v1/sessions/${sessionId}`, { method: "DELETE", signal: AbortSignal.timeout(60000) });
    } catch {
      // Whether it went through is unknown: the list says, not this page.
      void get().refreshSessionStatuses();
      return failed;
    }
    // Already gone (deleted in another tab) is what was asked for.
    if (!res.ok && res.status !== 404) return detailOf(res, failed);
    hearDelete(sessionId);
    forgetSession(sessionId);
    const current = get().session;
    const remaining = get().sessions.filter((s) => s.session_id !== sessionId);
    set({
      sessions: remaining,
      session: current?.session_id === sessionId ? (remaining[0] || null) : current,
    });
    return null;
  },
  resetAllSessions: async () => {
    try {
      const res = await fetch("/v1/sessions/reset", {
        method: "POST",
        signal: AbortSignal.timeout(30000),
      });
      if (!res.ok) return null;
      const data = await res.json();
      const newSession: SessionData = data.new_session;
      set({
        session: newSession,
        hydratedSessionId: newSession.session_id,
        flightLog: [],
        checklist: [],
        fileDiffs: [],
        artifacts: [],
        selectedArtifactId: null,
        ...NO_CONTEXT_USAGE,
      });
      // Only the caller's sessions were deleted; re-list so sessions shared with them (and,
      // in the organization view, other members' sessions) stay in the sidebar.
      await get().fetchSessions();
      return newSession;
    } catch {
      return null;
    }
  },
  updateSessionTitle: (sessionId, newTitle) => {
    set((state) => {
      const updatedSessions = state.sessions.map((s) =>
        s.session_id === sessionId ? { ...s, title: newTitle } : s
      );
      const updatedSession =
        state.session?.session_id === sessionId
          ? { ...state.session, title: newTitle }
          : state.session;
      return { sessions: updatedSessions, session: updatedSession };
    });
  },
  applySessionUpdate: (sessionId, update) => {
    hearUpdate(sessionId, update);
    set((state) => ({
      sessions: state.sessions.map((s) => (s.session_id === sessionId ? withUpdate(s, update) : s)),
      session: state.session?.session_id === sessionId ? withUpdate(state.session, update) : state.session,
    }));
  },
  setSessionFlags: async (sessionId, flags) => {
    const applyLocally = () => get().applySessionUpdate(sessionId, flags);
    try {
      const res = await fetch(`/v1/sessions/${sessionId}/flags`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(flags),
        signal: AbortSignal.timeout(8000),
      });
      if (!res.ok) return false;
      applyLocally();
      return true;
    } catch {
      // A failed pin/archive must be visible: the caller re-fetches the list instead of
      // rendering a state the server never accepted.
      return false;
    }
  },
});
