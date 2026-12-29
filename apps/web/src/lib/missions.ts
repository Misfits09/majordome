import type { OwnerScope } from "./ownership";

/** A mission's trigger: a source and, for forge and tracker events, the filter they must pass. */
export interface MissionTrigger {
  source: string;
  /** `topics`: GitHub repository topics, any of which the repository must carry. */
  filter: { repositories: string[]; labels: string[]; branches: string[]; topics: string[] };
  /** `schedule`: a five-field cron read in `timezone`. */
  schedule: string;
  timezone: string;
  /** Events and the webhook only: minutes the run waits after the event (0: at once). */
  delay_minutes: number;
  /** `webhook` and `live`: who may call. */
  access: TriggerAccess;
  /** `live`: how the caller stays connected. */
  live: LiveOptions;
}

export type AccessMode = "signature" | "url_secret" | "member";

export interface TriggerAccess {
  mode: AccessMode;
  /** Addresses or CIDR ranges calls must come from; empty: anywhere. */
  ip_ranges: string[];
  /** `member`: who may call; with neither, every member who may write. */
  users: string[];
  teams: string[];
}

export interface LiveOptions {
  ping_seconds: number;
  allowed_misses: number;
  grace_seconds: number;
  resume_minutes: number;
  events: "status" | "messages";
}

/** An MCP server whose credentials the caller of each run supplies. */
export interface CallerServer {
  server_id: string;
  required: boolean;
}

/** Credentials for one run, by server id then header or variable. */
export type RunCredentials = Record<string, Record<string, string>>;

export type DeliveryKind = "session" | "caller" | "chat" | "webhook" | "github_review" | "github_comment" | "github_check" | "pull_request";

export interface MissionDelivery {
  kind: DeliveryKind;
  bot_id: string;
  channel: string;
  url: string;
  output_schema: Record<string, unknown>;
  /** The run may end without it: nothing to report, or no change to propose. */
  optional: boolean;
  /** `github_check`: the check run's name, the one a ruleset requires (empty: the default). */
  check_name: string;
}

/** A command the platform runs on the pull request's head before the agent starts. */
export interface PreCheck {
  name: string;
  command: string;
}

/** What a mission is made of: the body of `POST` / `PUT /v1/missions`. */
export interface MissionBody {
  name: string;
  instructions: string;
  scope: OwnerScope;
  team_id: string | null;
  triggers: MissionTrigger[];
  deliveries: MissionDelivery[];
  agent_id: string;
  permission_mode: string;
  model_tier: string;
  sandbox_type: string;
  /** Empty: the organization's network access; "trusted" narrows its runs to the preset. */
  network_access: "" | "trusted";
  mode: "work" | "review";
  auto_fix: boolean;
  /** owner/name; an event's own repository comes first. */
  git_repos: string[];
  /** Checked out in the first repository. */
  git_branch: string;
  /** Runs may push and open pull requests; otherwise they only read GitHub. */
  github_write: boolean;
  /** Review missions: every run reviews the whole pull request, not only the new commits. */
  full_review: boolean;
  /** Failing one fails the `github_check` delivery, whatever the agent concludes. */
  pre_checks: PreCheck[];
  caller_servers: CallerServer[];
  enabled: boolean;
}

/** A Slack channel a mission was bound to, from that channel: its runs read it. */
export interface SlackBinding {
  channel: string;
  bot_id: string;
  name: string;
  /** When one bound channel is private, the runs post only to the mission's bound channels. */
  private: boolean;
  bound_by: string;
  bound_at: number;
}

export interface Mission extends MissionBody {
  id: string;
  user_id: string | null;
  run_as: string;
  next_run_at: number | null;
  last_run_at: number | null;
  last_session_id: string | null;
  last_status: string | null;
  created_at: number;
  updated_at: number;
  can_manage: boolean;
  /** Made by the platform: it can be changed and switched off, not deleted. */
  built_in: boolean;
  /** The mission's own inbound webhook, for a `webhook` trigger. */
  inbound_path: string | null;
  /** Where a live run is opened, for a `live` trigger. */
  live_path: string | null;
  has_inbound_secret: boolean;
  has_webhook_secret: boolean;
  slack_bindings: SlackBinding[];
}

/** A mission as created or replaced: secrets made by that save are shown once. */
export interface SavedMission extends Mission {
  inbound_secret?: string | null;
  /** The secret the address ends with (`url_secret`). */
  inbound_url_secret?: string | null;
  webhook_secret?: string | null;
}

export interface MissionRun {
  id: string;
  session_id: string;
  source: string;
  title: string;
  /** `scheduled`: waiting for its trigger's delay; `started_at` is then when it starts.
   * `queued`: waiting for another run to end. `skipped`: the schedule's previous run still worked.
   * `postponed`: it could not start; the run that tries again is listed on its own (see `error`). */
  status: "scheduled" | "queued" | "skipped" | "running" | "completed" | "failed" | "postponed" | "delivered" | "delivery_failed" | "cancelled" | "paused";
  deliveries: { kind: string; status: string; error?: string; url?: string }[];
  started_at: number;
  finished_at: number | null;
  /** A failed run: what ended its turn, and the kind of failure (a turn error kind). */
  error?: string | null;
  error_kind?: string | null;
}

export interface MissionPreset {
  id: string;
  name: string;
  description: string;
  mission: Partial<MissionBody>;
}

/** A run still in progress or waiting: it can be cancelled, not repeated. */
export function runIsOpen(run: MissionRun): boolean {
  return IN_PROGRESS.includes(run.status);
}

const IN_PROGRESS: MissionRun["status"][] = ["scheduled", "queued", "running", "paused"];

/** How many runs one page of the API holds. */
export const RUNS_PER_PAGE = 50;

/** What the runs list can be narrowed to. */
export const RUN_FILTERS: { value: string; label: string; statuses: MissionRun["status"][] }[] = [
  { value: "", label: "All runs", statuses: [] },
  { value: "open", label: "In progress", statuses: IN_PROGRESS },
  { value: "problems", label: "With a problem", statuses: ["failed", "delivery_failed", "postponed", "skipped"] },
  { value: "done", label: "Finished well", statuses: ["completed", "delivered"] },
];

export const MAX_TRIGGERS = 3;
export const MAX_OUTPUT_SCHEMA_CHARS = 4000;
export const MAX_REPOSITORIES = 10;
export const MAX_PRE_CHECKS = 5;
export const DEFAULT_CHECK_NAME = "majordome-review";
const CHECK_NAME = /^[\w .:/()[\]-]{1,100}$/;
const TOPIC = /^[a-z0-9][a-z0-9-]{0,49}$/;

/** The sources a person picks from, grouped as the select shows them. */
export const TRIGGER_SOURCES: { value: string; label: string; group: string }[] = [
  { value: "schedule", label: "On a schedule", group: "Its own" },
  { value: "webhook", label: "When its webhook is called", group: "Its own" },
  { value: "live", label: "A program that stays connected", group: "Its own" },
  { value: "github_pr", label: "A pull request is opened or updated", group: "GitHub" },
  { value: "github_issue_label", label: "An issue gets a label", group: "GitHub" },
  { value: "github_issue_comment", label: "A comment addresses the agent", group: "GitHub" },
  { value: "github_pr_review_comment", label: "A review comment addresses the agent", group: "GitHub" },
  { value: "github_workflow_failed", label: "A workflow run fails", group: "GitHub" },
  { value: "gitlab_mr", label: "A merge request is opened or updated", group: "GitLab" },
  { value: "gitlab_issue_label", label: "An issue gets a label", group: "GitLab" },
  { value: "gitlab_note", label: "A comment addresses the agent", group: "GitLab" },
  { value: "gitlab_pipeline_failed", label: "A pipeline fails", group: "GitLab" },
  { value: "bitbucket_pr", label: "A pull request is opened or updated", group: "Bitbucket" },
  { value: "bitbucket_comment", label: "A comment addresses the agent", group: "Bitbucket" },
  { value: "bitbucket_pipeline_failed", label: "A pipeline fails", group: "Bitbucket" },
  { value: "jira_issue", label: "A Jira issue", group: "Trackers" },
  { value: "linear_issue", label: "A Linear issue", group: "Trackers" },
];

export const OWN_SOURCES = new Set(["schedule", "webhook", "live", "api"]);
/** The deliveries whose result may follow a JSON Schema. */
export const SHAPED_DELIVERIES = new Set<DeliveryKind>(["webhook", "caller"]);
/** The triggers something calls: they say who may. */
export const CALLED_SOURCES = new Set(["webhook", "live"]);
export const REVIEW_SOURCES = new Set(["github_pr", "gitlab_mr", "bitbucket_pr"]);
/** Events about a pull or merge request or an issue: what a review or a comment is posted on. */
export const ITEM_SOURCES = new Set([
  ...REVIEW_SOURCES,
  "github_issue_label",
  "github_issue_comment",
  "github_pr_review_comment",
  "gitlab_issue_label",
  "gitlab_note",
  "bitbucket_comment",
]);

export const DELIVERY_OPTIONS: { kind: Exclude<DeliveryKind, "session">; label: string }[] = [
  { kind: "pull_request", label: "A pull request" },
  { kind: "chat", label: "A Slack message" },
  { kind: "webhook", label: "A webhook (JSON)" },
  { kind: "caller", label: "Back to the caller" },
  { kind: "github_review", label: "A pull request review" },
  { kind: "github_comment", label: "A comment on the issue or pull request" },
  { kind: "github_check", label: "A required check on the pull request" },
];

export const SCHEDULES: { label: string; cron: string }[] = [
  { label: "Every weekday at 09:00", cron: "0 9 * * 1-5" },
  { label: "Every night at 03:00", cron: "0 3 * * *" },
  { label: "Every Monday at 08:00", cron: "0 8 * * 1" },
  { label: "Every hour", cron: "0 * * * *" },
];

export const MODEL_TIERS: { value: string; label: string }[] = [
  { value: "", label: "The agent's model" },
  { value: "fast", label: "Fast" },
  { value: "default", label: "Default" },
  { value: "frontier", label: "Frontier" },
];

/** Sources whose run may wait after the event: not a schedule, which already says when. */
export function canDelay(source: string): boolean {
  return source !== "schedule" && source !== "api" && source !== "live";
}

export const MAX_TRIGGER_DELAY_MINUTES = 24 * 60;

/** The common waits, offered as a list; Advanced takes any number of minutes. */
export const TRIGGER_DELAYS: { minutes: number; label: string }[] = [
  { minutes: 0, label: "Right away" },
  { minutes: 15, label: "15 minutes later" },
  { minutes: 30, label: "30 minutes later" },
  { minutes: 60, label: "1 hour later" },
  { minutes: 120, label: "2 hours later" },
  { minutes: 360, label: "6 hours later" },
  { minutes: 1440, label: "24 hours later" },
];

/** "1 h later", "45 min later", "1 h 30 min later"; empty when the run starts at once. */
export function delayLabel(minutes: number): string {
  if (!minutes) return "";
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  const parts = [hours ? `${hours} h` : "", rest ? `${rest} min` : ""].filter(Boolean);
  return `${parts.join(" ")} later`;
}

/** A trigger in a few words: its source (or schedule) and, when it waits, how long. */
export function triggerLabel(trigger: MissionTrigger, schedule: (t: MissionTrigger) => string): string {
  const base = trigger.source === "schedule" ? schedule(trigger) : sourceLabel(trigger.source);
  const wait = delayLabel(trigger.delay_minutes ?? 0);
  return wait ? `${base}, ${wait}` : base;
}

export function sourceLabel(source: string): string {
  const found = TRIGGER_SOURCES.find((s) => s.value === source);
  if (source === "api") return "Run by hand";
  return found ? (found.group === "Its own" ? found.label : `${found.group}: ${found.label.toLowerCase()}`) : source;
}

export function scheduleLabel(cron: string): string {
  return SCHEDULES.find((s) => s.cron === cron)?.label ?? cron;
}

export function deliveryLabel(kind: string): string {
  if (kind === "session") return "The session";
  return DELIVERY_OPTIONS.find((d) => d.kind === kind)?.label ?? kind;
}

export function blankTrigger(source = "schedule"): MissionTrigger {
  return {
    source,
    filter: { repositories: [], labels: [], branches: [], topics: [] },
    schedule: source === "schedule" ? SCHEDULES[0].cron : "",
    timezone: "UTC",
    delay_minutes: 0,
    // Someone connected to a run is usually a person's own program, holding their token.
    access: { mode: source === "live" ? "member" : "signature", ip_ranges: [], users: [], teams: [] },
    live: { ping_seconds: 20, allowed_misses: 2, grace_seconds: 15, resume_minutes: 60, events: "status" },
  };
}

/** Whether the mission reports a required check, which decides if the pull request may merge. */
export function gatesMerge(mission: MissionBody): boolean {
  return mission.deliveries.some((d) => d.kind === "github_check");
}

/** A required check always judges the whole pull request, whatever `full_review` says. */
export function reviewsWholeChange(mission: MissionBody): boolean {
  return mission.full_review || gatesMerge(mission);
}

export function blankDelivery(kind: DeliveryKind): MissionDelivery {
  return { kind, bot_id: "", channel: "", url: "", output_schema: {}, optional: false, check_name: "" };
}

export function blankMission(): MissionBody {
  return {
    name: "",
    instructions: "",
    scope: "user",
    team_id: null,
    triggers: [],
    deliveries: [],
    agent_id: "",
    permission_mode: "",
    model_tier: "",
    sandbox_type: "",
    network_access: "",
    mode: "work",
    auto_fix: false,
    git_repos: [],
    git_branch: "",
    github_write: false,
    full_review: false,
    pre_checks: [],
    caller_servers: [],
    enabled: true,
  };
}

/** A preset's or a stored mission's fields over a blank one (the API leaves defaults out). */
export function completeMission(partial: Partial<MissionBody>): MissionBody {
  const base = blankMission();
  return {
    ...base,
    ...partial,
    triggers: (partial.triggers ?? base.triggers).map((t) => ({
      ...blankTrigger(t.source),
      ...t,
      filter: { ...blankTrigger().filter, ...(t.filter ?? {}) },
      access: { ...blankTrigger().access, ...(t.access ?? {}) },
      live: { ...blankTrigger().live, ...(t.live ?? {}) },
    })),
    deliveries: (partial.deliveries ?? []).filter((d) => d.kind !== "session").map((d) => ({ ...blankDelivery(d.kind), ...d })),
    pre_checks: partial.pre_checks ?? [],
    caller_servers: partial.caller_servers ?? [],
    team_id: partial.team_id ?? null,
  };
}

/** Whether runs must be allowed to change GitHub: they open a pull request or follow one up. */
export function needsGithubWrite(mission: Pick<MissionBody, "deliveries" | "auto_fix">): boolean {
  return mission.auto_fix || mission.deliveries.some((d) => d.kind === "pull_request");
}

/** The parts of a mission the form walks through, in order. */
export type MissionStep = "when" | "agent" | "task" | "deliver";
export const MISSION_STEPS: MissionStep[] = ["when", "agent", "task", "deliver"];

/**
 * What the person has said on purpose, beyond the fields: a mission with no trigger runs only
 * when someone presses Run now, and one with no delivery reports only to its session. Both are
 * real choices, so a blank form asks for them instead of assuming them.
 */
export interface MissionChoices {
  runByHand: boolean;
  sessionOnly: boolean;
}

/** `owner/name` on GitHub, or an https address (GitLab groups nest); the API checks the host. */
const REPOSITORY = /^[\w.-]+\/[\w.-]+$|^https:\/\/[\w.-]+(:\d+)?(\/[\w.-]+){2,}\/?$/;

function whenProblem(mission: MissionBody, choices: MissionChoices): string | null {
  const sources = new Set(mission.triggers.map((t) => t.source));
  if (mission.triggers.length === 0 && !choices.runByHand) return "Choose what starts the mission, or that it runs only by hand.";
  if (mission.triggers.length > MAX_TRIGGERS) return `A mission has at most ${MAX_TRIGGERS} triggers.`;
  if (mission.triggers.some((t) => t.source === "schedule" && t.schedule.trim().split(/\s+/).length !== 5)) {
    return "A schedule is a five-field cron expression, such as 0 9 * * 1-5.";
  }
  if (mission.triggers.some((t) => !Number.isInteger(t.delay_minutes) || t.delay_minutes < 0 || t.delay_minutes > MAX_TRIGGER_DELAY_MINUTES)) {
    return "A trigger waits between 0 and 1440 minutes (24 hours).";
  }
  if (mission.mode === "review" && ![...sources].some((s) => REVIEW_SOURCES.has(s))) {
    return "A review mission needs a pull request (or merge request) trigger.";
  }
  for (const trigger of mission.triggers) {
    if (trigger.filter.topics.length > 0 && !trigger.source.startsWith("github_")) return "A topic filter needs a GitHub trigger.";
    const wrong = trigger.filter.topics.find((t) => !TOPIC.test(t));
    if (wrong !== undefined) return `"${wrong}" is not a GitHub topic (lowercase letters, digits and hyphens).`;
  }
  return null;
}

function taskProblem(mission: MissionBody): string | null {
  if (mission.mode === "work" && !mission.instructions.trim()) return "Say what the agent should do.";
  if (mission.git_repos.length > MAX_REPOSITORIES) return `A mission names at most ${MAX_REPOSITORIES} repositories.`;
  const wrong = mission.git_repos.find((r) => r.trim() && !REPOSITORY.test(r.trim()));
  if (wrong) return `"${wrong}" is not a repository: use owner/name, or its https address on GitLab or Bitbucket.`;
  if (needsGithubWrite(mission) && !mission.github_write) return "Allow GitHub writes: the mission opens or follows up a pull request.";
  return preCheckProblem(mission);
}

function preCheckProblem(mission: MissionBody): string | null {
  const checks = mission.pre_checks;
  if (checks.length === 0) return null;
  if (checks.length > MAX_PRE_CHECKS) return `A mission runs at most ${MAX_PRE_CHECKS} pre-checks.`;
  if (!mission.triggers.some((t) => t.source === "github_pr")) return "Pre-checks run on a pull request: add a GitHub pull request trigger.";
  if (checks.some((c) => !c.name.trim() || !c.command.trim())) return "Each pre-check has a name and a command.";
  if (new Set(checks.map((c) => c.name.trim())).size !== checks.length) return "Each pre-check has a name of its own.";
  return null;
}

function deliverProblem(mission: MissionBody, choices: MissionChoices): string | null {
  const sources = new Set(mission.triggers.map((t) => t.source));
  const kinds = mission.deliveries.map((d) => d.kind);
  if (kinds.length === 0 && !choices.sessionOnly) return "Choose where the result goes, or that its session is enough.";
  if (new Set(kinds).size !== kinds.length) return "Each kind of delivery appears once.";
  if (kinds.includes("pull_request") && mission.mode === "review") return "A review mission changes no code, so it opens no pull request.";
  if (kinds.includes("github_review") && ![...sources].some((s) => REVIEW_SOURCES.has(s))) return "A review needs a pull request (or merge request) trigger.";
  if (kinds.includes("github_comment") && ![...sources].some((s) => ITEM_SOURCES.has(s))) {
    return "A comment needs an issue or pull request trigger.";
  }
  if (kinds.includes("caller") && ![...sources].some((s) => CALLED_SOURCES.has(s) || s === "api")) {
    return "Only a run that something calls has a caller to answer: add a webhook or live trigger.";
  }
  if (kinds.includes("github_check") && !sources.has("github_pr")) return "A check needs a GitHub pull request trigger.";
  for (const delivery of mission.deliveries) {
    if (delivery.kind === "chat" && !/^[CGD][A-Z0-9]{2,31}$/.test(delivery.channel.trim())) {
      return "A Slack message needs a channel id (C…, G… or D…).";
    }
    if (delivery.kind === "webhook" && !delivery.url.trim().startsWith("https://")) return "A webhook delivery needs an https:// URL.";
    if (delivery.kind === "github_check" && delivery.check_name.trim() && !CHECK_NAME.test(delivery.check_name.trim())) {
      return "A check's name is at most 100 letters, digits, spaces and . : / ( ) [ ] _ -.";
    }
  }
  return null;
}

/** What each step still needs before the mission can be saved (null: the step is complete). */
export function stepProblems(mission: MissionBody, choices: MissionChoices): Record<MissionStep, string | null> {
  return { when: whenProblem(mission, choices), agent: null, task: taskProblem(mission), deliver: deliverProblem(mission, choices) };
}

/** Why the mission cannot be saved as it is, or null: the rules the API applies too. */
export function missionProblem(mission: MissionBody, choices: MissionChoices = { runByHand: true, sessionOnly: true }): string | null {
  if (!mission.name.trim()) return "Give the mission a name.";
  const problems = stepProblems(mission, choices);
  return MISSION_STEPS.map((step) => problems[step]).find((problem) => problem !== null) ?? null;
}

/** The webhook delivery's schema as typed: an object, or a message saying why not. */
export function parseOutputSchema(text: string): { schema: Record<string, unknown> } | { error: string } {
  if (!text.trim()) return { schema: {} };
  if (text.length > MAX_OUTPUT_SCHEMA_CHARS) return { error: `The schema is over ${MAX_OUTPUT_SCHEMA_CHARS} characters.` };
  try {
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return { error: "The schema must be a JSON object." };
    return { schema: parsed as Record<string, unknown> };
  } catch {
    return { error: "The schema is not valid JSON." };
  }
}

/** The form's step that holds a field the API names (`triggers.0`, `git_repos`). */
export function stepOfField(field: string): MissionStep | null {
  const name = field.split(".")[0];
  if (name === "triggers") return "when";
  if (name === "deliveries") return "deliver";
  if (["instructions", "git_repos", "git_branch", "github_write", "pre_checks"].includes(name)) return "task";
  if (["agent_id", "mode", "permission_mode", "model_tier", "sandbox_type", "network_access", "auto_fix", "caller_servers"].includes(name)) return "agent";
  return null;
}

/** The stored secrets of a mission's callers, as the rotation route names them. */
export function callerSecrets(mission: Pick<MissionBody, "triggers">): ("inbound" | "inbound_url")[] {
  const modes = new Set(mission.triggers.filter((t) => CALLED_SOURCES.has(t.source)).map((t) => t.access.mode));
  return [...(modes.has("signature") ? (["inbound"] as const) : []), ...(modes.has("url_secret") ? (["inbound_url"] as const) : [])];
}

export interface CallSecrets {
  inbound?: string;
  inbound_url?: string;
}

/** Shell commands that call one of the mission's triggers the way its access asks for. */
export function callExample(mission: Mission, source: "webhook" | "live", origin: string, secrets: CallSecrets = {}): string {
  const mode = mission.triggers.find((t) => t.source === source)?.access.mode ?? "signature";
  const path = (source === "live" ? mission.live_path : mission.inbound_path) ?? "";
  const about: Record<string, unknown> = { text: "What this run is about" };
  const credentials = Object.fromEntries(mission.caller_servers.map((s) => [s.server_id, { Authorization: "Bearer ..." }]));
  const enveloped = source === "live" || mission.caller_servers.length > 0;
  const body = JSON.stringify(
    enveloped ? { input: about, ...(source === "live" ? { tools: [] } : {}), ...(mission.caller_servers.length ? { credentials } : {}) } : about,
  );
  const url = mode === "url_secret" ? `${origin}${path}/${secrets.inbound_url ?? "<secret>"}` : `${origin}${path}`;
  const lines = [
    ...(mode === "signature" ? [`SECRET='${secrets.inbound ?? "<secret>"}'`] : []),
    `BODY='${body}'`,
    ...(mode === "signature"
      ? ["TS=$(date +%s)", `SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')`]
      : []),
    `curl -X POST '${url}' \\`,
    "  -H 'Content-Type: application/json' \\",
    ...(mode === "signature" ? ['  -H "X-Majordome-Timestamp: $TS" \\', '  -H "X-Majordome-Signature: sha256=$SIG" \\'] : []),
    ...(mode === "member" ? ['  -H "Authorization: Bearer $MAJORDOME_TOKEN" \\'] : []),
    '  -d "$BODY"',
  ];
  if (source === "webhook") return lines.join("\n");
  return [
    ...lines,
    "",
    "# It answers a ticket. Within a minute, connect a WebSocket to",
    `#   ${origin.replace(/^http/, "ws")}/v1/live/connect`,
    '# and send {"type": "start", "ticket": "..."}',
  ].join("\n");
}
