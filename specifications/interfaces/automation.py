"""Automation contracts: missions, the events that start them, and where their results go.

A **mission** is an agent run the platform starts on its own: *when* (one to three triggers: a
cron schedule, a forge or tracker event, an inbound webhook of its own, or a person pressing
*Run now*), *who* (an agent, permission mode, model tier, sandbox type), *what* (instructions, the
repositories to work in, and whether it may change anything on GitHub) and *where the result
goes* (deliveries). It is owned like any object (a member, a team or the
organization). Every source is parsed into one ``TriggerEvent``; ``matches`` decides whether a
mission's trigger takes it, so no source has rules of its own. A trigger on an event (not a
schedule) may wait ``delay_minutes`` before its run starts, so the run sees what happened after
the event (an hour of logs after a deploy); the waiting run is kept until it is due.

A trigger that is called (``CALLED_SOURCES``) says who may call it (``TriggerAccess``). The run
still acts as the mission, never as its caller, who is only recorded as the event's ``actor``.

A ``caller`` delivery hands the result back to whoever started the run: it is kept with the run and
read through the API, and nothing is sent.

A **delivery** is published by the platform after the run, never by the agent: the agent hands
its result to the ``deliver`` tool, checked against the delivery's schema
(``delivery_schema``), and the platform posts it with the mission's own rights. The exception is
``pull_request``: the agent opens it during the run (it needs ``github_write``), and the platform
only checks that the run did. A delivery marked ``optional`` may be left out when the run has
nothing to report; the run still succeeds. A run is always a session too, which is the audit
trail of what it did.

A ``github_check`` delivery is a GitHub check run on the pull request's head commit, which a
ruleset can require: the platform opens it ``in_progress`` when the run starts and completes it
with the agent's verdict. It fails closed: a run that fails, is cancelled or ends without a
verdict completes it as ``failure``, and so does a failed **pre-check** (``PreCheck``), a command
of the mission's own the platform runs in the run's sandbox on the pull request's head before the
agent's first step, whatever the agent concludes.

An **outbound webhook** is an organization's URL that receives signed reports of turn and pull
request outcomes, and of turns that wait for a person (``OUTBOUND_EVENTS``), whatever started them.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from specifications.interfaces.live import LiveOptions

HOST_KINDS: tuple[str, ...] = ("github", "gitlab", "bitbucket")

TRIGGER_SOURCES: tuple[str, ...] = (
    "github_issue_label",
    "github_issue_comment",
    "github_pr",
    "github_pr_review_comment",
    "github_workflow_failed",
    "gitlab_issue_label",
    "gitlab_mr",
    "gitlab_note",
    "gitlab_pipeline_failed",
    "bitbucket_pr",
    "bitbucket_comment",
    "bitbucket_pipeline_failed",
    "schedule",
    "webhook",
    "live",
    "api",
    "jira_issue",
    "linear_issue",
)
# Sources a mission's trigger names nothing else for: they fire for the mission itself.
OWN_SOURCES = frozenset({"schedule", "webhook", "live", "api"})
# A run whose caller stays connected (``specifications.interfaces.live``).
LIVE_SOURCE = "live"
MAX_TRIGGERS = 3
# ``work``: do the task the event describes. ``review``: review the pull request (only for pull
# request sources); its result is a review, delivered by the platform.
MISSION_MODES: tuple[str, ...] = ("work", "review")
REVIEW_SOURCES = frozenset({"github_pr", "gitlab_mr", "bitbucket_pr"})
COMMENT_SOURCES = frozenset(
    {"github_issue_comment", "github_pr_review_comment", "gitlab_note", "bitbucket_comment"}
)
# Ends every comment the platform posts on a forge, and is not rendered there (a link reference
# definition, which GitHub, GitLab and Bitbucket all hide). A comment that has it asks for nothing:
# the account that posted it is often a member's own, so its author cannot tell, and a mission
# whose comment started it again would not end.
PLATFORM_COMMENT_MARKER = "[//]: # (majordome-agent)"
# On a line of its own: quoted (``> ...``), it is somebody's reply about the comment.
_PLATFORM_COMMENT = re.compile(rf"^{re.escape(PLATFORM_COMMENT_MARKER)}[ \t\r]*$", re.MULTILINE)


def marked_comment(text: str) -> str:
    """``text`` as the platform posts it."""
    if not text.strip() or is_platform_comment(text):
        return text
    return f"{text}\n\n{PLATFORM_COMMENT_MARKER}"


def is_platform_comment(text: str) -> bool:
    return _PLATFORM_COMMENT.search(text) is not None


def unmarked_comment(text: str) -> str:
    return _PLATFORM_COMMENT.sub("", text).rstrip()


# Events about a pull or merge request or an issue: what a review or a comment is posted on.
ITEM_SOURCES = REVIEW_SOURCES | COMMENT_SOURCES | {"github_issue_label", "gitlab_issue_label"}
CI_SOURCES = frozenset(
    {"github_workflow_failed", "gitlab_pipeline_failed", "bitbucket_pipeline_failed"}
)


def forge_of_source(source: str) -> str:
    """The forge an event comes from (``git_host.HOST_KINDS``), or "" for any other source."""
    kind = source.split("_", 1)[0]
    return kind if kind in HOST_KINDS else ""


MODEL_TIERS: tuple[str, ...] = ("", "fast", "default", "frontier")

OUTBOUND_EVENTS: tuple[str, ...] = (
    "turn.completed",
    "turn.failed",
    "turn.cancelled",
    "turn.needs_input",
    "pr.opened",
    "budget.blocked",
)


@dataclass(frozen=True)
class TriggerFilter:
    """Which events of a source a trigger takes; an empty list takes any."""

    # ``owner/name`` glob patterns (``acme/*``).
    repositories: tuple[str, ...] = ()
    # Any of these labels (issue or pull request labels; Jira and Linear labels).
    labels: tuple[str, ...] = ()
    # Branch glob patterns (the pull request's head branch, or the failed run's branch).
    branches: tuple[str, ...] = ()
    # Any of these repository topics (GitHub only: an event from a source without topics never
    # passes a topic filter).
    topics: tuple[str, ...] = ()


# Who may call a trigger that has an address of its own (``CALLED_SOURCES``). ``signature``: a
# caller that signs each call with the mission's secret. ``url_secret``: whoever holds the address
# (for senders that cannot sign). ``member``: a member of the organization, by API token.
AccessMode = Literal["signature", "url_secret", "member"]
ACCESS_MODES: tuple[AccessMode, ...] = ("signature", "url_secret", "member")
CALLED_SOURCES = frozenset({"webhook", LIVE_SOURCE})
MAX_IP_RANGES = 50
MAX_CALLER_SERVERS = 5
MAX_ACCESS_SUBJECTS = 100


@dataclass(frozen=True)
class TriggerAccess:
    """Who may call the trigger. ``ip_ranges`` narrows any mode; the lists narrow ``member``."""

    mode: AccessMode = "signature"
    # CIDR ranges the call must come from (its real address, read behind trusted proxies only);
    # empty: from anywhere.
    ip_ranges: tuple[str, ...] = ()
    # ``member``: these members, and the members of these teams; both empty: any member who may
    # write. Read at each call, so leaving a team ends the right at once.
    users: tuple[str, ...] = ()
    teams: tuple[str, ...] = ()


@dataclass(frozen=True)
class MissionTrigger:
    """One way a mission starts: a source and the filter its events must pass."""

    source: str
    filter: TriggerFilter = field(default_factory=TriggerFilter)
    # Called sources only (``CALLED_SOURCES``).
    access: TriggerAccess = field(default_factory=TriggerAccess)
    # ``schedule``: a five-field cron expression, read in ``timezone``.
    schedule: str = ""
    timezone: str = "UTC"
    # Events only (``DELAYABLE_SOURCES``): minutes between the event and the start of its run.
    delay_minutes: int = 0
    # ``live`` only.
    live: LiveOptions = field(default_factory=LiveOptions)


# A schedule already says when it runs, Run now means now and a live caller is there: every other
# source may wait.
DELAYABLE_SOURCES = frozenset(
    s for s in TRIGGER_SOURCES if s not in ("schedule", "api", LIVE_SOURCE)
)
MAX_TRIGGER_DELAY_MINUTES = 24 * 60
# Runs waiting for their delay, per mission: a burst of events must not pile up unbounded.
MAX_DELAYED_RUNS_PER_MISSION = 50
# Runs waiting for another run of their mission to end, per mission.
MAX_QUEUED_RUNS_PER_MISSION = 500


# A pull request pointed at another base branch (``TriggerEvent.action``): the commit is the same,
# what it would merge is not. Only a mission that gates the merge takes it (``event_for``).
BASE_CHANGED = "base_changed"
# A person asked for the run of an event again (``TriggerEvent.action``): a review reviews the
# commit it already reviewed.
RERUN = "rerun"


def trigger_delay(triggers: tuple[MissionTrigger, ...], event: TriggerEvent) -> int:
    """Seconds the run ``event`` starts waits: the shortest delay of the triggers that take it.
    A changed base waits for nothing: until its run starts, the commit keeps the check it got
    against the old one."""
    if event.action == BASE_CHANGED:
        return 0
    delays = [t.delay_minutes for t in triggers if matches(t, event)]
    return min(delays) * 60 if delays else 0


DeliveryKind = Literal[
    "session",
    "caller",
    "chat",
    "webhook",
    "github_review",
    "github_comment",
    "github_check",
    "pull_request",
]
DELIVERY_KINDS: tuple[DeliveryKind, ...] = (
    "session",
    "caller",
    "chat",
    "webhook",
    "github_review",
    "github_comment",
    "github_check",
    "pull_request",
)
# Deliveries that post on the item the event is about (a pull request, an issue).
ITEM_DELIVERIES = frozenset({"github_review", "github_comment", "github_check"})
# Deliveries whose result follows the mission's own ``output_schema``.
SHAPED_DELIVERIES = frozenset({"webhook", "caller"})
# What starts a run on request: only then is there a caller to hand a result back to.
REQUEST_SOURCES = frozenset({"webhook", LIVE_SOURCE, "api"})
# A check run's name is what a ruleset requires: keep it stable once a ruleset names it.
DEFAULT_CHECK_NAME = "majordome-review"
MAX_CHECK_NAME_CHARS = 100
CHECK_CONCLUSIONS: tuple[str, ...] = ("success", "failure")
MAX_CHECK_TITLE_CHARS = 200
# GitHub takes 65,535 characters; a verdict a person reads stays well under it.
MAX_CHECK_SUMMARY_CHARS = 20000
MAX_DELIVERIES = len(DELIVERY_KINDS)
MAX_OUTPUT_SCHEMA_CHARS = 4000
MAX_REPOSITORIES = 10


@dataclass(frozen=True)
class Delivery:
    """Where a run's result goes. ``session`` is every run's own record and needs nothing."""

    kind: DeliveryKind
    # ``chat``: the Slack bot that posts and the channel it posts in.
    bot_id: str = ""
    channel: str = ""
    # ``webhook``: the https URL the signed result is sent to; its secret stays sealed.
    url: str = ""
    # ``webhook``, ``caller``: the JSON Schema the result must follow (an object); empty:
    # ``{summary}``.
    output_schema: dict[str, Any] = field(default_factory=dict)
    # The run may end without it (nothing to report, no change to propose): it is then skipped,
    # not failed. A required one the run gave nothing for fails: no delivery ever falls back to
    # the run's final answer. A ``github_check`` is never optional.
    optional: bool = False
    # ``github_check``: the check run's name; empty means ``DEFAULT_CHECK_NAME``.
    check_name: str = ""


def check_delivery(mission: Mission | None) -> Delivery | None:
    """The mission's ``github_check`` delivery: one that has it gates pull requests."""
    if mission is None:
        return None
    return next((d for d in mission.deliveries if d.kind == "github_check"), None)


def check_name_of(delivery: Delivery) -> str:
    return delivery.check_name or DEFAULT_CHECK_NAME


@dataclass(frozen=True)
class PreCheck:
    """A command the platform runs in the run's sandbox, in the pull request's repository checked
    out at its head, before the agent's first step. Written by the mission's owner, never taken
    from the pull request. It runs with ``BASE_SHA`` (where the pull request branched off) and
    ``HEAD_SHA`` in its environment; a non-zero exit fails the mission's ``github_check``."""

    name: str
    command: str


MAX_PRE_CHECKS = 5
MAX_PRE_CHECK_NAME_CHARS = 60
MAX_PRE_CHECK_COMMAND_CHARS = 2000
PRE_CHECK_TIMEOUT_SECONDS = 600
# What the agent and the check's summary see of one pre-check's output (head and tail).
MAX_PRE_CHECK_OUTPUT_CHARS = 2000


_TEXT = {"type": "string", "minLength": 1, "maxLength": 20000}
# What a channel shows of a mission's Slack message: the schema refuses more, so the agent
# shortens it instead of the platform cutting it.
MAX_CHAT_CHARS = 1500
_GITHUB_MARKDOWN = "GitHub-flavored Markdown."
# The descriptions are what the agent reads of each output in the ``deliver`` schema: where it is
# posted and in which format. Keep them short, they are sent with every run.
# Files a chat delivery may attach (each read from the run's workspace, at most 10 MB).
MAX_CHAT_FILES = 10
# Slack takes 50 blocks a message; the last one is the platform's own context line.
MAX_CHAT_BLOCKS = 49
NATIVE_SCHEMAS: dict[str, dict[str, Any]] = {
    "chat": {
        "type": "object",
        "description": "A Slack message posted in a channel, under the mission's name.",
        "properties": {
            "text": {
                **_TEXT,
                "maxLength": MAX_CHAT_CHARS,
                "description": "Short Markdown, converted to Slack's format (bold, links, lists, "
                "code; tables become code blocks). Plain sentences for a reader who did not see "
                "the run: lead with the outcome, link what you cite, do not repeat the mission's "
                "name.",
            },
            "files": {
                "type": "array",
                "items": {"type": "string", "maxLength": 1024},
                "maxItems": MAX_CHAT_FILES,
                "description": "Workspace paths of files attached under the message.",
            },
            "blocks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"type": {"type": "string", "minLength": 1}},
                    "required": ["type"],
                },
                "minItems": 1,
                "maxItems": MAX_CHAT_BLOCKS,
                "description": "Slack Block Kit blocks (any type), shown as given instead of "
                "`text`, which stays the notification and what is posted if Slack refuses them. "
                "Only when the instructions ask for a layout. Buttons may only open a `url`.",
            },
        },
        "required": ["text"],
        "additionalProperties": False,
    },
    "github_comment": {
        "type": "object",
        "description": "A comment posted on the issue or pull request the run is about.",
        "properties": {"body": {**_TEXT, "description": _GITHUB_MARKDOWN}},
        "required": ["body"],
        "additionalProperties": False,
    },
    "github_review": {
        "type": "object",
        "description": "One review posted on the pull request, with comments on its lines.",
        "properties": {
            "event": {"enum": ["comment", "approve", "request_changes"]},
            "body": {**_TEXT, "description": _GITHUB_MARKDOWN},
            "comments": {
                "type": "array",
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "minLength": 1},
                        "line": {"type": "integer", "minimum": 1},
                        "body": {**_TEXT, "maxLength": 4000},
                    },
                    "required": ["path", "line", "body"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["event", "body"],
        "additionalProperties": False,
    },
    "github_check": {
        "type": "object",
        "description": "The verdict of the pull request's required check: failure blocks the "
        "merge.",
        "properties": {
            "conclusion": {"enum": list(CHECK_CONCLUSIONS)},
            "title": {
                **_TEXT,
                "maxLength": MAX_CHECK_TITLE_CHARS,
                "description": "One line: the verdict.",
            },
            "summary": {
                **_TEXT,
                "maxLength": MAX_CHECK_SUMMARY_CHARS,
                "description": f"{_GITHUB_MARKDOWN} Each problem, where it is and how to fix it.",
            },
        },
        "required": ["conclusion", "title", "summary"],
        "additionalProperties": False,
    },
}
DEFAULT_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "A JSON result read by a program.",
    "properties": {"summary": {**_TEXT, "description": "Plain text."}},
    "required": ["summary"],
}


def _check_schema(run_id: str) -> dict[str, Any]:
    """The verdict's schema, naming the run it is for: two runs of one pull request share a
    session, and a verdict must never count for a commit another run is reviewing."""
    schema = NATIVE_SCHEMAS["github_check"]
    if not run_id:
        return schema
    run = {"type": "string", "description": f"This run's id, copied exactly: {run_id}"}
    return {
        **schema,
        "properties": {"run": run, **schema["properties"]},
        "required": ["run", *schema["required"]],
    }


def delivery_schema(deliveries: tuple[Delivery, ...], run_id: str = "") -> dict[str, Any] | None:
    """The schema of the ``deliver`` tool's ``output`` for these deliveries: one property per
    delivery that needs a result, named by its kind, required unless the delivery is optional;
    ``None`` when none needs one (session and pull request only)."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for delivery in deliveries:
        if delivery.kind in SHAPED_DELIVERIES:
            properties[delivery.kind] = delivery.output_schema or DEFAULT_RESULT_SCHEMA
        elif delivery.kind == "github_check":
            properties["github_check"] = _check_schema(run_id)
        elif delivery.kind in NATIVE_SCHEMAS:
            properties[delivery.kind] = NATIVE_SCHEMAS[delivery.kind]
        else:
            continue
        if not delivery.optional:
            required.append(delivery.kind)
    if not properties:
        return None
    return {
        "type": "object",
        "properties": properties,
        "required": sorted(required),
        "additionalProperties": False,
    }


@dataclass(frozen=True)
class TriggerEvent:
    """One event from any source, in the terms triggers match on."""

    source: str
    # The source's id for the delivery (GitHub's X-GitHub-Delivery, ...): one session per event,
    # however many replicas receive it.
    delivery_id: str = ""
    # SHA-256 of the signed webhook body: the delivery id is not signed.
    body_digest: str = ""
    repository: str = ""
    # Its https address, on a forge besides GitHub: what the agent clones it by.
    repository_url: str = ""
    # The issue, pull request (merge request) or ticket number; 0 when the event has none.
    number: int = 0
    # A ticket key (Jira ``ABC-12``, Linear ``ENG-3``); empty for repositories.
    key: str = ""
    title: str = ""
    body: str = ""
    labels: tuple[str, ...] = ()
    branch: str = ""
    base_branch: str = ""
    head_sha: str = ""
    # A pull request's base commit, as the forge reported it with the event.
    base_sha: str = ""
    # A GitHub pull request from a branch of the repository itself, whoever or whatever opened it.
    from_repository: bool = False
    # The repository's topics (GitHub), for a trigger's ``topics`` filter.
    topics: tuple[str, ...] = ()
    actor: str = ""
    # The member of the organization who asked for the run (Run now, a trigger members call).
    # Never set from a forge event: its ``actor`` is a login, which may read like a member's id.
    caller_user_id: str = ""
    # A live run's caller's tools, by the names the agent calls them.
    caller_tools: tuple[str, ...] = ()
    url: str = ""
    # The event's own verb ("labeled", "synchronize", "created", ...).
    action: str = ""
    # The forge's installation or project the event came through (maps it to an organization).
    installation_id: int | None = None
    # The author is trusted by the source (a repository insider): only then may it start work.
    trusted: bool = False
    # The forge's id of an author whose access the payload does not say (GitLab): the event is
    # not trusted until the forge's API confirms it.
    unverified_author: str = ""
    # A comment that addresses the agent ("@majordome", "/agent", ...).
    mentions_agent: bool = False
    # How many times a run of this event was postponed because it could not start (a harness's
    # usage or concurrency limit); bounds the retries.
    attempt: int = 0
    # When the platform first took the event (nanoseconds), kept when it is run again later: a
    # review of a head that a later event replaced is not done.
    received_at: int = 0


# ``paused``: the caller of a live run left; it can come back (``LiveOptions.resume_minutes``).
# ``postponed``: the run could not start (a harness limit, a failure); its event waits to start
# again. ``queued``: it waits for another run to end. ``skipped``: its schedule came while the
# previous scheduled run was still working.
MissionRunStatus = Literal[
    "scheduled",
    "queued",
    "running",
    "paused",
    "completed",
    "failed",
    "cancelled",
    "postponed",
    "delivered",
    "delivery_failed",
    "skipped",
]
# A run in one of these works, or will when its caller is back.
OPEN_RUN_STATUSES: tuple[MissionRunStatus, ...] = ("running", "paused")
# How one delivery of a run went; ``skipped``: an optional delivery the run had nothing for.
DeliveryStatus = Literal["delivered", "pending", "failed", "skipped"]


@dataclass(frozen=True)
class SlackBinding:
    """A Slack channel a mission is bound to, by a member of it, from the channel itself.

    Its runs read the channel through ``bot_id`` (a bot in it) even when it is private. A mission
    may hold several (read two private channels, report in a third); when one is private, its
    runs post only to its bound channels.
    """

    channel: str
    bot_id: str
    team_id: str = ""
    name: str = ""
    private: bool = False
    bound_by: str = ""
    bound_at: int = 0


# Bound channels a mission may hold: each is read at every run.
MAX_SLACK_BINDINGS = 10


def confines_posts(bindings: tuple[SlackBinding, ...]) -> frozenset[str] | None:
    """The channels a mission's runs may post to, when a private binding confines them."""
    if any(b.private for b in bindings):
        return frozenset(b.channel for b in bindings)
    return None


@dataclass(frozen=True)
class CallerServer:
    """An MCP server whose credentials each run's caller provides (the headers or variables its
    administrator marked so). Without them a run does not start, or, when they are not
    ``required``, does its work without the server."""

    server_id: str
    required: bool = True


@dataclass
class Mission:
    """A mission as stored. ``scope``/``user_id``/``team_id`` is its owner (ownership.py)."""

    id: str
    org_id: str
    name: str
    instructions: str
    scope: str = "user"
    user_id: str | None = None
    team_id: str | None = None
    triggers: tuple[MissionTrigger, ...] = ()
    deliveries: tuple[Delivery, ...] = (Delivery("session"),)
    # Empty: the owner's default agent (the reviewer for ``review``).
    agent_id: str = ""
    permission_mode: str = ""
    model_tier: str = ""
    sandbox_type: str = ""
    # What the runs' sandboxes reach: empty takes the organization's network access, ``trusted``
    # narrows it to the trusted preset.
    network_access: str = ""
    mode: str = "work"
    # After the run's pull request: wake it on a failed check or a review comment to fix what is
    # clear (bounded by the session's continuation limits).
    auto_fix: bool = False
    # Repositories the run works in (``owner/name``), named to the agent, which clones them; an
    # event's own repository comes first. ``git_branch`` is checked out in the first one.
    git_repos: tuple[str, ...] = ()
    git_branch: str = ""
    # ``review``: every run reviews the whole pull request, not only the commits since the last
    # review (a review that gates the merge judges the whole change).
    full_review: bool = False
    # Run by the platform before the agent's first step of a pull request's run (``PreCheck``).
    pre_checks: tuple[PreCheck, ...] = ()
    # Whether runs may change GitHub (push, open pull requests, write through the GitHub tools).
    # Off, the run reads only, whoever it runs as. A ``pull_request`` delivery and ``auto_fix``
    # need it.
    github_write: bool = False
    # Set only from Slack (``<command> bind``) and removed by an editor; saving a mission keeps it.
    slack_bindings: tuple[SlackBinding, ...] = ()
    # Only a mission that is always started by a caller (``REQUEST_SOURCES``) may have some.
    caller_servers: tuple[CallerServer, ...] = ()
    enabled: bool = True
    # Who its runs are: the owner for a personal mission; a service member of the mission for a
    # team's or the organization's (``mission_<id>``), never the person who triggered it.
    run_as: str = ""
    # The built-in mission: its triggers follow the deployment's label until someone changes them.
    follows_deployment: bool = False
    # Fingerprint of the inbound webhook's signing secret (sealed on the platform).
    webhook_fingerprint: str = ""
    next_run_at: int | None = None
    last_run_at: int | None = None
    last_session_id: str | None = None
    last_status: str | None = None
    created_by: str = ""
    created_at: int = 0
    updated_at: int = 0


@dataclass(frozen=True)
class MissionRun:
    """One run: the event that started it, its session, and how each delivery went."""

    id: str
    org_id: str
    mission_id: str
    session_id: str
    source: str
    title: str = ""
    status: str = "running"
    # [{kind, status, error}] once the run ends (``status``: a ``DeliveryStatus``); a pull request
    # delivery adds its ``url``.
    deliveries: tuple[dict[str, str], ...] = ()
    started_at: int = 0
    finished_at: int | None = None
    # A failed run: what ended its turn (as a person reads it) and its ``TurnErrorKind``.
    error: str | None = None
    error_kind: str | None = None
    # The member who asked for it (``TriggerEvent.caller_user_id``).
    caller_user_id: str = ""
    # What a ``caller`` delivery handed back.
    result: dict[str, Any] | None = None


def _any_glob(value: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(value.lower(), pattern.lower()) for pattern in patterns)


def matches(trigger: MissionTrigger, event: TriggerEvent) -> bool:
    """Whether ``trigger`` takes ``event``: same source, and every filter that is set accepts
    it. An untrusted author never starts work, whatever the filter."""
    if trigger.source != event.source or not event.trusted:
        return False
    if event.source in COMMENT_SOURCES and is_platform_comment(event.body):
        return False
    rules = trigger.filter
    if rules.repositories and not _any_glob(event.repository, rules.repositories):
        return False
    if rules.labels and not {label.lower() for label in event.labels} & {
        label.lower() for label in rules.labels
    }:
        return False
    if rules.branches and not _any_glob(event.branch, rules.branches):
        return False
    if rules.topics and not {t.lower() for t in event.topics} & {t.lower() for t in rules.topics}:
        return False
    # A comment starts work when it addresses the agent, or when the trigger is about a label
    # the item carries (every comment on an ``ai-fix`` issue).
    return event.source not in COMMENT_SOURCES or event.mentions_agent or bool(rules.labels)


def event_for(mission: Mission, event: TriggerEvent) -> TriggerEvent | None:
    """``event`` as ``mission`` takes it, or ``None`` when none of its triggers does.

    A required check that never reports blocks the merge for good, so a mission that gates pull
    requests also takes a bot's (Dependabot, the organization's App) from a branch of the
    repository itself, unless its runs may write to GitHub."""
    if check_delivery(mission) is None:
        if event.action == BASE_CHANGED:
            return None
    elif event.from_repository and not mission.github_write:
        event = replace(event, trusted=True)
    return event if any(matches(t, event) for t in mission.triggers) else None


@dataclass(frozen=True)
class OutboundWebhook:
    id: str
    org_id: str
    url: str
    events: tuple[str, ...]
    # Fingerprint of the signing secret; the secret itself stays sealed on the platform.
    secret_fingerprint: str = ""
    enabled: bool = True
    description: str = ""
