import type { HarnessQuota } from "../harness";
import type { AgentDraft } from "../../components/agents/draft";
import type {
  TurnBinding,
  AgentPersonaConfig,
  ApprovalRequestInfo,
  ArtifactItem,
  AttachmentInfo,
  ChecklistTask,
  DecisionQuestion,
  FileDiffItem,
  FlightLogEntry,
  ModelOption,
  PermissionMode,
  SessionData,
  SubagentExecutionData,
  SubagentStep,
  ToolCallData,
  WaitEntry,
} from "../../types/mission";
import type { OwnerFilter } from "../ownership";

export type InspectorPreference = "open" | "closed" | null;

export interface GoalSummary {
  status: string;
  consumedTokens: number;
  consumedCostUsd: number;
  continuationCount: number;
  maxContinuations: number;
}

export interface OwnUserMessage {
  messageId: string;
  content: string;
  authorUserId?: string | null;
  attachments?: AttachmentInfo[];
  /** The person pressed Stop before it was sent. */
  stopped?: boolean;
}

export interface IncomingUserMessage {
  messageId?: string | null;
  content: string;
  authorUserId?: string | null;
  timestamp?: string;
  /** Which of the person's messages it is, counted from 1 in the conversation. */
  turn?: number | null;
}

export type SessionsScope = "mine" | "organization";
/** Within "mine": the person's own sessions, their teams' (team missions' runs), the rest shared with them, or every one. */
export type SessionsView = "personal" | "team" | "shared" | "all";

export interface SessionsSlice {
  session: SessionData | null;
  sessions: SessionData[];
  isLoadingSessions: boolean;
  /** Keyset cursor for the next sidebar page; null when fully loaded. */
  sessionsNextCursor: string | null;
  sessionsIncludeArchived: boolean;
  /** "mine": own and shared sessions; "organization": every session (administrators). */
  sessionsScope: SessionsScope;
  sessionsView: SessionsView;
  hasOlderHistory: boolean;
  isLoadingOlderHistory: boolean;
  historyStartIndex: number;
  /** Messages the person sent before the first one loaded: turn numbers count from the start. */
  historyUserTurnsBefore: number;
  loadOlderHistory: () => Promise<void>;
  /**
   * The session whose full record (transcript included) the cockpit holds. A sidebar row names a
   * session but carries no transcript, so the open conversation waits for this, not for `session`.
   */
  hydratedSessionId: string | null;
  /** Adopts a full session record: the socket's snapshot or a direct read, never a list row. */
  setSession: (session: SessionData | null) => void;
  setSessions: (sessions: SessionData[]) => void;
  /** Re-lists page one; arguments left out keep the current archived view and scope. */
  fetchSessions: (includeArchived?: boolean, scope?: SessionsScope, view?: SessionsView) => Promise<void>;
  /** Re-reads the first page and merges it into the list, so sessions other than the open one show their live status. */
  refreshSessionStatuses: () => Promise<void>;
  loadMoreSessions: () => Promise<void>;
  initDraftSession: () => SessionData;
  createSessionWithPrompt: (
    prompt: string,
    model?: string,
    messageId?: string,
    files?: File[]
  ) => Promise<SessionData | null>;
  createSession: (title?: string, agentId?: string) => Promise<SessionData | null>;
  /** Null once deleted, else what the server said, for the person to read. */
  deleteSession: (sessionId: string) => Promise<string | null>;
  /** Deletes every session the caller owns; null when the API refused. */
  resetAllSessions: () => Promise<SessionData | null>;
  updateSessionTitle: (sessionId: string, newTitle: string) => void;
  /** Pins or archives one session; returns false when the API rejects it. */
  setSessionFlags: (
    sessionId: string,
    flags: { is_pinned?: boolean; is_archived?: boolean }
  ) => Promise<boolean>;
  /** Applies a `session_updated` broadcast to the local list so other tabs converge. */
  applySessionUpdate: (
    sessionId: string,
    update: {
      title?: string;
      is_pinned?: boolean;
      is_archived?: boolean;
      sandbox_status?: string;
      is_processing?: boolean;
      /** "approval" or "question" while a turn waits on a person, "" when it does not. */
      awaiting_input?: string;
      last_turn_status?: string;
    }
  ) => void;
}

export interface AgentsSlice {
  activeAgent: AgentPersonaConfig;
  availableAgents: AgentPersonaConfig[];
  selectedModel: string;
  availableModels: ModelOption[];
  inferenceMode: "agent" | "direct";
  /** Supervision level chosen for this session; "" follows the member/organization default. */
  permissionMode: PermissionMode | "";
  /** Sandbox the next new session starts in ("" = the organization default). */
  selectedSandboxId: string;
  setActiveAgent: (agent: AgentPersonaConfig) => void;
  setAvailableAgents: (agents: AgentPersonaConfig[]) => void;
  setInferenceMode: (mode: "agent" | "direct") => void;
  selectAgent: (agent: AgentPersonaConfig) => void;
  selectDirectModel: (modelId: string) => void;
  setPermissionMode: (mode: PermissionMode | "") => void;
  /** Shows the mode the server says the session runs in now (a plan approved in it). */
  adoptPermissionMode: (mode: PermissionMode) => void;
  /** The conversation's reasoning effort (`session.metadata.reasoning_effort`); undefined is automatic. */
  setReasoningEffort: (effort: string | undefined) => void;
  setSelectedSandboxId: (id: string) => void;
  /** True when the server's list arrived; false keeps the placeholders, which settings must not edit. */
  fetchAgents: () => Promise<boolean>;
  /** The server's list arrived: until then `availableAgents` holds the shipped placeholders. */
  agentsLoaded: boolean;
  /** The agent new sessions start with (`GET /v1/me/default-agent`); "" when none applies. */
  defaultAgentId: string;
  /** The full catalogue arrived (the placeholder list is shown until then). */
  modelsLoaded: boolean;
  fetchModels: () => Promise<void>;
  setSelectedModel: (model: string) => void;
  setAvailableModels: (models: ModelOption[]) => void;
  /** The agent or subagent role open in the settings editor, as edited, and as stored. */
  agentDraft: AgentDraft | null;
  agentDraftSaved: AgentDraft | null;
  openAgentDraft: (draft: AgentDraft | null) => void;
  patchAgentDraft: (changes: Partial<AgentDraft>) => void;
}

export interface TurnProgress {
  startedAt: number | null;
  /** The model call the turn is on, counted from 1. */
  step: number | null;
  lastActivityAt: number | null;
  currentTool: { name: string; startedAt: number } | null;
}

export interface HarnessStatusInfo {
  kind: string;
  quota: HarnessQuota | null;
}

export interface StreamSlice {
  connected: boolean;
  /** Why the server refused the live connection for good; null while it is open or tries again. */
  liveRefusal: "signed_out" | "no_access" | "missing" | null;
  setLiveRefusal: (refusal: StreamSlice["liveRefusal"]) => void;
  statusMessage: string;
  isExecuting: boolean;
  flightLog: FlightLogEntry[];
  reasoningStream: string;
  isReasoningActive: boolean;
  checklist: ChecklistTask[];
  fileDiffs: FileDiffItem[];
  /** Which changed file the Changes view should show (set from a step in the conversation). */
  selectedChangePath: string | null;
  /** The long task's budget so far (null when no task has needed continuation turns). */
  goal: GoalSummary | null;
  setGoal: (goal: GoalSummary | null) => void;
  /** Increases when a background process starts or ends, so the Processes tab reads its list. */
  processesVersion: number;
  bumpProcesses: () => void;
  /** Increases whenever the agent reports a change, telling the Changes view to read again. */
  changesVersion: number;
  terminalLogs: string;
  /** Characters trimmed from the front of terminalLogs so far (it keeps only the latest). */
  terminalBase: number;
  /** Changes whenever the terminal is reset, so the view clears instead of appending. */
  terminalEpoch: number;
  /** What running tool calls have printed so far, by call id (the tail only). */
  liveToolOutput: Record<string, string>;
  tokenRate: number;
  /** Where the running turn stands, for its progress line. */
  turnProgress: TurnProgress;
  /** Merges what an event says about the running turn (times are epoch milliseconds). */
  noteTurnProgress: (update: Partial<TurnProgress>) => void;
  resetTurnProgress: () => void;
  /** The agent and model of the turn running now (from its "running" status). */
  turnBinding: TurnBinding | null;
  setTurnBinding: (binding: TurnBinding | null) => void;
  /** The external harness running the session's turns and what its plan has left. */
  harnessStatus: HarnessStatusInfo | null;
  setHarnessStatus: (status: HarnessStatusInfo | null) => void;
  setConnected: (connected: boolean) => void;
  setStatusMessage: (msg: string) => void;
  setIsExecuting: (exec: boolean) => void;
  appendFlightLog: (entry: FlightLogEntry) => void;
  /** Shows why a turn failed once, though several events say it; the one with a way out wins. */
  appendTurnFailure: (entry: FlightLogEntry) => void;
  /**
   * Appends a prompt this tab just submitted and remembers it as awaiting its
   * server echo, so the broadcast `user_message` event is not rendered twice.
   */
  appendOwnUserMessage: (message: OwnUserMessage) => void;
  /** Renders a `user_message` broadcast, deduped against our own optimistic entry. */
  ingestUserMessage: (message: IncomingUserMessage) => void;
  pendingSelfPrompts: OwnUserMessage[];
  isStreamContinuous: boolean;
  setStreamContinuous: (continuous: boolean) => void;
  contextTokens: number | null;
  contextLimit: number | null;
  contextModelLimit: number | null;
  contextTargetTokens: number | null;
  contextSource: string | null;
  contextTier2Tokens: number | null;
  contextTier3Tokens: number | null;
  setContextUsage: (
    tokens: number,
    limit: number,
    details?: {
      modelLimit?: number;
      targetTokens?: number;
      source?: string;
      tier2Tokens?: number;
      tier3Tokens?: number;
    }
  ) => void;
  updateLastAgentLog: (delta: string, timestamp?: string) => void;
  appendReasoning: (delta: string, timestamp?: string) => void;
  clearReasoning: () => void;
  discardPartialTokens: () => void;
  setIsReasoningActive: (active: boolean) => void;
  setChecklist: (tasks: ChecklistTask[]) => void;
  addFileDiff: (diff: FileDiffItem) => void;
  selectChange: (path: string | null) => void;
  bumpChanges: () => void;
  appendTerminalLog: (text: string) => void;
  appendToolOutput: (callId: string, text: string) => void;
  clearToolOutput: (callId: string) => void;
  setTokenRate: (rate: number) => void;
  updateToolCall: (nameOrId: string, data: Partial<ToolCallData>) => void;
  updateSubagent: (subagentId: string, data: Partial<SubagentExecutionData>) => void;
  /** Add or settle one of a subagent's own steps on its card. */
  upsertSubagentStep: (subagentId: string, step: SubagentStep) => void;
  /** Settle a wait's card in place; false when the log holds no card for that wait. */
  updateWait: (waitId: string, data: Partial<WaitEntry>) => boolean;
  /** Shows a wait that started, in place of its transcript line when that is already there. */
  startWait: (wait: WaitEntry, entry: Pick<FlightLogEntry, "id" | "content" | "timestamp">) => void;
  artifacts: ArtifactItem[];
  upsertArtifact: (artifact: ArtifactItem) => void;
  setArtifacts: (artifacts: ArtifactItem[]) => void;
  /** The artifact the Artifacts panel shows; null lets it pick the latest. */
  selectedArtifactId: string | null;
  selectArtifact: (id: string | null) => void;
  /** Shows one artifact in the inspector, as a click on its card in the conversation asks. */
  openArtifact: (id: string) => void;
}

/** What the running turn waits for a person to answer: several at once when subagents ask. */
export interface GatesSlice {
  /** Oldest first. */
  approvals: ApprovalRequestInfo[];
  decisions: DecisionQuestion[];
  /** Answered here, and not yet settled by the server: their cards stay away meanwhile. */
  answeredGates: string[];
  /** The gates the server holds, in place of the ones shown. */
  setGates: (approvals: ApprovalRequestInfo[], decisions: DecisionQuestion[]) => void;
  openApproval: (approval: ApprovalRequestInfo) => void;
  openDecision: (decision: DecisionQuestion) => void;
  setGateAnswered: (id: string, answered: boolean) => void;
  closeGate: (id: string) => void;
  closeAllGates: () => void;
  /** Why this person cannot write in the open conversation, as the server puts it; null when they can. */
  readOnlyReason: string | null;
  setReadOnlyReason: (reason: string | null) => void;
}

/** A message sent while a turn ran, not yet taken by a turn. */
export interface PendingMessage {
  messageId: string;
  content: string;
  /** "steer": taken by the running turn at its next step; "queue": run after it. */
  delivery: "steer" | "queue";
  /** Why it waits for a turn of its own instead of joining the running one. */
  reason?: string;
  /** Names of the files sent with it, shown in the tray until a turn takes it. */
  attachments?: string[];
}

export interface ComposerSlice {
  /** Messages sent during the running turn that no turn has taken yet, oldest first. */
  pendingMessages: PendingMessage[];
  addPendingMessage: (message: PendingMessage) => void;
  /** What the server holds for the session (a reload or another session). */
  setPendingMessages: (messages: PendingMessage[]) => void;
  /** Taken by a turn, or withdrawn: it leaves the composer's list. */
  removePendingMessage: (messageId: string) => void;
  suggestedFollowup: string | null;
  setSuggestedFollowup: (followup: string | null) => void;
  /** Text the empty state or a template drops into the composer; the nonce re-fires an identical seed. */
  composerSeed: { text: string; nonce: number; messageId?: string } | null;
  seedComposer: (text: string) => void;
  /**
   * Gives a message that was not sent back to the person: out of the conversation and into the
   * composer, before anything typed since, with its files and the reason. Sent again as it is, it
   * keeps its id, so the server takes it once even if it had arrived.
   */
  giveBackMessage: (message: OwnUserMessage, reason: string) => void;
  /** A seed is applied once; leaving it in the store would refill every composer that mounts later. */
  clearComposerSeed: () => void;
  /** Files staged in the composer for the *next* turn. */
  pendingAttachments: AttachmentInfo[];
  attachmentError: string | null;
  uploadAttachment: (file: File) => Promise<void>;
  removeAttachment: (attachmentId: string) => void;
  clearAttachments: () => void;
}

export interface LayoutSlice {
  isLeftSidebarOpen: boolean;
  isRightPanelOpen: boolean;
  isTurnInspectorOpen: boolean;
  isMemoryInspectorOpen: boolean;
  setIsLeftSidebarOpen: (open: boolean) => void;
  isSettingsNavOpen: boolean;
  setIsSettingsNavOpen: (open: boolean) => void;
  setIsRightPanelOpen: (open: boolean) => void;
  setIsTurnInspectorOpen: (open: boolean) => void;
  setIsMemoryInspectorOpen: (open: boolean) => void;
  /** The inspector's current tab, so the app can bring up the one that matters. */
  inspectorTab: InspectorTab;
  setInspectorTab: (tab: InspectorTab) => void;
  /** Opens the inspector on one tab, as a person's choice (it is remembered). */
  openInspectorTab: (tab: InspectorTab) => void;
  /** Applies the remembered tab and sidebar state; called once the cockpit has mounted. */
  restoreLayoutPreferences: () => void;
  /** Whether the app already opened the inspector by itself for this session (it does so once). */
  /** What the person last chose for the right panel; null until they choose. */
  inspectorPreference: InspectorPreference;
  inspectorAutoOpened: boolean;
  /** Opens the inspector on `tab` the first time something worth seeing happens (wide screens only). */
  autoOpenInspector: (tab: InspectorTab) => void;
  /** The agent-output terminal: null follows whether anything was printed. */
  terminalOpen: boolean | null;
  setTerminalOpen: (open: boolean | null) => void;
  /** Whether a command has printed in this session. */
  terminalActivity: boolean;
  /** Background processes running now, from process_started / process_exited. */
  runningProcesses: number;
  adjustRunningProcesses: (delta: number) => void;
}

/** The settings' owner filter (``?owner=``): every owner, or only yours, a team's or the organization's. */
export interface SettingsSlice {
  settingsOwner: OwnerFilter;
  setSettingsOwner: (owner: OwnerFilter) => void;
}

export type InspectorTab = "changes" | "git" | "files" | "processes" | "subagents" | "artifacts" | "preview";

export type MissionStore = SessionsSlice &
  AgentsSlice &
  StreamSlice &
  GatesSlice &
  ComposerSlice &
  LayoutSlice &
  SettingsSlice;
