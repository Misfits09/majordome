import type { TurnBinding,
  AgentPersonaConfig,
  FlightLogEntry,
  SessionData,
} from "../../types/mission";
import type { IncomingUserMessage, OwnUserMessage } from "./types";

export const DEFAULT_AGENTS: AgentPersonaConfig[] = [
  {
    id: "persona-general",
    name: "Rocky",
    role_title: "Senior Autonomous Engineer",
    description:
      "Autonomous full-stack engineering agent with full access to terminal execution, file inspection and editing, web lookup, git operations, and interactive decision gates.",
    system_prompt:
      "You are a Senior Autonomous Software Engineer. You write clean, modular, production-grade code adhering to strict types and software craftsmanship. Plan methodically, inspect files, apply surgical diffs, and verify your work with automated tests.",
    model: "",
    built_in: true,
    whitelisted_tools: [
      "bash_exec",
      "file_read",
      "file_write",
      "file_edit",
      "apply_patch",
      "web_fetch",
      "web_search",
      "ask_question",
      "session_rename",
      "update_task_checklist",
    ],
    enabled: true,
    icon: "bot",
  },
  {
    id: "persona-security",
    name: "Security Auditor",
    role_title: "Application Security Specialist",
    description:
      "Audits code for vulnerabilities: entry points, untrusted input, secrets, access control. Reports findings by severity with evidence and fixes; changes nothing.",
    system_prompt:
      "You are a security auditor. Build a short threat model, list the entry points, follow untrusted data to where it is used, and report findings by severity with file, line, evidence and a fix. Never change files.",
    model: "",
    whitelisted_tools: ["file_read", "web_search", "web_fetch"],
    built_in: true,
    enabled: true,
    icon: "shield",
  },
];

/** The member's default agent among those listed, when it is there and enabled. */
export function usableDefaultAgent(agents: AgentPersonaConfig[], defaultAgentId: string): AgentPersonaConfig | undefined {
  if (!defaultAgentId) return undefined;
  return agents.find((a) => a.id === defaultAgentId && a.enabled !== false);
}

/**
 * Whether a broadcast `user_message` is the echo of a prompt this tab submitted.
 *
 * The contract is the client-generated `message_id` echoed back by the server. The content is
 * compared only for an echo that names none: without it the originating tab would render its own
 * prompt twice.
 */
export function matchesPendingEcho(
  pending: OwnUserMessage,
  incoming: IncomingUserMessage,
  content: string
): boolean {
  // Two ids tell two messages apart, whatever they say.
  if (incoming.messageId) return pending.messageId === incoming.messageId;
  if (pending.content !== content) return false;
  if (pending.authorUserId && incoming.authorUserId) {
    return pending.authorUserId === incoming.authorUserId;
  }
  return true;
}

/** This tab's prompts that a session record does not hold yet: it was read before they arrived. */
export function unrecordedPrompts(
  prompts: OwnUserMessage[],
  history: NonNullable<SessionData["conversation_history"]>
): OwnUserMessage[] {
  const recorded = new Set(history.map((m) => m.message_id).filter(Boolean));
  const last = history.findLast((m) => m.role === "user");
  // A record made before messages kept their id tells them by their words.
  return prompts.filter((p) => !recorded.has(p.messageId) && !(last && !last.message_id && last.content === p.content));
}

export function ownPromptEntry(message: OwnUserMessage): FlightLogEntry {
  return {
    id: message.messageId,
    role: "USER",
    content: message.content,
    timestamp: formatEventTime(),
    messageId: message.messageId,
    authorUserId: message.authorUserId ?? null,
    attachments: message.attachments,
  };
}

export function formatTimestamp(ts?: number | string | null): string {
  if (!ts) return "";
  const num = typeof ts === "string" ? parseInt(ts, 10) : ts;
  if (!num || isNaN(num)) return "";
  const ms = num < 1e11 ? num * 1000 : num;
  return new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function formatEventTime(ts?: number | string | null): string {
  if (ts !== undefined && ts !== null) {
    const formatted = formatTimestamp(ts);
    if (formatted) return formatted;
  }
  return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function convertHistoryToFlightLogs(
  history: NonNullable<SessionData["conversation_history"]>,
  sessionId: string,
  /** Where `history` starts in the whole conversation: entries of two pages never share an id. */
  startIndex = 0
): FlightLogEntry[] {
  const logs: FlightLogEntry[] = [];
  // Each answer belongs to the turn of the user message before it, which records who answered.
  let answeredBy: TurnBinding | null = null;
  history.forEach((m, position) => {
    const idx = startIndex + position;
    const roleUpper = m.role.toUpperCase();
    const timestamp = formatTimestamp(m.created_at);
    if (roleUpper === "USER") {
      answeredBy = m.model ? { agentName: m.agent_name || "", model: m.model } : null;
      logs.push({
        id: `msg-${sessionId}-${idx}-user`,
        role: "USER",
        content: m.content,
        timestamp,
        isPersisted: true,
        messageId: m.message_id ?? undefined,
        authorUserId: m.author_user_id ?? null,
        attachments: m.files?.map((file) => ({
          attachmentId: file.id ?? "",
          name: file.name,
          mime: file.mime,
          size: file.size,
          sha256: "",
          workspacePath: "",
          status: "ready" as const,
        })),
      });
    } else if (roleUpper === "SYSTEM") {
      logs.push({
        id: `msg-${sessionId}-${idx}-sys`,
        role: "SYSTEM",
        content: m.content,
        timestamp,
      });
    } else {
      // Newer turns keep each step's reasoning on the call it led to, and on the message only
      // what followed the last call; older ones keep it all on the message, shown first.
      const stepReasoning = (m.tool_calls ?? []).some((tc) => !!tc.reasoning);
      const thought = (text: string, key: string, at: string) =>
        logs.push({
          id: `msg-${sessionId}-${idx}-${key}`,
          role: "AGENT",
          content: "",
          reasoning: text,
          timestamp: at,
          isPersisted: true,
        });
      if (m.reasoning && !stepReasoning) thought(m.reasoning, "thought", timestamp);
      if (m.tool_calls && m.tool_calls.length > 0) {
        m.tool_calls.forEach((tc, tIdx) => {
          const toolTimestamp = formatTimestamp(tc.created_at) || timestamp;
          if (tc.reasoning) thought(tc.reasoning, `thought-${tIdx}`, toolTimestamp);
          if (tc.preface) {
            logs.push({
              id: `msg-${sessionId}-${idx}-preface-${tIdx}`,
              role: "AGENT",
              content: tc.preface,
              timestamp: toolTimestamp,
              isPersisted: true,
            });
          }
          logs.push({
            id: `msg-${sessionId}-${idx}-tool-${tIdx}`,
            role: "AGENT",
            content: `Executing tool: ${tc.name}`,
            toolCall: tc,
            timestamp: toolTimestamp,
          });
        });
      }
      if (m.reasoning && stepReasoning) thought(m.reasoning, "thought", timestamp);
      if (m.content) {
        logs.push({
          id: `msg-${sessionId}-${idx}-ans`,
          role: "AGENT",
          content: m.content,
          timestamp,
          isPersisted: true,
          answeredBy,
        });
      }
    }
  });
  return logs;
}

/**
 * The entries of the pages scrolled back to that come before the latest page just read, so a
 * reconnect drops none. Empty when messages would be missing between the two.
 */
export function earlierEntries(shown: FlightLogEntry[], sessionId: string, startIndex: number): FlightLogEntry[] {
  const prefix = `msg-${sessionId}-`;
  const indexOf = (entry: FlightLogEntry) => (entry.id.startsWith(prefix) ? parseInt(entry.id.slice(prefix.length), 10) : null);
  const reached = Math.max(-1, ...shown.map((entry) => indexOf(entry) ?? -1));
  if (reached + 1 < startIndex) return [];
  return shown.filter((entry) => (indexOf(entry) ?? startIndex) < startIndex);
}
