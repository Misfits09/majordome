import { githubWebUrl } from "./access";
import { slackThreadLink } from "./slack";

/** The chat platforms besides Slack (``CHAT_PLATFORMS`` in ``specifications/interfaces/chat.py``). */
const CHAT_PLATFORMS = ["teams", "mattermost", "discord"] as const;
/** Forges and trackers that start sessions, by the prefix of the event that did. */
const ORIGINS = ["gitlab", "bitbucket", "jira", "linear"] as const;

type ChatPlatform = "slack" | (typeof CHAT_PLATFORMS)[number];
type Origin = (typeof ORIGINS)[number];
export type ThreadPlatform = ChatPlatform | Origin | "github";

/** Whether the session's thread is a chat conversation. */
export function isChatPlatform(platform: ThreadPlatform | undefined): boolean {
  return platform === "slack" || (CHAT_PLATFORMS as readonly string[]).includes(platform ?? "");
}

/** Where outside Majordome a session comes from or is bound to (a chat thread, an issue, a merge
 * request, a ticket), with a link to open it when one is known. */
export interface ThreadBinding {
  platform: ThreadPlatform;
  label: string;
  url: string | null;
  /** A direct (one-to-one) conversation rather than a channel thread. */
  direct: boolean;
  /** Only the person who asked sees the work (a Slack private request). */
  private: boolean;
  /** For an event that started the session: what it was about (a merge request, ticket ENG-3). */
  startedBy?: string;
}

const LABELS: Record<ThreadPlatform, string> = {
  slack: "Slack",
  teams: "Microsoft Teams",
  mattermost: "Mattermost",
  discord: "Discord",
  github: "GitHub",
  gitlab: "GitLab",
  bitbucket: "Bitbucket",
  jira: "Jira",
  linear: "Linear",
};

interface SessionLike {
  session_id: string;
  source?: string;
  metadata?: Record<string, unknown>;
}

const text = (value: unknown): string => (typeof value === "string" ? value : "");
const webLink = (value: unknown): string | null => (/^https?:\/\//.test(text(value)) ? text(value) : null);

function originOf(meta: Record<string, unknown>): ThreadBinding | null {
  const source = text(meta.trigger_source);
  const platform = ORIGINS.find((name) => source.startsWith(`${name}_`));
  if (!platform) return null;
  const key = text(meta.ticket_key);
  const number = typeof meta.github_issue === "number" ? meta.github_issue : null;
  const repository = text(meta.git_repo);
  const item = key
    ? `ticket ${key}`
    : number !== null
      ? `${repository}${platform === "gitlab" && source === "gitlab_mr" ? "!" : "#"}${number}`
      : repository || "an event";
  return { platform, label: LABELS[platform], url: webLink(meta.origin_url), direct: false, private: false, startedBy: item };
}

export function threadBindingOf(session: SessionLike | null | undefined): ThreadBinding | null {
  if (!session) return null;
  const meta = session.metadata ?? {};
  if (session.source === "slack" || session.session_id.startsWith("slack_") || text(meta.slack_channel_id)) {
    return {
      platform: "slack",
      label: LABELS.slack,
      url: slackThreadLink(meta),
      direct: Boolean(meta.slack_is_dm),
      private: Boolean(meta.slack_private),
    };
  }
  const chat = CHAT_PLATFORMS.find((name) => name === text(meta.chat_platform));
  if (chat) {
    const link = text(meta.chat_permalink);
    return { platform: chat, label: LABELS[chat], url: link.startsWith("https://") ? link : null, direct: Boolean(meta.chat_direct), private: false };
  }
  const repo = text(meta.github_repo);
  const number = meta.github_issue;
  if (repo && (typeof number === "number" || typeof number === "string")) {
    // GitHub redirects an issue URL to the pull request of the same number.
    return { platform: "github", label: LABELS.github, url: `${githubWebUrl()}/${repo}/issues/${number}`, direct: false, private: false };
  }
  return originOf(meta);
}

/** Rename a session; the server records it as the person's choice, which no titler overrides. */
export async function renameSession(sessionId: string, title: string): Promise<boolean> {
  const res = await fetch(`/v1/sessions/${sessionId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title }),
  });
  return res.ok;
}
