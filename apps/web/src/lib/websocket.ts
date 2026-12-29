import type { HarnessQuota } from "./harness";
import { useMissionStore } from "./store";
import { formatEventTime } from "./store/helpers";
import {
  ApprovalRememberScope,
  ArtifactItem,
  ChecklistTask,
  DecisionQuestion,
  FileDiffItem,
  FlightLogEntry,
  ReplayFrame,
  SessionData,
  SubagentReport,
  SubagentStep,
  SyncFrame,
  TurnBinding,
  TurnErrorInfo,
} from "../types/mission";
import {
  advanceCursor,
  adoptCursor,
  isAlreadyApplied,
  readCursor,
  rewindCursor,
  selectUnseenEvents,
} from "./session-cursor";
import { isCoveredText, planSync, type SyncPlan } from "./sync-plan";
import { sessionUpdateFrom } from "./session-update";
import { isArtifactCall } from "./artifact-calls";
import { noticeEntry, noticeText, subagentNames } from "./system-notices";
import { UnackedTurns } from "./unacked-turns";

/** The control frame that says the server did not act on a frame of this client. */
interface RefusalFrame {
  detail?: string;
  code?: string;
  frame?: string;
  message_id?: string;
  action_id?: string;
  retry?: boolean;
}

/** Frames a person sent on purpose: failing to handle one is worth telling them. */
const NOTICED_FRAMES = new Set(["turn", "approval", "answer_question", "cancel"]);

/**
 * The transport boundary. Server frames are untyped JSON whose payload shape is
 * discriminated by `event_type`; declaring the known fields here keeps that boundary
 * explicit instead of spreading casts through every event branch.
 */
interface EventPayload {
  delta?: string;
  status?: string;
  created_at?: number;
  state?: string;
  message?: string;
  error?: string;
  reason?: string;
  turns_taken?: number;
  step?: number;
  error_kind?: string;
  max_turns?: number;
  name?: string;
  id?: string;
  arguments?: Record<string, unknown>;
  result?: unknown;
  duration_ms?: number;
  cwd?: string;
  subagent_id?: string;
  subagent_role?: string;
  parent_tool_call_id?: string | null;
  isolation?: string;
  background?: boolean;
  branch?: string | null;
  report?: SubagentReport | null;
  role?: string;
  task?: string;
  is_reasoning?: boolean;
  summary?: string;
  tokens?: number;
  cost?: number;
  changed_files?: string[];
  artefacts?: string[];
  text?: string;
  tool_call_id?: string;
  awaiting_input?: string;
  last_turn_status?: string;
  is_processing?: boolean;
  consumed_tokens?: number;
  consumed_cost_usd?: number;
  continuation_count?: number;
  max_continuations?: number;
  path?: string;
  diff_content?: string;
  additions?: number;
  deletions?: number;
  is_new_file?: boolean;
  question_id?: string;
  question_text?: string;
  options?: string[];
  is_multi_select?: boolean;
  default_recommended_option?: string | null;
  remember_options?: string[];
  tool?: string;
  diff?: string;
  repository?: string;
  action_id?: string;
  action_type?: string;
  command_or_path?: string;
  description?: string;
  risk_level?: string;
  tasks?: ChecklistTask[];
  suggestion?: string;
  session_id?: string;
  title?: string;
  message_id?: string;
  content?: string;
  author_user_id?: string | null;
  /** On a turn's "running" status: the agent (empty for a raw model) and model it runs with. */
  agent_id?: string;
  agent_name?: string;
  model?: string;
  wait_id?: string;
  wait_type?: string;
  target?: string;
  timeout_seconds?: number | null;
  /** Spend limits (`budget_warning`, `budget_blocked`). */
  limit_id?: string;
  subject?: string;
  period?: string;
  label?: string;
  spent?: number;
  amount?: number;
  resets_at?: number | null;
  /** The forge a `github_event` happened on. */
  forge?: string;
  [field: string]: unknown;
}

export function getDefaultWsBaseUrl(): string {
  if (typeof window !== "undefined") {
    const hostname = window.location.hostname;
    const isLocal = hostname === "localhost" || hostname === "127.0.0.1";
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";

    // If explicit custom NEXT_PUBLIC_WS_URL is provided, only honor it if it's not a baked localhost default on a remote domain
    const configuredWs = process.env.NEXT_PUBLIC_WS_URL;
    if (configuredWs) {
      const isConfiguredLocal =
        configuredWs.includes("localhost") || configuredWs.includes("127.0.0.1");
      if (!isConfiguredLocal || isLocal) {
        return configuredWs;
      }
    }

    // In local development and testing (e.g. Next.js on port 3000, FastAPI on 8000)
    if (isLocal && (window.location.port === "3000" || window.location.port === "3333")) {
      return `ws://${hostname}:8000`;
    }

    // In all deployed environments (Kubernetes, production, reverse proxy):
    // Use the current origin host (e.g. wss://majordome.int-tools.fifteen.eu)
    return `${protocol}//${window.location.host}`;
  }
  return "ws://127.0.0.1:8000";
}

let activeMissionWebSocket: MissionWebSocket | null = null;

/**
 * Who answers the turn still running when a tab connects. The live "running" status that names
 * them went out before this tab was here; the turn's prompt records them, the trace the model.
 */
function runningTurnBinding(frame: SyncFrame): TurnBinding | null {
  const prompt = [...(frame.session?.conversation_history ?? [])].reverse().find((m) => m.role === "user");
  if (prompt?.model) return { agentName: prompt.agent_name || "", model: prompt.model };
  const model = frame.running_turn?.model;
  return model ? { agentName: "", model } : null;
}

export function getActiveMissionWebSocket(): MissionWebSocket | null {
  return activeMissionWebSocket;
}

/** The live text kept for a subagent: its latest part, so a long child cannot grow the page without end. */
const SUBAGENT_THOUGHT_CHARS = 4000;

function subagentThought(log: FlightLogEntry[], subagentId: string): string {
  for (let i = log.length - 1; i >= 0; i--) {
    const subagent = log[i].subagent;
    if (subagent && subagent.subagentId === subagentId) return subagent.thought ?? "";
  }
  return "";
}

/** The Stop notice for the subagents it left running. A Stop reaches the server over the socket
 *  and over HTTP, so the same list arrives twice: it is said once. */
function noticeLeftRunning(raw: { subagent_id?: unknown; role?: unknown }[], id: string, timestamp: string): void {
  const subagents = raw.map((s) => ({ subagentId: String(s.subagent_id ?? ""), role: String(s.role ?? "specialist") }));
  if (!subagents.length) return;
  const store = useMissionStore.getState();
  const last = [...store.flightLog].reverse().find((e) => e.role === "USER" || e.notice?.kind === "background_subagents");
  if (last?.notice?.kind === "background_subagents" && subagentNames(last.notice.subagents) === subagentNames(subagents)) return;
  store.appendFlightLog(noticeEntry(id, { kind: "background_subagents", subagents }, timestamp));
}

/** The server's outcome (`completed`, `partial`, `blocked`, `failed`, `cancelled`) as the cockpit shows it. */
function subagentStatus(status: unknown): string {
  if (status === "failed" || status === "error") return "error";
  if (status === "partial" || status === "cancelled" || status === "blocked") return status;
  return "completed";
}

/** A subagent's own step, as its card lists it. */
function subagentStep(payload: EventPayload, settled: boolean): SubagentStep {
  const result = payload.result;
  return {
    id: String(payload.id ?? ""),
    name: payload.name || "tool",
    arguments: payload.arguments,
    status: !settled ? "pending" : payload.status === "error" ? "error" : "success",
    ...(settled
      ? {
          result: typeof result === "string" ? result : JSON.stringify(result, null, 2),
          duration_ms: payload.duration_ms,
          cwd: payload.cwd,
        }
      : {}),
  };
}

export class MissionWebSocket {
  private ws: WebSocket | null = null;
  private url: string;
  private sessionId: string;
  private token: string;
  private reconnectAttempts = 0;
  /** Streamed text received since the last frame, in arrival order (see `bufferDelta`). */
  private pendingDeltas: Array<{ kind: "token" | "reasoning_token"; text: string; time: string }> = [];
  private deltaFrame: number | null = null;
  private reconnectTimer: NodeJS.Timeout | null = null;
  /** Removes the page listeners that reconnect at once when the tab or network comes back. */
  private detachWakeListeners: (() => void) | null = null;
  private isExplicitlyClosed = false;
  // The typed refusal (`budget_blocked`, `agent_access_denied`) the turn's `error` follows.
  private pendingRefusal: Pick<TurnErrorInfo, "limit" | "agent"> | null = null;
  /** Cursor this connection asked the server to replay from, if any. */
  private resumeRequestedSeq: number | null = null;
  /** True between noticing a missing sequence number and the replay that fills it. */
  private isFillingGap = false;
  /** This connection's snapshot came with a turn still running. */
  private syncedRunningTurn = false;
  private readonly unackedTurns = new UnackedTurns();
  /** The approval card last answered, put back if the server says the answer reached no turn. */
  private answeredApproval: ReturnType<typeof useMissionStore.getState>["activeApproval"] = null;
  /** True while the transcript is being rebuilt from the session snapshot. */
  private isResyncingFromSnapshot = false;
  /** Streamed text up to this sequence is in the running turn's snapshot (see `planSync`). */
  private textCoveredThrough: number | null = null;

  constructor(sessionId: string, baseUrl?: string, token?: string) {
    this.sessionId = sessionId;
    this.token = token || "";
    const base = baseUrl || getDefaultWsBaseUrl();
    const tokenQuery = token ? `&token=${encodeURIComponent(token)}` : "";
    this.url = `${base}/v1/sessions/${sessionId}/ws?session_id=${sessionId}${tokenQuery}`;
    // eslint-disable-next-line @typescript-eslint/no-this-alias
    activeMissionWebSocket = this;
  }

  public getSessionId(): string {
    return this.sessionId;
  }

  public getToken(): string {
    return this.token;
  }

  public isConnectedOrConnecting(): boolean {
    return !!this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING);
  }

  public connect(): void {
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.isExplicitlyClosed = false;
    this.attachWakeListeners();

    try {
      this.ws = new WebSocket(this.url);

      this.ws.onopen = () => {
        useMissionStore.getState().setConnected(true);
        this.reconnectAttempts = 0;
        this.isFillingGap = false;
        this.syncedRunningTurn = false;
        this.requestMissedEvents();
        if (this.ws) this.unackedTurns.resend(this.ws);
      };

      this.ws.onclose = (event: CloseEvent) => {
        useMissionStore.getState().setConnected(false);
        if (event.code === 1008 || event.reason === "Session not found") {
          this.isExplicitlyClosed = true;
          return;
        }
        if (!this.isExplicitlyClosed) {
          this.scheduleReconnect();
        }
      };

      this.ws.onerror = () => {
        useMissionStore.getState().setConnected(false);
      };

      this.ws.onmessage = (event) => {
        this.handleMessage(event.data);
      };
    } catch {
      if (!this.isExplicitlyClosed) {
        this.scheduleReconnect();
      }
    }
  }

  /**
   * Retries without a limit: a turn can run for half an hour, and a live view that gave up
   * after a short outage would stop updating without saying so. Exponential backoff capped at
   * 30 s, with jitter so a server restart is not met by every client at the same instant.
   */
  private scheduleReconnect(): void {
    if (this.isExplicitlyClosed || this.reconnectTimer) return;
    this.reconnectAttempts++;
    const ceiling = Math.min(1000 * Math.pow(2, this.reconnectAttempts), 30000);
    const delay = ceiling / 2 + Math.random() * (ceiling / 2);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }

  /** Reconnect now (resuming from the last applied sequence) instead of waiting out the backoff. */
  private reconnectNow(): void {
    if (this.isExplicitlyClosed || this.isConnectedOrConnecting()) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.reconnectAttempts = 0;
    this.connect();
  }

  /** Drops the connection and opens a new one, which starts from a fresh snapshot. */
  private reopen(): void {
    const socket = this.ws;
    if (socket) {
      socket.onopen = socket.onclose = socket.onerror = socket.onmessage = null;
      socket.close();
      this.ws = null;
    }
    this.connect();
  }

  private attachWakeListeners(): void {
    if (this.detachWakeListeners || typeof window === "undefined") return;
    const wake = () => this.reconnectNow();
    window.addEventListener("online", wake);
    window.addEventListener("focus", wake);
    document.addEventListener("visibilitychange", wake);
    this.detachWakeListeners = () => {
      window.removeEventListener("online", wake);
      window.removeEventListener("focus", wake);
      document.removeEventListener("visibilitychange", wake);
    };
  }

  private handleMessage(dataStr: string): void {
    let data: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(dataStr);
      if (typeof parsed !== "object" || parsed === null) return;
      data = parsed as Record<string, unknown>;
    } catch {
      // Discard invalid frames
      return;
    }

    if (data.type === "sync") {
      this.handleSyncFrame(data as unknown as SyncFrame);
      return;
    }
    if (data.type === "replay") {
      this.handleReplayFrame(data as unknown as ReplayFrame);
      return;
    }
    if (data.type === "pong") return;
    if (data.type === "ack") {
      this.unackedTurns.taken(String(data.message_id ?? ""));
      return;
    }
    if (data.type === "error") {
      this.handleRefusal(data as unknown as RefusalFrame);
      return;
    }

    const seq = typeof data.seq === "number" ? data.seq : null;
    // Frames published while the snapshot refetch is in flight are superseded by that
    // snapshot, and a frame whose seq we already applied is a replay overlap or a
    // redelivery of the same event.
    // While a gap is being filled, what arrives is in the replay that was asked for.
    if (this.isResyncingFromSnapshot || (this.isFillingGap && seq !== null)) return;
    if (seq !== null && isAlreadyApplied(this.sessionId, seq)) return;
    // Published before the running turn's snapshot was taken (on another replica, it may still
    // be on its way): that snapshot already shows it, and everything published before it.
    if (isCoveredText({ event_type: String(data.event_type || ""), seq: seq ?? undefined }, this.textCoveredThrough)) {
      if (seq !== null) advanceCursor(this.sessionId, seq);
      return;
    }
    // Sequence numbers are contiguous: a jump means events were lost on the way. Applying this
    // one would move the cursor past them for good.
    const cursor = readCursor(this.sessionId);
    if (seq !== null && cursor !== null && seq > cursor + 1) {
      this.isFillingGap = true;
      this.requestMissedEvents();
      return;
    }

    const timestampMs = typeof data.timestamp_ms === "number" ? data.timestamp_ms : undefined;
    this.applyEvent(
      String(data.event_type || ""),
      (data.payload || {}) as EventPayload,
      String(data.session_id || ""),
      timestampMs,
      seq ?? undefined
    );
    if (seq !== null) advanceCursor(this.sessionId, seq);
  }

  /**
   * Asks for the events published while this tab was away. Sent on every open: the
   * server answers with a `replay` control frame, which is what turns a reconnect
   * into a lossless resume instead of a restart from "now".
   */
  private requestMissedEvents(): void {
    const socket = this.ws;
    if (!socket || socket.readyState !== WebSocket.OPEN) return;
    const cursor = readCursor(this.sessionId);
    this.resumeRequestedSeq = cursor;
    if (cursor === null) return;
    try {
      socket.send(JSON.stringify({ type: "resume", last_seq: cursor }));
    } catch (err) {
      console.warn("[MissionWebSocket] Failed to request missed events:", err);
    }
  }

  /** The server did not act on something this tab sent: say so, and take back what assumed it had. */
  private handleRefusal(frame: RefusalFrame): void {
    const store = useMissionStore.getState();
    this.unackedTurns.taken(frame.message_id);
    if (frame.code === "approval_unanswered" && frame.retry && this.answeredApproval?.action_id === frame.action_id) {
      store.setActiveApproval(this.answeredApproval);
    }
    if (frame.code === "not_handled" && frame.frame === "resume" && this.isFillingGap) {
      // No replay will come for the missed events: a new connection starts from a snapshot.
      this.reopen();
      return;
    }
    // Other background traffic (a resume, terminal keystrokes) is retried by itself.
    if (frame.code === "not_handled" && !NOTICED_FRAMES.has(frame.frame ?? "")) return;
    const text = frame.detail || "The server did not act on that request.";
    const notice =
      frame.frame === "turn" ? { kind: "send_failed" as const, message: text } : { kind: "alert" as const, text };
    this.addNotice(notice);
  }

  private addNotice(notice: Parameters<typeof noticeEntry>[1]): void {
    const store = useMissionStore.getState();
    const entry = noticeEntry(`refusal-${Date.now()}-${store.flightLog.length}`, notice, new Date().toLocaleTimeString());
    if (store.flightLog[store.flightLog.length - 1]?.content !== entry.content) store.appendFlightLog(entry);
  }

  /**
   * Adopts the handshake snapshot. `sync.session` is the full session record, so when
   * this connection did not ask for a replay it is the cockpit's baseline and the
   * server's mark can be trusted. While a resume is in flight the gap must stay
   * unclaimed until the replayed events have been applied.
   */
  private handleSyncFrame(frame: SyncFrame): void {
    // Only the socket of the conversation on screen applies its snapshot. The store may still hold
    // the conversation open before (a switch) or none at all: the socket's session is the one asked
    // for, and its snapshot is the only record that comes with the running turn.
    if (activeMissionWebSocket !== this) return;
    this.flushDeltas();
    const store = useMissionStore.getState();
    if (frame.session && frame.session.session_id === this.sessionId) {
      store.setSession(frame.session);
    }
    if (frame.running_turn && frame.running_turn.status === "running") {
      store.setIsExecuting(true);
      const binding = runningTurnBinding(frame);
      if (binding) store.setTurnBinding(binding);
      const startedAt = frame.running_turn.started_at;
      if (typeof startedAt === "number") {
        store.noteTurnProgress({ startedAt: startedAt * 1000, lastActivityAt: Date.now() });
      }
    }
    this.syncedRunningTurn = Boolean(frame.running_turn);
    this.applySyncPlan(planSync(frame));
    // A turn paused on a person before this tab connected: show the card it is waiting on.
    if (frame.pending_approval) {
      this.applyEvent("approval_required", frame.pending_approval, this.sessionId);
    }
    if (frame.pending_decision) {
      this.applyEvent("decision_required", frame.pending_decision, this.sessionId);
    }
    void this.loadPendingMessages();
    if (frame.running_turn?.status !== "running") void this.loadLeftRunning();
  }

  /** The background subagents that outlived their turn: the Stop notice is not replayed, so a
   *  reload asks the server, which keeps their list and "Cancel all" within reach. */
  private async loadLeftRunning(): Promise<void> {
    const sessionId = this.sessionId;
    const headers: Record<string, string> = {};
    if (this.token) headers["Authorization"] = `Bearer ${this.token}`;
    try {
      const res = await fetch(`/v1/sessions/${sessionId}/background-subagents`, { headers });
      if (!res.ok) return;
      const runs: { subagent_id: string; role: string }[] = await res.json();
      if (useMissionStore.getState().session?.session_id !== sessionId) return;
      noticeLeftRunning(runs, `left-${sessionId}-${Date.now()}`, formatEventTime());
    } catch {
      // Asked again by the next sync.
    }
  }

  /** The messages no turn has taken yet: kept by the server, so a reload still shows them. */
  private async loadPendingMessages(): Promise<void> {
    const sessionId = this.sessionId;
    const headers: Record<string, string> = {};
    if (this.token) headers["Authorization"] = `Bearer ${this.token}`;
    try {
      const res = await fetch(`/v1/sessions/${sessionId}/queued-messages`, { headers });
      if (!res.ok) return;
      const pending: { message_id: string; delivery: string; content: string; reason?: string | null }[] = await res.json();
      const store = useMissionStore.getState();
      if (store.session?.session_id !== sessionId) return;
      const held = pending.map((m) => ({
        messageId: m.message_id,
        content: m.content,
        delivery: m.delivery === "queue" ? ("queue" as const) : ("steer" as const),
        reason: m.reason ?? undefined,
      }));
      // A message sent from this tab while the list was in flight is not in it yet: keep it.
      const heldIds = new Set(held.map((m) => m.messageId));
      store.setPendingMessages([...held, ...store.pendingMessages.filter((m) => !heldIds.has(m.messageId))]);
    } catch {
      // Pending messages are shown again by the next sync; nothing else depends on them.
    }
  }

  /**
   * Folds in what the snapshot record cannot hold yet, so a tab that connects while a turn
   * runs (or as it ends) still shows the answer. Tokens of an already stored answer are
   * ignored by the store, so overlap with the record is harmless.
   */
  private applySyncPlan(plan: SyncPlan): void {
    this.textCoveredThrough = plan.textCoveredThrough;
    if (plan.rewindCursorTo !== null) rewindCursor(this.sessionId, plan.rewindCursorTo);
    if (plan.runningTurn && Array.isArray(plan.runningTurn.steps)) {
      const store = useMissionStore.getState();
      const existingToolIds = new Set(
        store.flightLog.map((l) => l.toolCall?.id).filter(Boolean)
      );
      for (const step of plan.runningTurn.steps) {
        if (step.id && existingToolIds.has(step.id)) continue;
        const stepTs = formatEventTime(
          step.created_at ?? (plan.runningTurn.started_at ? plan.runningTurn.started_at * 1000 : null)
        );
        if (step.reasoning) {
          store.appendFlightLog({
            id: step.id ? `thought-${step.id}` : `thought-${Date.now()}-${Math.random()}`,
            role: "AGENT",
            content: "",
            reasoning: step.reasoning,
            timestamp: stepTs,
            isPersisted: true,
          });
        }
        if (step.preface) {
          store.appendFlightLog({
            id: step.id ? `preface-${step.id}` : `preface-${Date.now()}-${Math.random()}`,
            role: "AGENT",
            content: step.preface,
            timestamp: stepTs,
            isPersisted: true,
          });
        }
        store.appendFlightLog({
          id: step.id ? `tool-${step.id}` : `tool-${Date.now()}-${Math.random()}`,
          role: "CODER",
          content: `Executing tool: ${step.name}`,
          timestamp: stepTs,
          toolCall: {
            id: step.id,
            name: step.name,
            arguments: step.arguments,
            status: step.status === "error" ? "error" : "success",
            result: typeof step.result === "string" ? step.result : JSON.stringify(step.result, null, 2),
            duration_ms: step.duration_ms,
            created_at: step.created_at,
            cwd: step.cwd,
          },
        });
      }
      if (plan.runningTurn.current_reasoning) {
        store.appendReasoning(plan.runningTurn.current_reasoning);
        store.setIsReasoningActive(true);
      }
      if (plan.runningTurn.current_text) store.updateLastAgentLog(plan.runningTurn.current_text);
    }
    for (const event of selectUnseenEvents(plan.events, readCursor(this.sessionId))) {
      this.applyEvent(
        event.event_type,
        event.payload || {},
        event.session_id || this.sessionId,
        event.timestamp_ms,
        typeof event.seq === "number" ? event.seq : undefined
      );
      if (typeof event.seq === "number") advanceCursor(this.sessionId, event.seq);
    }
    // The catch-up is applied as a whole, not a frame later.
    this.flushDeltas();
    if (plan.continueFrom !== null) adoptCursor(this.sessionId, plan.continueFrom);
  }

  /** Applies a `replay` frame's events in order, exactly once, then resumes live delivery. */
  private handleReplayFrame(frame: ReplayFrame): void {
    const fillingGap = this.isFillingGap;
    this.isFillingGap = false;
    if (frame.continuous === false) {
      if (fillingGap) {
        this.reopen();
      } else if (this.syncedRunningTurn) {
        // This connection's snapshot is newer than what the server can replay, and the session
        // record does not hold the running turn: rebuilding from it would blank the turn.
        if (typeof frame.last_seq === "number") adoptCursor(this.sessionId, frame.last_seq);
      } else {
        void this.resyncFromSnapshot(frame.last_seq ?? null);
      }
      return;
    }
    const events = Array.isArray(frame.events) ? frame.events : [];
    for (const event of selectUnseenEvents(events, readCursor(this.sessionId))) {
      if (isCoveredText(event, this.textCoveredThrough)) continue;
      this.applyEvent(
        event.event_type,
        event.payload || {},
        event.session_id || this.sessionId,
        event.timestamp_ms,
        typeof event.seq === "number" ? event.seq : undefined
      );
      if (typeof event.seq === "number") advanceCursor(this.sessionId, event.seq);
    }
    // Everything through `last_seq` is now accounted for, so a gap is never asked for twice.
    if (fillingGap && typeof frame.last_seq === "number") advanceCursor(this.sessionId, frame.last_seq);
  }

  /**
   * Rebuilds the transcript for a discontinuous replay.
   *
   * `continuous: false` means the server can no longer prove that the suffix it holds
   * is complete (its buffer wrapped, or our cursor is ahead of a restarted bus), so the
   * partial events are discarded and the authoritative session snapshot replaces the
   * transcript. Live frames are ignored while this runs: they belong to the window the
   * snapshot is about to cover.
   */
  private async resyncFromSnapshot(replayLastSeq: number | null): Promise<void> {
    const store = useMissionStore.getState();
    store.setStreamContinuous(false);
    this.isResyncingFromSnapshot = true;
    try {
      const headers: Record<string, string> = {};
      if (this.token) headers["Authorization"] = `Bearer ${this.token}`;
      const res = await fetch(`/v1/sessions/${this.sessionId}?tail=50`, {
        headers,
        signal: AbortSignal.timeout(8000),
      });
      if (!res.ok) return;
      const snapshot = (await res.json()) as SessionData | null;
      if (!snapshot || snapshot.session_id !== this.sessionId) return;
      store.setSession(snapshot);
      // The snapshot was read after the replay frame was built, so it covers every
      // sequence that frame accounted for.
      if (replayLastSeq !== null) adoptCursor(this.sessionId, replayLastSeq);
    } catch (err) {
      console.warn("[MissionWebSocket] Snapshot resync failed:", err);
    } finally {
      this.isResyncingFromSnapshot = false;
    }
  }

  private bufferDelta(kind: "token" | "reasoning_token", delta: string, time: string): void {
    const last = this.pendingDeltas[this.pendingDeltas.length - 1];
    if (last && last.kind === kind) last.text += delta;
    else this.pendingDeltas.push({ kind, text: delta, time });
    if (this.deltaFrame !== null) return;
    const schedule =
      typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn: () => void) => setTimeout(fn, 16);
    this.deltaFrame = schedule(() => {
      this.deltaFrame = null;
      this.flushDeltas();
    }) as unknown as number;
  }

  private flushDeltas(): void {
    if (this.pendingDeltas.length === 0) return;
    const pending = this.pendingDeltas;
    this.pendingDeltas = [];
    const store = useMissionStore.getState();
    for (const { kind, text, time } of pending) {
      if (kind === "token") {
        store.updateLastAgentLog(text, time);
      } else {
        store.appendReasoning(text, time);
        store.setIsReasoningActive(true);
      }
    }
    store.setIsExecuting(true);
  }

  /** Keeps the running turn's progress line current: when it began, its step, its tool, its last sign of life. */
  private trackTurnProgress(eventType: string, payload: EventPayload): void {
    const store = useMissionStore.getState();
    const progress = store.turnProgress;
    const now = Date.now();
    if (eventType === "status_changed") {
      const status = (payload.status || payload.state || "").toLowerCase();
      if (payload.final === true || ["completed", "error", "failed", "cancelled", "waiting"].includes(status)) {
        store.resetTurnProgress();
      } else if (status === "running" || status === "retrying") {
        store.noteTurnProgress({
          startedAt: progress.startedAt ?? now,
          step: typeof payload.step === "number" ? payload.step : progress.step,
          lastActivityAt: now,
        });
      }
      return;
    }
    if ((eventType === "tool_started" || eventType === "tool_completed") && payload.subagent_id) {
      // A subagent's step: the turn's own current tool is still the delegation.
      store.noteTurnProgress({ lastActivityAt: now });
    } else if (eventType === "tool_started") {
      store.noteTurnProgress({ currentTool: { name: payload.name || "tool", startedAt: now }, lastActivityAt: now });
    } else if (eventType === "tool_completed") {
      store.noteTurnProgress({ currentTool: null, lastActivityAt: now });
    } else if (progress.startedAt !== null && (progress.lastActivityAt === null || now - progress.lastActivityAt >= 1000)) {
      // Tokens arrive many times a second: a second's precision is all the line shows.
      store.noteTurnProgress({ lastActivityAt: now });
    }
  }

  private applyEvent(
    eventType: string,
    payload: EventPayload,
    frameSessionId: string,
    timestampMs?: number,
    seq?: number
  ): void {
    const store = useMissionStore.getState();
    const eventTime = formatEventTime(timestampMs);
    // Entries the conversation derives from an event are named by its sequence number, so a
    // replayed or re-synced event lands on the entry it made the first time.
    const eventKey = seq ?? Date.now();
    this.trackTurnProgress(eventType, payload);
    // Streamed text arrives many times a frame: it is applied once per frame. Anything else
    // applies what is waiting first, so the conversation keeps the order events came in.
    if (eventType === "token" || eventType === "reasoning_token") {
      this.bufferDelta(eventType, payload.delta || "", eventTime);
      return;
    }
    this.flushDeltas();

    switch (eventType) {
      case "status_changed": {
        const rawStatus = (payload.status || payload.state || "").toLowerCase();
        const message = payload.message || payload.error || rawStatus || "";
        store.setStatusMessage(message);

        if (typeof payload.context_tokens === "number" && typeof payload.context_limit === "number") {
          store.setContextUsage(payload.context_tokens, payload.context_limit, {
            modelLimit: typeof payload.context_model_limit === "number" ? payload.context_model_limit : undefined,
            targetTokens: typeof payload.context_target_tokens === "number" ? payload.context_target_tokens : undefined,
            source: typeof payload.context_source === "string" ? payload.context_source : undefined,
            tier2Tokens: typeof payload.context_tier2_tokens === "number" ? payload.context_tier2_tokens : undefined,
            tier3Tokens: typeof payload.context_tier3_tokens === "number" ? payload.context_tier3_tokens : undefined,
          });
        }

        if (payload.discard_partial || rawStatus === "retrying") {
          store.discardPartialTokens();
        }

        if (rawStatus === "running") {
          store.setIsExecuting(true);
          if (typeof payload.runtime === "string" && payload.runtime !== store.harnessStatus?.kind) {
            store.setHarnessStatus({ kind: payload.runtime, quota: null });
          }
          if (typeof payload.model === "string") {
            store.setTurnBinding({ agentName: payload.agent_name || "", model: payload.model });
          }
        } else if (rawStatus === "retrying" || rawStatus === "ready") {
          store.setIsExecuting(true);
        } else if (
          rawStatus === "completed" ||
          rawStatus === "error" ||
          rawStatus === "failed" ||
          rawStatus === "cancelled" ||
          rawStatus === "waiting" ||
          payload.final === true
        ) {
          store.setIsExecuting(false);
          store.setIsReasoningActive(false);
          // A turn that ended (answered, failed, cancelled, or waiting) waits for nobody any more, so a
          // question or approval card left on screen would answer nothing.
          store.setActiveDecision(null);
          store.setActiveApproval(null);

          if (Array.isArray(payload.background_subagents)) {
            noticeLeftRunning(payload.background_subagents, `left-${eventKey}`, eventTime);
          }

          if (rawStatus === "error" || rawStatus === "failed" || payload.error) {
            const errText = payload.error || payload.message || "Unknown execution error";
            store.appendTurnFailure(
              noticeEntry(`err-${eventKey}`, { kind: "turn_failed", message: String(errText) }, eventTime)
            );
          }

        }
        break;
      }

      case "post_failure_synthesis": {
        const turns = payload.turns_taken || payload.max_turns || 60;
        const reason = payload.reason || "Turn limit reached";
        store.setStatusMessage(`Writing the answer: ${reason}`);
        store.appendFlightLog(
          noticeEntry(`synthesis-${eventKey}`, { kind: "step_limit", steps: Number(turns), reason: String(reason) }, eventTime)
        );
        break;
      }

      case "sandbox_state": {
        if (payload.state === "failed") {
          const reason = payload.message || "The sandbox could not start.";
          store.setStatusMessage(reason);
          store.appendFlightLog(
            noticeEntry(`sandbox-${eventKey}`, { kind: "sandbox_failed", message: String(reason) }, eventTime)
          );
        } else if (payload.state) {
          store.applySessionUpdate(frameSessionId ?? "", {
            sandbox_status: payload.state,
          });
        }
        break;
      }

      case "github_event": {
        const target = payload.pr_number ? `${payload.repo}#${payload.pr_number}` : payload.repo;
        const headline = String(payload.summary || "").split("\n")[0];
        const line = String(payload.line || headline);
        // The conversation keeps what woke the agent: a page opened just then already shows it.
        if (payload.woke && store.flightLog.slice(-20).some((entry) => entry.role === "SYSTEM" && !entry.githubEvent && entry.content === line)) break;
        store.appendFlightLog({
          id: `github-${payload.at ?? Date.now()}-${payload.kind}`,
          role: "SYSTEM",
          content: line,
          timestamp: eventTime,
          githubEvent: {
            target: String(target),
            headline,
            outcome: String(payload.outcome || ""),
            url: String(payload.url || ""),
          },
        });
        break;
      }

      case "error": {
        const errText = payload.error || payload.message || "An error occurred";
        store.setStatusMessage(`Error: ${errText}`);
        store.setIsExecuting(false);
        store.setIsReasoningActive(false);
        const lastPrompt = [...store.flightLog].reverse().find((entry) => entry.role === "USER")?.content ?? null;
        const failed = { kind: "turn_failed", message: String(errText) } as const;
        store.appendTurnFailure({
          id: `err-${eventKey}`,
          role: "SYSTEM",
          content: noticeText(failed),
          timestamp: eventTime,
          notice: failed,
          turnError: {
            message: errText,
            kind: payload.error_kind || "internal",
            prompt: lastPrompt,
            resetsAt: typeof payload.resets_at === "number" ? payload.resets_at : null,
            ...(this.pendingRefusal ?? {}),
          },
        });
        this.pendingRefusal = null;
        break;
      }

      case "harness_status": {
        // An external harness reported what its plan has left, or its context use.
        const kind = String(payload.kind ?? "");
        if (payload.quota && typeof payload.quota === "object") {
          const previous = store.harnessStatus?.kind === kind ? store.harnessStatus.quota : null;
          const quota = payload.quota as HarnessQuota;
          store.setHarnessStatus({
            kind,
            quota: { ...(previous ?? {}), ...quota, windows: { ...(previous?.windows ?? {}), ...(quota.windows ?? {}) } },
          });
        }
        const context = payload.context as { total_tokens?: number; max_tokens?: number } | undefined;
        if (context && typeof context.total_tokens === "number" && typeof context.max_tokens === "number" && context.max_tokens > 0) {
          store.setContextUsage(context.total_tokens, context.max_tokens, { source: kind || "harness" });
        }
        break;
      }

      case "budget_blocked": {
        this.pendingRefusal = {
          limit: {
            limit_id: String(payload.limit_id ?? ""),
            subject: String(payload.subject ?? ""),
            period: String(payload.period ?? ""),
            spent: Number(payload.spent ?? 0),
            amount: Number(payload.amount ?? 0),
            resets_at: typeof payload.resets_at === "number" ? payload.resets_at : null,
          },
        };
        break;
      }

      case "agent_access_denied": {
        this.pendingRefusal = {
          agent: { id: String(payload.agent_id ?? ""), name: String(payload.agent_name ?? "") },
        };
        break;
      }

      case "instructions_cut": {
        const kb = (value: unknown) => `${Math.round(Number(value ?? 0) / 1024)} KB`;
        const text =
          `${String(payload.path ?? "The instructions file")} is ${kb(payload.bytes)}: ` +
          `the agent was given ${kb(payload.limit)} of it.`;
        store.appendFlightLog(noticeEntry(`instructions-${eventKey}`, { kind: "info", text }, eventTime));
        break;
      }

      case "checkpoint_failed": {
        const text =
          `No checkpoint could be saved of ${String(payload.path ?? "the workspace")}, so the changes ` +
          `that follow cannot be undone from here: ${String(payload.reason ?? "unknown reason")}`;
        store.appendFlightLog(noticeEntry(`checkpoint-${eventKey}`, { kind: "info", text }, eventTime));
        break;
      }

      case "budget_warning": {
        const spent = Number(payload.spent ?? 0);
        const amount = Number(payload.amount ?? 0);
        store.appendFlightLog(
          noticeEntry(
            `budget-${eventKey}`,
            { kind: "spend_warning", label: String(payload.label ?? "Spend limit"), spent, amount },
            eventTime
          )
        );
        break;
      }

      case "tool_started": {
        if (payload.subagent_id) {
          store.upsertSubagentStep(payload.subagent_id, subagentStep(payload, false));
          break;
        }
        const toolName = payload.name || "";
        const toolId = payload.id;
        const toolCreatedAt =
          typeof payload.created_at === "number"
            ? payload.created_at
            : timestampMs
              ? (timestampMs < 1e11 ? timestampMs : Math.floor(timestampMs / 1000))
              : undefined;
        store.appendFlightLog({
          id: toolId ? `tool-${toolId}` : `tool-${eventKey}`,
          role: "CODER",
          content: `Executing tool: ${toolName}`,
          timestamp: eventTime,
          toolCall: {
            id: toolId,
            name: toolName,
            arguments: payload.arguments,
            status: "pending",
            created_at: toolCreatedAt,
          },
        });
        break;
      }

      case "tool_completed": {
        if (payload.subagent_id) {
          store.upsertSubagentStep(payload.subagent_id, subagentStep(payload, true));
          break;
        }
        const toolName = payload.name || "";
        const toolId = payload.id;
        const toolCreatedAt =
          typeof payload.created_at === "number"
            ? payload.created_at
            : timestampMs
              ? (timestampMs < 1e11 ? timestampMs : Math.floor(timestampMs / 1000))
              : undefined;
        if (toolId) store.clearToolOutput(toolId);
        store.updateToolCall(toolId || toolName || "", {
          id: toolId,
          status: payload.status === "error" ? "error" : "success",
          result: typeof payload.result === "string" ? payload.result : JSON.stringify(payload.result, null, 2),
          duration_ms: payload.duration_ms,
          arguments: payload.arguments,
          created_at: toolCreatedAt,
          cwd: payload.cwd,
        });
        break;
      }

      case "subagent_started": {
        const subagentId = payload.subagent_id || `subagent-${eventKey}`;
        const role = payload.role || "specialist";
        const task = payload.task || "";
        store.appendFlightLog({
          id: `subagent-${subagentId}`,
          role: "CODER",
          content: `Delegating to subagent [${role}]: ${task}`,
          timestamp: eventTime,
          subagent: {
            subagentId,
            role,
            task,
            status: "running",
            model: payload.model,
            isolation: payload.isolation,
            background: payload.background,
            parentToolCallId: payload.parent_tool_call_id ?? null,
            steps: [],
          },
        });
        break;
      }

      case "subagent_progress": {
        // SubagentProgressPayload: {subagent_id, delta, is_reasoning}, one piece of the child's text.
        const subagentId = payload.subagent_id;
        if (subagentId && typeof payload.delta === "string" && payload.delta) {
          const current = subagentThought(store.flightLog, subagentId);
          store.updateSubagent(subagentId, { thought: (current + payload.delta).slice(-SUBAGENT_THOUGHT_CHARS) });
        }
        break;
      }

      case "subagent_completed": {
        const subagentId = payload.subagent_id;
        if (subagentId) {
          store.updateSubagent(subagentId, {
            status: subagentStatus(payload.status),
            summary: payload.summary,
            duration_ms: payload.duration_ms,
            tokens: payload.tokens,
            cost: payload.cost,
            changed_files: payload.changed_files,
            artefacts: payload.artefacts,
            model: payload.model,
            branch: payload.branch ?? null,
            report: payload.report ?? null,
          });
        }
        break;
      }

      case "log_chunk":
        store.appendTerminalLog(payload.text || "");
        if (typeof payload.tool_call_id === "string" && payload.tool_call_id) {
          store.appendToolOutput(payload.tool_call_id, payload.text || "");
        }
        break;

      case "file_diff": {
        const diffItem: FileDiffItem = {
          path: payload.path || "",
          diff_content: payload.diff_content || "",
          additions: payload.additions || 0,
          deletions: payload.deletions || 0,
          is_new_file: payload.is_new_file || false,
        };
        store.addFileDiff(diffItem);
        store.autoOpenInspector("changes");
        break;
      }

      case "decision_required": {
        const question: DecisionQuestion = {
          question_id: payload.question_id || "",
          question_text: payload.question_text || "",
          options: payload.options || [],
          is_multi_select: payload.is_multi_select || false,
          default_recommended_option: payload.default_recommended_option,
          answerer_user_id: typeof payload.answerer_user_id === "string" ? payload.answerer_user_id : undefined,
          subagent_role: payload.subagent_role,
        };
        store.setActiveDecision(question);
        break;
      }

      case "decision_submitted":
        store.setActiveDecision(null);
        store.setActiveApproval(null);
        break;

      case "approval_required": {
        const remember = Array.isArray(payload.remember_options)
          ? payload.remember_options.filter((o): o is ApprovalRememberScope => o === "session" || o === "repository")
          : [];
        store.setActiveApproval({
          action_id: payload.action_id || "",
          action_type: payload.action_type || "action",
          description: payload.command_or_path || payload.description || "",
          risk_level: payload.risk_level || "medium",
          tool: typeof payload.tool === "string" ? payload.tool : undefined,
          arguments: payload.arguments,
          diff: typeof payload.diff === "string" ? payload.diff : undefined,
          repository: typeof payload.repository === "string" ? payload.repository : undefined,
          remember_options: remember,
          approver_user_id: typeof payload.approver_user_id === "string" ? payload.approver_user_id : undefined,
          subagent_role: payload.subagent_role,
        });
        break;
      }

      case "plan_updated":
        store.setChecklist(Array.isArray(payload.tasks) ? payload.tasks : []);
        break;

      case "artifact_created":
      case "artifact_updated": {
        const art = payload as unknown as ArtifactItem;
        if (art && art.id) {
          store.upsertArtifact(art);
          // The call that saved it is the conversation's card; one saved by no call shown here
          // (a subagent's) gets a card of its own.
          const shownByCall = store.flightLog.some((entry) => isArtifactCall(entry.toolCall) && entry.toolCall.status === "pending");
          if (!shownByCall) {
            store.appendFlightLog({
              id: `artifact-${art.id}-${art.version || eventKey}`,
              role: "SYSTEM",
              content: `Artifact: ${art.title} (${art.filename})`,
              timestamp: eventTime,
              artifact: art,
            });
          }
        }
        break;
      }

      case "context_compacted": {
        const count = payload.compacted_messages_count ?? 0;
        const tokensBefore = payload.tokens_before ?? 0;
        const tokensAfter = payload.tokens_after ?? 0;
        const summary = typeof payload.summary === "string" ? payload.summary : "Working context compacted";
        store.appendFlightLog(
          noticeEntry(
            `compacted-${eventKey}`,
            {
              kind: "compaction",
              compactedMessages: Number(count),
              tokensBefore: Number(tokensBefore),
              tokensAfter: Number(tokensAfter),
              summary,
              rebuilt: payload.summary_status === "digest",
            },
            eventTime
          )
        );
        break;
      }

      case "continuation_scheduled": {
        const turnIdx = payload.continuation_index ?? 1;
        const maxTurns = payload.max_continuations ?? 10;
        const reason = payload.reason || "Turn step limit reached with unfinished tasks";
        store.appendFlightLog(
          noticeEntry(
            `continuation-${eventKey}`,
            { kind: "continuation", index: Number(turnIdx), max: Number(maxTurns), reason: String(reason) },
            eventTime
          )
        );
        break;
      }

      case "process_started":
        store.bumpProcesses();
        store.adjustRunningProcesses(1);
        store.autoOpenInspector("processes");
        break;

      case "process_exited":
        store.bumpProcesses();
        store.adjustRunningProcesses(-1);
        break;

      case "goal_updated": {
        // Shown as a chip in the header: a budget readout, not something to scroll past.
        store.setGoal({
          status: payload.status || "active",
          consumedTokens: typeof payload.consumed_tokens === "number" ? payload.consumed_tokens : 0,
          consumedCostUsd: typeof payload.consumed_cost_usd === "number" ? payload.consumed_cost_usd : 0,
          continuationCount: typeof payload.continuation_count === "number" ? payload.continuation_count : 0,
          maxContinuations: typeof payload.max_continuations === "number" ? payload.max_continuations : 0,
        });
        break;
      }

      case "wait_started": {
        const waitId = typeof payload.wait_id === "string" ? payload.wait_id : `wait-${eventKey}`;
        const waitType = typeof payload.wait_type === "string" ? payload.wait_type : "time";
        const target = typeof payload.target === "string" ? payload.target : "";
        const timeoutSeconds = typeof payload.timeout_seconds === "number" ? payload.timeout_seconds : null;
        const reason = payload.reason || target || "Waiting for external event";
        store.startWait(
          {
            waitId,
            waitType,
            target,
            sha: typeof payload.sha === "string" ? payload.sha : undefined,
            timeoutSeconds,
            status: "waiting",
          },
          { id: `wait-${eventKey}`, content: `Waiting for condition: ${reason}`, timestamp: eventTime },
        );
        break;
      }

      case "wait_completed": {
        const summary = payload.summary || "External condition satisfied";
        const waitId = typeof payload.wait_id === "string" ? payload.wait_id : "";
        const settled = {
          status: typeof payload.status === "string" ? payload.status : "completed",
          summary,
        };
        // The wait's own card settles in place; a completion whose start this tab never saw
        // (a snapshot began after it) gets a card of its own.
        if (waitId && useMissionStore.getState().updateWait(waitId, settled)) break;
        store.appendFlightLog({
          id: `wait-done-${eventKey}`,
          role: "SYSTEM",
          content: `Wait completed: ${summary}`,
          timestamp: eventTime,
          wait: {
            waitId: waitId || `wait-done-${eventKey}`,
            waitType: typeof payload.wait_type === "string" ? payload.wait_type : "time",
            target: typeof payload.target === "string" ? payload.target : "",
            timeoutSeconds: null,
            ...settled,
          },
        });
        break;
      }

      case "followup_suggestion": {
        const suggestion = typeof payload.suggestion === "string" ? payload.suggestion.trim() : null;
        store.setSuggestedFollowup(suggestion || null);
        break;
      }

      case "session_updated": {
        const targetSessionId = payload.session_id || frameSessionId;
        if (targetSessionId) store.applySessionUpdate(targetSessionId, sessionUpdateFrom(payload));
        break;
      }

      case "message_pending": {
        this.unackedTurns.taken(payload.message_id);
        if (typeof payload.message_id === "string" && typeof payload.content === "string") {
          store.addPendingMessage({
            messageId: payload.message_id,
            content: payload.content,
            delivery: payload.delivery === "queue" ? "queue" : "steer",
            reason: typeof payload.reason === "string" ? payload.reason : undefined,
          });
        }
        break;
      }

      case "message_cancelled": {
        if (typeof payload.message_id === "string") store.removePendingMessage(payload.message_id);
        break;
      }

      case "user_message": {
        this.unackedTurns.taken(payload.message_id);
        const content = payload.content;
        // Taken by a turn: it leaves the pending list and enters the conversation here.
        if (typeof payload.message_id === "string") store.removePendingMessage(payload.message_id);
        if (typeof content === "string" && content.trim()) {
          store.ingestUserMessage({
            messageId: typeof payload.message_id === "string" ? payload.message_id : null,
            content,
            authorUserId: typeof payload.author_user_id === "string" ? payload.author_user_id : null,
            timestamp: eventTime,
            turn: typeof payload.turn_index === "number" ? payload.turn_index : null,
          });
        }
        break;
      }

      default:
        break;
    }
  }

  /** Withdraw a message sent during a turn that no turn has taken yet. */
  public cancelPendingMessage(messageId: string): void {
    useMissionStore.getState().removePendingMessage(messageId);
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ type: "cancel_message", message_id: messageId }));
      return;
    }
    const headers: Record<string, string> = {};
    if (this.token) headers["Authorization"] = `Bearer ${this.token}`;
    void fetch(`/v1/sessions/${this.sessionId}/queued-messages/${encodeURIComponent(messageId)}`, {
      method: "DELETE",
      headers,
    });
  }

  public async sendTurn(
    content: string,
    model?: string,
    messageId?: string,
    attachmentIds?: string[],
    delivery: "steer" | "queue" = "steer",
    reasoningEffort?: string
  ): Promise<void> {
    const store = useMissionStore.getState();
    store.setIsExecuting(true);
    const ids = attachmentIds && attachmentIds.length > 0 ? attachmentIds : undefined;
    // The turn names its own agent (or a raw model): the selection it was sent with answers,
    // even if the session's stored selection is updated a moment later.
    const choice =
      store.inferenceMode === "direct"
        ? { mode: "direct" as const }
        : { mode: "agent" as const, agent_id: store.activeAgent?.id };

    // If WebSocket is currently connecting, await briefly for handshake before falling back
    if (this.ws && this.ws.readyState === WebSocket.CONNECTING) {
      await new Promise<void>((resolve) => {
        const timeout = setTimeout(resolve, 2000);
        const check = () => {
          if (!this.ws || this.ws.readyState !== WebSocket.CONNECTING) {
            clearTimeout(timeout);
            resolve();
          } else {
            setTimeout(check, 50);
          }
        };
        check();
      });
    }

    // If WebSocket is open and ready, transmit through WebSocket frame
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        const turn = JSON.stringify({
          type: "turn",
          content,
          model,
          message_id: messageId,
          attachment_ids: ids,
          delivery,
          reasoning_effort: reasoningEffort,
          ...choice,
        });
        this.unackedTurns.remember(messageId, turn);
        this.ws.send(turn);
        return;
      } catch (err) {
        console.warn("[MissionWebSocket] Failed to send via socket, falling back to HTTP:", err);
      }
    }

    // HTTP fallback / universal guarantee: dispatch turn via /v1/sessions/:id/turns
    try {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (this.token) {
        headers["Authorization"] = `Bearer ${this.token}`;
      }
      const res = await fetch(`/v1/sessions/${this.sessionId}/turns`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          prompt: content,
          model,
          message_id: messageId,
          attachment_ids: ids,
          delivery,
          reasoning_effort: reasoningEffort,
          ...choice,
        }),
      });
      if (!res.ok) {
        const errorText = await res.text();
        throw new Error(`HTTP ${res.status}: ${errorText || res.statusText}`);
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      store.setIsExecuting(false);
      store.setIsReasoningActive(false);
      store.setStatusMessage(`Failed to dispatch message: ${msg}`);
      store.appendFlightLog(
        noticeEntry(`err-send-${Date.now()}`, { kind: "send_failed", message: msg }, new Date().toLocaleTimeString())
      );
    }
  }

  public async cancelTurn(): Promise<void> {
    this.unackedTurns.clear();
    const store = useMissionStore.getState();
    store.setIsExecuting(false);
    store.setIsReasoningActive(false);
    store.setStatusMessage("Turn stopped.");
    store.appendFlightLog(noticeEntry(`cancel-${Date.now()}`, { kind: "turn_stopped" }, new Date().toLocaleTimeString()));

    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        this.ws.send(JSON.stringify({ type: "cancel" }));
      } catch (err) {
        console.warn("[MissionWebSocket] Failed to send cancel via socket:", err);
      }
    }

    try {
      const headers: Record<string, string> = {};
      if (this.token) {
        headers["Authorization"] = `Bearer ${this.token}`;
      }
      await fetch(`/v1/sessions/${this.sessionId}/turns`, {
        method: "DELETE",
        headers,
      });
    } catch (err) {
      console.warn("[MissionWebSocket] Failed to cancel turn via HTTP DELETE:", err);
    }
  }

  public answerQuestion(questionId: string, selectedOptions: string[], customText?: string): boolean {
    return this.sendAnswer({
      type: "answer_question",
      question_id: questionId,
      selected_options: selectedOptions,
      custom_text: customText,
    });
  }

  /** Answer an approval; ``remember`` saves a "yes" for the session or the repository. */
  public submitApproval(actionId: string, approved: boolean, remember?: ApprovalRememberScope): boolean {
    this.answeredApproval = useMissionStore.getState().activeApproval;
    return this.sendAnswer({
      type: "approval",
      action_id: actionId,
      approved,
      ...(approved && remember ? { remember } : {}),
    });
  }

  /** False, and said in the conversation, when there is no connection to send the answer on. */
  private sendAnswer(frame: Record<string, unknown>): boolean {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(frame));
      return true;
    }
    this.addNotice({ kind: "alert", text: "Not connected: your answer was not sent. Try again in a moment." });
    return false;
  }

  public sendTerminalInput(data: string): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(
        JSON.stringify({
          type: "terminal_input",
          data,
        })
      );
    }
  }

  public disconnect(): void {
    this.isExplicitlyClosed = true;
    this.flushDeltas();
    this.detachWakeListeners?.();
    this.detachWakeListeners = null;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.ws) {
      this.ws.onopen = null;
      this.ws.onclose = null;
      this.ws.onerror = null;
      this.ws.onmessage = null;
      this.ws.close();
      this.ws = null;
    }
  }
}
