"""External harnesses: the official Claude Code and Codex CLIs as an agent's loop.

An agent whose ``harness`` is set runs each turn through the vendor's own command-line agent
instead of the platform's ReAct loop. Everything around the turn stays the same: the turn
engine, its events, human gates, Slack and missions reach the harness through
``AgentOrchestratorProtocol`` and receive the same ``AgentEvent``s. Platform tools and the
agent's MCP servers reach the CLI through one MCP server (``HARNESS_MCP_SERVER``) tunnelled to
the turn's tool registry, so gates, guidance and redaction apply as they do for the native loop.

The CLI runs under a small supervisor (``majordome-harness``) that multiplexes three streams on one
stdio channel: the CLI's own protocol, the MCP tunnel and control frames. A credential reaches
the CLI on a file descriptor (Claude Code) or over its stdin (Codex), never in an environment
variable, so the commands the agent runs cannot read it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypedDict

from specifications.interfaces.sandbox import ProcessChannel

HarnessKind = Literal["claude_code", "codex"]
HarnessAuth = Literal["subscription", "api_key", "subscription_then_api_key"]
HarnessHostKind = Literal["sandbox", "runner", "runner_then_sandbox"]
HarnessFallback = Literal["refuse", "native"]

HARNESS_KINDS: tuple[HarnessKind, ...] = ("claude_code", "codex")
HARNESS_AUTH_MODES: tuple[HarnessAuth, ...] = (
    "subscription",
    "api_key",
    "subscription_then_api_key",
)
HARNESS_HOSTS: tuple[HarnessHostKind, ...] = ("sandbox", "runner", "runner_then_sandbox")
HARNESS_FALLBACKS: tuple[HarnessFallback, ...] = ("refuse", "native")

# The provider whose credentials pay for each harness.
HARNESS_PROVIDERS: Mapping[str, str] = {"claude_code": "anthropic", "codex": "openai"}
HARNESS_TITLES: Mapping[str, str] = {"claude_code": "Claude Code", "codex": "Codex"}

# Bumped whenever the responsibility notice a member accepts changes: they are asked again.
HARNESS_TERMS_VERSION = "2026-12-01"

# Where the tools image is mounted read-only in a sandbox, and the supervisor inside it.
HARNESS_TOOLS_DIR = "/opt/majordome-harness"
HARNESS_SUPERVISOR = f"{HARNESS_TOOLS_DIR}/bin/majordome-harness"
# The harness's own state (sessions, settings, skills) on the session volume. ``.majordome/`` is
# git-ignored globally, so no repository ever sees it. Never holds a secret.
HARNESS_HOME_DIR = "/workspace/.majordome/harness"

# The one MCP server the CLI is given, and the tool it calls for every permission decision.
HARNESS_MCP_SERVER = "majordome"
HARNESS_APPROVAL_TOOL = "approve"
HARNESS_APPROVAL_TOOL_FULL = f"mcp__{HARNESS_MCP_SERVER}__{HARNESS_APPROVAL_TOOL}"

# Platform tools the bridge offers the CLI: only what a CLI lacks. Its own file, shell, search
# and web tools stay; Majordome's would duplicate them.
HARNESS_PLATFORM_TOOLS: tuple[str, ...] = (
    "remember",
    "recall",
    "forget",
    "kb_search",
    "ask_question",
    "request_approval",
    "wait_for",
    "propose_change",
    "list_my_proposals",
    "clone_repository",
    "set_active_repository",
    "git_push",
    "git_open_pr",
    "github_find_repositories",
    "github_read_file",
    "github_issues",
    "github_pull_request",
    "github_actions",
    "github_watch",
    "github_unwatch",
    "github_releases",
    "github_search",
    "github_api",
    "forge_change_request",
    "forge_ci",
    "forge_issues",
    "forge_read_file",
    "create_artifact",
    "update_artifact",
    "read_artifact",
    "list_artifacts",
    "deliver",
    "process_start",
    "process_list",
    "process_output",
    "process_stop",
    "process_wait",
    "execute_skill",
    "session_rename",
    "update_task_checklist",
    "agent_sessions_list",
    "agent_session_read",
    "browser_inspect",
    "browser_session",
)

_CLI_DOES_IT = "the CLI's own shell, file, search and web tools do it"
_CLI_SUBAGENTS = "the CLI runs its own subagents; the platform's roles are not used"
_CLI_LOADS = "the CLI loads its own tools and does its own reasoning"
_CLI_ENVIRONMENT = "it sets variables for the platform's shell, which the CLI does not use"

# Every built-in platform tool a harness turn does not offer, with the reason (a test holds the
# tool catalogue to this list and ``HARNESS_PLATFORM_TOOLS``).
HARNESS_EXCLUDED_TOOLS: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "file_read",
            "file_write",
            "file_edit",
            "apply_patch",
            "list_dir",
            "grep_search",
            "glob_files",
            "code_search",
            "bash_exec",
            "package_manager",
            "run_tests",
            "lint",
            "typecheck",
            "build",
            "git_status",
            "git_diff",
            "git_log",
            "git_commit",
            "git_branch",
            "git_checkpoint",
            "git_revert",
            "git_status_all",
            "repo_foreach",
            "workspace_status",
            "web_fetch",
            "web_search",
        ),
        _CLI_DOES_IT,
    ),
    **dict.fromkeys(("search_tools", "load_tools", "load_guidance", "think"), _CLI_LOADS),
    **dict.fromkeys(
        (
            "delegate_subagent",
            "delegate_subagents_parallel",
            "subagent_status",
            "subagent_cancel",
            "merge_subagent_branch",
        ),
        _CLI_SUBAGENTS,
    ),
    **dict.fromkeys(("env_set", "env_unset", "env_list"), _CLI_ENVIRONMENT),
    "view_image": "the CLI opens images itself",
    "enter_plan_mode": "plan mode is the session's permission mode",
    "exit_plan_mode": "Claude Code's own plan approval asks you; Codex cannot leave plan mode",
}

# Excluded tools nothing on the CLI's side stands in for: the agent editor warns about them.
HARNESS_MISSING_TOOLS: tuple[str, ...] = tuple(
    name
    for name, reason in HARNESS_EXCLUDED_TOOLS.items()
    if reason in (_CLI_SUBAGENTS, _CLI_ENVIRONMENT)
)

# What an agent gives up on each runtime, as the agent editor and the documentation say it.
_HARNESS_LIMITS: tuple[str, ...] = (
    "The Model section (model, temperature, reasoning effort) applies to Majordome's loop only.",
    "Majordome's subagent roles are not used: the program runs its own subagents.",
    "Environment variables set with env_set do not reach the program's shell.",
    "No Changes entry for files changed by shell commands.",
)
HARNESS_LIMITS: Mapping[str, tuple[str, ...]] = {
    "claude_code": (
        *_HARNESS_LIMITS,
        "A post_tool hook's failure on the program's own tools reaches it as a message, "
        "after the step.",
    ),
    "codex": (
        *_HARNESS_LIMITS,
        "Codex runs its own read-only commands (ls, cat, grep...) and web searches without "
        "asking, so hooks and approvals do not see them.",
        "Plan mode stays read-only: change the session's permission mode to go on.",
        "A tool list without file_read still lets the shell read files.",
    ),
}

# Supervisor frames are newline-delimited JSON. A CLI line (a whole tool result) can be large,
# so a frame may be up to this; a longer one is dropped and reported, never cut (cut JSON is
# unreadable). What reaches the model or the cockpit is clamped later, by the adapter.
MAX_FRAME_BYTES = 32 * 1024 * 1024
# A new thread (a lost one, or one after native turns) starts with at most this much of the
# session's conversation, newest first.
MAX_SEED_TRANSCRIPT_CHARS = 20_000
# What the supervisor keeps of the CLI's stderr for a failure report.
MAX_STDERR_CHARS = 8_000

# ``error_kind`` values a harness turn may end with (``error`` events, turn error cards).
HARNESS_ERROR_KINDS: tuple[str, ...] = (
    "harness_auth",
    "harness_unavailable",
    "harness_limit",
    "model_not_allowed",
)


@dataclass(frozen=True)
class HarnessSpec:
    """How an agent runs through an external harness (``agent_personas.harness``)."""

    kind: HarnessKind
    auth: HarnessAuth = "subscription"
    host: HarnessHostKind = "sandbox"
    # An alias (``sonnet``) or a full id (``claude-sonnet-5-5``); empty: the catalogue default.
    model: str = ""
    reasoning_effort: str | None = None
    fallback: HarnessFallback = "refuse"

    @property
    def serves_one_member(self) -> bool:
        """It runs on a member's machine or plan: for that member, and nobody else's words."""
        return self.host == "runner" or self.auth == "subscription"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "auth": self.auth,
            "host": self.host,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "fallback": self.fallback,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> HarnessSpec | None:
        """The spec a stored mapping describes; ``None`` for none or one that is invalid."""
        if not raw or harness_spec_problem(raw) is not None:
            return None
        effort = raw.get("reasoning_effort")
        return cls(
            kind=raw["kind"],
            auth=raw.get("auth") or "subscription",
            host=raw.get("host") or "sandbox",
            model=str(raw.get("model") or ""),
            reasoning_effort=str(effort) if effort else None,
            fallback=raw.get("fallback") or "refuse",
        )


def harness_spec_problem(raw: Mapping[str, Any]) -> str | None:
    """Why ``raw`` is not a valid harness spec, or ``None``."""
    checks: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
        ("kind", HARNESS_KINDS, None),
        ("auth", HARNESS_AUTH_MODES, "subscription"),
        ("host", HARNESS_HOSTS, "sandbox"),
        ("fallback", HARNESS_FALLBACKS, "refuse"),
    )
    for key, allowed, default in checks:
        value = raw.get(key) or default
        if value not in allowed:
            return f"'{key}' must be one of {', '.join(allowed)} (got {value!r})."
    if (
        raw.get("auth") in ("subscription", "subscription_then_api_key")
        and raw.get("kind") == "codex"
    ):
        if (raw.get("host") or "sandbox") == "sandbox":
            return (
                "A Codex subscription can only run on the member's runner: OpenAI does not "
                "permit signing in to ChatGPT through a hosted service."
            )
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or len(model) > 120):
        return "'model' must be a model alias or id of at most 120 characters."
    return None


@dataclass(frozen=True)
class HarnessCredential:
    """What pays for a harness turn. The secret never reaches an environment, a log or a file."""

    # ``subscription``: an OAuth token (``claude setup-token``); ``api_key``: a provider key.
    kind: Literal["subscription", "api_key"]
    provider: str
    secret: str = field(repr=False)
    fingerprint: str = ""
    credential_id: str | None = None
    # Whose key pays, as the usage ledger records it ("user", "org", "team", "agent", "platform").
    key_source: str = "user"


@dataclass(frozen=True)
class HarnessFile:
    """A file the harness engine writes before starting the CLI (never a secret)."""

    path: str
    content: str
    executable: bool = False


@dataclass(frozen=True)
class HarnessLaunch:
    """Everything the platform resolved for one harness turn (``TurnCallbacks.harness_launch``)."""

    spec: HarnessSpec
    # The full model id the CLI is started with, and every id the organization allows: any other
    # model reported by the CLI stops the turn.
    model: str
    allowed_models: tuple[str, ...]
    # ``None``: the CLI uses the sign-in already on its host (a member's runner).
    credential: HarnessCredential | None
    # Persona and the platform's harness preamble: stable for the session (the CLI snapshots it).
    instructions: str
    # Per-turn context (recalled memories, repository instructions, GitHub activity), sent in
    # front of the person's message, never in the system prompt.
    context_note: str = ""
    # The conversation the CLI's thread has not seen (all of it for a new thread, the native
    # turns since otherwise), bounded and newest first; empty when the thread is up to date.
    seed_transcript: str = ""
    small_model: str = ""
    # The CLI's thread to resume, when the session has one for this harness.
    thread_id: str | None = None
    # How many platform turns have run on that thread, on any replica: a warm CLI that missed
    # one holds a stale conversation and is not reused.
    thread_turns: int = 0
    # The whole conversation, bounded like ``seed_transcript``: what a new thread starts with
    # when the CLI no longer has the one to resume.
    transcript: str = ""
    # The session's checklist, which the CLI's task tools go on changing.
    checklist: tuple[Mapping[str, Any], ...] = ()
    # Organization hooks or always-gated tools apply: the CLI asks before every call, those it
    # would run without asking included.
    gate_every_call: bool = False
    # The CLI reads no instructions file it finds in a checkout: the turn reviews a change, and is
    # given the base branch's in its context.
    ignores_checkout_instructions: bool = False
    # Skills and any other files to write under the harness home before starting.
    files: tuple[HarnessFile, ...] = ()
    home: str = HARNESS_HOME_DIR
    workdir: str = "/workspace"
    tools_dir: str = HARNESS_TOOLS_DIR
    # Where the CLI runs; ``None``: the session's sandbox, through the turn's driver.
    host: HarnessHostProtocol | None = None
    # A spend ceiling the CLI enforces itself on API-key turns (Claude Code ``--max-budget-usd``).
    max_budget_usd: float | None = None
    # The CLI's built-in tools the agent may not use (its tool list, mapped to CLI names).
    disallowed_cli_tools: tuple[str, ...] = ()
    # Identifies the configuration a warm process was started with: a change restarts it.
    digest: str = ""
    # For the usage ledger and the trace.
    cli_version: str = ""
    # The platform's tools answer to the CLI only (``MAJORDOME_HARNESS_MCP_PEER_CHECK``).
    mcp_peer_check: bool = True
    # The only member whose words may reach this CLI ("": anyone who writes in the session):
    # the owner of the runner or of the subscription it runs on.
    sole_author: str = ""


class HarnessUnavailableError(Exception):
    """The harness cannot run this turn: no credential, quota spent, host offline, model refused."""

    def __init__(self, error_kind: str, message: str, *, resets_at: int | None = None) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.resets_at = resets_at


class QuotaWindow(TypedDict, total=False):
    """One rate-limit window of a subscription (five hours, seven days, a model's week)."""

    utilization: float  # 0..100
    resets_at: int  # epoch seconds
    status: str  # "allowed", "allowed_warning", "rejected"


class HarnessQuota(TypedDict, total=False):
    """What a subscription has left, as its CLI last reported it."""

    plan: str
    windows: dict[str, QuotaWindow]
    overage: str
    expires_at: str
    as_of: int


class SupervisorFrame(TypedDict, total=False):
    """One newline-delimited JSON frame between the harness engine and the supervisor.

    To the supervisor: ``secret`` (``value``, once, before ``start``), ``start`` (``argv``,
    ``env``, ``cwd``, ``secret_fd_env``: the variable that names the pipe holding the secret,
    ``mcp_socket``, ``mcp_any_peer`` to take any connection to it), ``stdin`` (``data``: one line for the CLI), ``eof`` (close the CLI's
    stdin), ``signal`` (``name``: ``INT``, ``TERM`` or ``KILL``), ``mcp`` (``conn``, ``data``:
    a JSON-RPC message for the CLI's MCP client) and ``close``.
    From the supervisor: ``ready`` (``version``), ``cli`` (``data``: one line the CLI wrote),
    ``stderr`` (``data``), ``mcp_open`` / ``mcp`` / ``mcp_close`` (``conn``), ``mcp_refused``
    (``reason``: a connection that got no tools), ``exit`` (``code``) and ``error``
    (``message``).
    """

    t: str
    data: str
    conn: int
    argv: list[str]
    env: dict[str, str]
    cwd: str
    secret_fd_env: str
    mcp_socket: str
    mcp_any_peer: bool
    reason: str
    value: str
    name: str
    code: int
    message: str
    version: str


class HarnessHostProtocol(Protocol):
    """Where a harness CLI runs: the session's sandbox or a member's runner."""

    name: str

    async def prepare(self, session_id: str) -> None:
        """Make sure the host can run the CLI now (start the sandbox, reach the runner)."""
        ...

    async def write_file(
        self, session_id: str, path: str, content: str, executable: bool = False
    ) -> None:
        """Write a file the CLI reads (settings, skills); never a secret."""
        ...

    async def remove_folder(self, session_id: str, path: str) -> None:
        """Remove a folder of the harness home and all it holds; raise when it cannot."""
        ...

    async def open(
        self, session_id: str, argv: list[str], env: dict[str, str], workdir: str
    ) -> ProcessChannel:
        """Start the supervisor and hand back its stdio channel."""
        ...
