"""Pydantic request and response models for FastAPI endpoints."""

from collections.abc import Sequence
from typing import Any, Literal, Self, cast

from agent_core.guidance import MAX_GUIDANCE_CHARS
from pydantic import BaseModel, Field, model_validator

from specifications.interfaces.agent import DEFAULT_SUBAGENT_COST_USD, DEFAULT_SUBAGENT_INHERIT
from specifications.interfaces.harness import harness_spec_problem

SubagentInherit = Literal["agents_md", "memory", "checklist", "skills"]


class CredentialBindingModel(BaseModel):
    """An agent's own credential for one provider."""

    provider: str = Field(..., min_length=1, max_length=50)
    credential_id: str = Field(..., min_length=1, max_length=64)


class HarnessSpecModel(BaseModel):
    """How an agent runs through an external harness CLI (``HarnessSpec``)."""

    kind: Literal["claude_code", "codex"] = Field(..., description="The CLI: Claude Code or Codex")
    auth: Literal["subscription", "api_key", "subscription_then_api_key"] = Field(
        default="subscription",
        description=(
            "Who pays: the requester's own subscription, an API key, or the subscription then "
            "the requester's API key once its limit is reached"
        ),
    )
    host: Literal["sandbox", "runner", "runner_then_sandbox"] = Field(
        default="sandbox",
        description="Where the CLI runs: the session's sandbox, the requester's runner, or the runner when it is online",
    )
    model: str = Field(
        default="", max_length=120, description="Model alias or id; empty: the CLI's default"
    )
    reasoning_effort: str | None = Field(default=None, description="The CLI's reasoning effort")
    fallback: Literal["refuse", "native"] = Field(
        default="refuse",
        description="When the harness cannot run (no subscription, runner offline): refuse, or run the native loop",
    )

    @model_validator(mode="after")
    def _valid(self) -> "HarnessSpecModel":
        problem = harness_spec_problem(self.model_dump())
        if problem is not None:
            raise ValueError(problem)
        return self


class AgentPersonaModel(BaseModel):
    """Custom Agent Persona configuration."""

    id: str = Field(..., description="Unique persona identifier")
    name: str = Field(..., description="Display name of persona")
    role_title: str = Field(..., description="Role title")
    description: str = Field(default="", description="Detailed persona description")
    system_prompt: str = Field(..., description="Agent system prompt / instructions")
    model: str = Field(default="", description="Model ID; empty inherits the user/org default")
    whitelisted_tools: list[str] = Field(
        default_factory=list, description="List of allowed tool names"
    )
    skill_ids: list[str] = Field(default_factory=list, description="Attached custom skill IDs")
    knowledge_base_ids: list[str] = Field(
        default_factory=list, description="Attached knowledge base IDs"
    )
    scope: str = Field(default="org", description="Owner: 'org', 'team' or 'user'")
    user_id: str | None = Field(default=None, description="Owner user ID for personal agents")
    team_id: str | None = Field(default=None, description="Owning team for team objects")
    built_in: bool = Field(
        default=False,
        description="Shipped with the platform; an administrator can edit it for the organization",
    )
    customized: bool = Field(
        default=False,
        description="A built-in agent whose organization edit is in effect (it can be reset)",
    )
    enabled: bool = Field(
        default=True,
        description="Whether this agent persona is enabled and selectable in the cockpit/sessions",
    )
    icon: str = Field(default="bot", description="Avatar/icon key")
    sandbox_id: str = Field(
        default="",
        description=(
            "Sandbox type the agent's sessions start in when their creator picks none; "
            "empty uses the organization's default"
        ),
    )
    temperature: float | None = Field(
        default=None, ge=0.0, le=2.0, description="Sampling temperature override"
    )
    reasoning_effort: str | None = Field(
        default=None,
        description=(
            "Reasoning effort override: none (off), minimal, low, medium, high, xhigh or max. "
            "An OpenRouter model that does not take the level gets the nearest one it does"
        ),
    )
    max_turns: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description=(
            "Maximum reasoning steps per turn for this agent (0: no limit); empty inherits the "
            "organization's limit, and a value above it is refused"
        ),
    )
    active_tools: list[str] = Field(
        default_factory=list,
        description=(
            "MCP tools sent with every step, by name or pattern (mcp__signoz*__*search*); every "
            "other allowed MCP tool is listed by name and loaded when the agent needs it. The "
            "platform's own tools are always sent"
        ),
    )
    default_permission_mode: str | None = Field(
        default=None,
        description="Default permission mode ('plan', 'ask', 'auto_edit', 'auto', 'bypass'); empty inherits",
    )
    credential_bindings: list[CredentialBindingModel] = Field(
        default_factory=list,
        description=(
            "The agent's own provider credentials: a call on a bound provider uses the bound "
            "credential; administrators bind organization agents, owners their personal ones"
        ),
    )
    strict_binding: bool = Field(
        default=False,
        description="Refuse calls on any provider the agent has no binding for",
    )
    sandbox_enabled: bool = Field(
        default=True,
        description=(
            "Run with a sandbox. Off: no shell, git or workspace tools, and no sandbox is ever "
            "started; file_read, file_write, file_edit and list_dir work on files kept with the "
            "session"
        ),
    )
    reads_agent_sessions: bool = Field(
        default=False,
        description=(
            "Let the agent list and read the other sessions of the organization it answered in "
            "(never direct messages or private threads); every read is audited"
        ),
    )
    proposes_changes: bool = Field(
        default=False,
        description=(
            "Let the agent propose changes to its own instructions and skills; a person who "
            "administers the agent or skill approves, edits or rejects each proposal"
        ),
    )
    harness: HarnessSpecModel | None = Field(
        default=None,
        description=(
            "Run the agent's turns through an external harness (the Claude Code or Codex CLI) "
            "instead of the platform's loop; empty: the platform's loop"
        ),
    )


class AgentLimitsResponse(BaseModel):
    max_turns: int = Field(description="The organization's step limit: the ceiling for an agent")


# What a message made only of files says, to the agent and in the conversation.
FILES_ONLY_MESSAGE = "See the attached files."


def message_text(prompt: str, attachment_ids: Sequence[str]) -> str:
    """What the person wrote, or the words that stand for a message made only of files."""
    if prompt.strip():
        return prompt
    return FILES_ONLY_MESSAGE if attachment_ids else ""


# What a client may name a message with.
MESSAGE_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,64}$"


class CreateSessionRequest(BaseModel):
    """Payload for creating a new mission session."""

    title: str = Field(default="New Session", description="Session title or task name")
    tenant_org_id: str = Field(default="default_org", description="Organization ID")
    tenant_user_id: str = Field(default="dev_user", description="User ID")
    agent_id: str | None = Field(
        default=None,
        description="The session's agent; omitted, the caller's default agent (their own, their "
        "team's, the organization's) when one is set and usable",
    )
    model: str | None = Field(default=None, description="Optional model override")
    mode: Literal["agent", "direct"] = Field(
        default="agent",
        description="'direct' runs the first turn without an agent, on `model` with every tool",
    )
    initial_prompt: str | None = Field(
        default=None, description="Initial prompt to ignite the first turn on creation"
    )
    message_id: str | None = Field(
        default=None,
        pattern=MESSAGE_ID_PATTERN,
        description="Your own id for the first message. Creating again with it returns the session "
        "it made and starts nothing twice, so a request whose answer was lost can be repeated",
    )
    sandbox_id: str | None = Field(
        default=None,
        description="A sandbox from the organization's catalogue (GET /v1/sandboxes); empty "
        "uses the catalogue's default",
    )
    container_image: str | None = Field(
        default=None,
        description="An image from the catalogue; prefer sandbox_id",
    )
    is_shared: bool = Field(
        default=False, description="Whether session is shared with organization"
    )
    collaborators: list[str] = Field(
        default_factory=list, description="List of user IDs with shared access"
    )
    permission_mode: str | None = Field(
        default=None,
        description="Supervision level: plan, ask, auto_edit, auto or bypass (default follows settings)",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Client-settable session metadata (inference_mode, selected_model, agent_id)",
    )


class UpdateSessionRequest(BaseModel):
    """Payload for updating an existing session."""

    title: str | None = Field(default=None, description="Updated session title")
    agent_id: str | None = Field(default=None, description="Updated bound agent persona ID")
    is_shared: bool | None = Field(default=None, description="Updated session sharing status")
    collaborators: list[str] | None = Field(default=None, description="Updated collaborator IDs")
    checklist: list[dict[str, Any]] | None = Field(
        default=None, description="Updated task checklist"
    )
    conversation_history: list[dict[str, Any]] | None = Field(
        default=None, description="Updated conversation messages"
    )
    metadata: dict[str, Any] | None = Field(default=None, description="Metadata updates")


class ShareSessionRequest(BaseModel):
    """Payload for sharing a session across users."""

    is_shared: bool = Field(
        ..., description="Whether session is shared across organization members"
    )
    collaborators: list[str] = Field(
        default_factory=list, description="List of authorized user IDs"
    )


class SessionResponse(BaseModel):
    """Serialized representation of a session record."""

    session_id: str
    tenant_org_id: str
    tenant_user_id: str
    title: str
    source: str
    created_at: int
    updated_at: int
    sandbox_status: str
    agent_id: str | None = None
    container_image: str | None = None
    git_repo: str | None = None
    git_branch: str | None = None
    is_shared: bool = False
    is_processing: bool = False
    collaborators: list[str] = Field(default_factory=list)
    checklist: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    suggested_followup: str | None = Field(
        default=None, description="Predictive next question suggested for the user"
    )
    conversation_history: list[dict[str, Any]] = Field(
        default_factory=list, description="Ordered conversation messages"
    )
    has_older_history: bool = Field(
        default=False, description="True if earlier messages exist before this page"
    )
    total_messages: int | None = Field(
        default=None, description="Total number of messages in the session"
    )
    user_turns_before: int = Field(
        default=0,
        description=(
            "Messages the person sent before the first one returned, so a client numbers the "
            "turns it shows from the start of the conversation"
        ),
    )


class UserTurnRequest(BaseModel):
    """Payload to trigger an autonomous agent ReAct turn."""

    prompt: str = Field(
        default="",
        description="Instruction or steer message for the agent; may be empty when files are "
        "attached",
    )
    delivery: Literal["steer", "queue"] = Field(
        default="steer",
        description=(
            "While a turn of the session runs: 'steer' joins it at its next step, 'queue' runs "
            "after it as a turn of its own. Ignored when no turn runs"
        ),
    )
    message_id: str | None = Field(
        default=None,
        pattern=MESSAGE_ID_PATTERN,
        description="Your own id for this message. Posting it again to the same session does "
        "nothing, so a request whose answer was lost can safely be repeated",
    )
    model: str | None = Field(default=None, description="Override LLM model name")
    agent_id: str | None = Field(
        default=None, description="The agent for this turn; empty keeps the session's"
    )
    mode: Literal["agent", "direct"] | None = Field(
        default=None,
        description="'direct' runs this turn without an agent, on `model` with every tool; "
        "empty keeps the session's mode",
    )
    attachment_ids: list[str] = Field(
        default_factory=list,
        description="Attachment ids to attach to this turn only (never re-sent on later turns)",
    )
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = Field(
        default=None,
        description="Override reasoning effort for this turn ('none', 'minimal', 'low', 'medium', 'high')",
    )

    @model_validator(mode="after")
    def _says_something(self) -> Self:
        self.prompt = message_text(self.prompt, self.attachment_ids)
        if not self.prompt:
            raise ValueError("Write a message or attach a file")
        return self


class AnswerQuestionRequest(BaseModel):
    """Payload answering an in-stream interactive decision card."""

    selected_options: list[str] = Field(..., description="Selected options from choices")
    custom_text: str | None = Field(
        default=None, description="Optional custom user clarification text"
    )


class ApprovalRequestModel(BaseModel):
    """Payload approving or denying a decision gate."""

    approved: bool = Field(..., description="True if approved, False if denied")
    remember: Literal["session", "repository"] | None = Field(
        default=None,
        description=(
            "With approved: also allow later calls without asking: 'session' (this tool in this "
            "session) or 'repository' (this command in this repository, in all your sessions). "
            "Only a scope the approval offered (remember_options) is saved."
        ),
    )


class UpdateUserSettingsRequest(BaseModel):
    """Payload to update user-specific overrides for a domain."""

    overrides: dict[str, Any] = Field(..., description="Map of key-value user overrides")


class UpdateOrgSettingsRequest(BaseModel):
    """Payload to update organization defaults and locked keys for a domain."""

    config: dict[str, Any] = Field(..., description="Organization default settings")
    locked_keys: list[str] = Field(
        default_factory=list, description="Keys that users are prohibited from overriding"
    )
    base_config: dict[str, Any] | None = Field(
        None,
        description=(
            "The values the form showed. With it, only what differs from them is saved, so two "
            "people saving at once keep both changes; without it the domain is replaced"
        ),
    )
    base_locked_keys: list[str] | None = Field(None, description="The locks the form showed")


class CleanupSessionsRequest(BaseModel):
    """Which of the organization's sessions to delete."""

    idle_days: int = Field(..., ge=1, le=36_500, description="Unused for at least this many days")
    include_shared: bool = Field(
        default=False,
        description="Shared sessions too: those opened to others, and the threads of chats",
    )


class CleanupSessionsResponse(BaseModel):
    status: str = "ok"
    cleaned_sessions: int = Field(..., description="Sessions deleted by this call")


class ResetSessionsResponse(BaseModel):
    """Response payload after resetting and creating a clean session."""

    status: str = "ok"
    deleted_count: int
    new_session: SessionResponse


class McpHeaderInput(BaseModel):
    name: str = Field(..., description="Header key")
    value: str | None = Field(
        default=None,
        description=(
            "Header value (or secret token to encrypt). When editing a registered server, "
            "null keeps the stored value and an empty string clears it."
        ),
    )
    is_secret: bool = Field(default=False, description="Whether this header is a write-only secret")
    member_override: bool = Field(
        default=False,
        description=(
            "Command servers only: each member may set their own value for this variable. "
            "An empty value then means the server is usable only by members who set one."
        ),
    )
    caller_provided: bool = Field(
        default=False,
        description=(
            "Whoever starts a mission's run provides the value, for that run only: none is kept "
            "here, and nothing but such a run is offered the server."
        ),
    )


class McpAuthInput(BaseModel):
    auth_type: str = Field(
        default="none", description="none, api_key, bearer, custom_headers, oauth2, basic"
    )
    api_key: str | None = Field(
        default=None, description="Cleartext API key/token (will be encrypted immediately)"
    )
    header_name: str | None = Field(default="Authorization", description="Header name for token")
    header_prefix: str | None = Field(default="Bearer", description="Prefix (Bearer, etc.)")
    headers: list[McpHeaderInput] = Field(default_factory=list, description="Custom headers")
    oauth_authorization_url: str | None = None
    oauth_token_url: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    oauth_scopes: list[str] = Field(default_factory=list)
    oauth_mode: str = Field(
        default="org",
        pattern="^(org|member)$",
        description=(
            "'org': administrators connect one shared account. 'member': every member connects "
            "their own account to this organization server."
        ),
    )
    basic_username: str | None = None
    basic_password: str | None = None
    install_command: str | None = Field(
        default=None,
        description=(
            "Command servers only: a script that installs the program the command runs, executed "
            "once on the MCP runner (for example downloading a release binary)."
        ),
    )


class McpToolItem(BaseModel):
    name: str
    description: str = ""
    parameters_summary: str | None = None
    input_schema: dict[str, Any] | None = Field(
        default=None,
        description="The tool's JSON input schema: stored so a command server is offered "
        "without starting it (left out of server listings)",
    )
    fingerprint: str | None = Field(
        default=None, description="Of the tool as the server listed it (left out of listings)"
    )
    annotations: dict[str, bool] | None = Field(
        default=None, description="What the server declares of the tool (left out of listings)"
    )


class ValidateMcpServerRequest(BaseModel):
    id: str | None = Field(
        default=None,
        description="A registered server being edited: secrets left out of `auth` are kept.",
    )
    transport: str = "stdio"
    endpoint_or_command: str
    scope: str = "org"
    auth: McpAuthInput = Field(default_factory=McpAuthInput)


class ValidateMcpServerResponse(BaseModel):
    valid: bool
    status: str
    tools: list[McpToolItem] = Field(default_factory=list)
    error: str | None = None
    instructions: str = Field(
        default="",
        description=(
            "The usage instructions the server gave when the connection was opened (MCP "
            "`instructions`), to start the agent guidance from; empty when it gave none"
        ),
    )
    sign_in: str | None = Field(
        default=None,
        description="The server asks for an account: 'automatic' (sign in after saving, nothing "
        "to set up) or 'needs_client' (the provider needs an OAuth app created by hand)",
    )


class McpRunnerStatus(BaseModel):
    """Whether command (stdio) MCP servers can run on this installation."""

    configured: bool = Field(..., description="An MCP runner is part of this deployment")
    available: bool = Field(..., description="The runner answered a health check just now")
    detail: str = ""


class McpChangedTool(BaseModel):
    """A tool that no longer says what was accepted."""

    name: str
    description: str = Field(..., description="What it says now")
    parameters: str = Field(..., description="Its parameters now, as JSON schema")
    fingerprint: str = Field(..., description="Sent back to accept exactly this version")


class McpToolChanges(BaseModel):
    """How a server's tools differ from the ones accepted."""

    changed: list[McpChangedTool] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)


class AcceptMcpToolChanges(BaseModel):
    changed: dict[str, str] = Field(
        default_factory=dict,
        description="Tool name to the fingerprint seen, for each changed tool to accept",
    )


class McpServerResponseModel(BaseModel):
    id: str
    name: str
    description: str = ""
    transport: str = "stdio"
    endpoint_or_command: str
    guidance: str = ""
    auth_type: str = "none"
    scope: str = "org"
    user_id: str | None = None
    team_id: str | None = None
    is_builtin: bool = False
    status: str = "connected"
    tools_count: int = 0
    last_probed: str = ""
    tools: list[McpToolItem] = Field(default_factory=list)
    tool_changes: McpToolChanges | None = Field(
        default=None, description="What changed since the tools were accepted, if anything"
    )
    tools_truncated: bool = Field(
        default=False, description="The server offers more tools than are read"
    )
    # Masked previews for write-only credentials
    has_api_key: bool = False
    api_key_fingerprint: str | None = None
    headers_preview: list[dict[str, Any]] = Field(default_factory=list)
    has_oauth_secret: bool = False
    oauth_status: str | None = None
    oauth_mode: str = "org"
    oauth_authorization_url: str | None = None
    # Non-secret connection settings, so an edit form can start from what is stored.
    header_name: str | None = None
    header_prefix: str | None = None
    oauth_token_url: str | None = None
    oauth_client_id: str | None = None
    oauth_scopes: list[str] = Field(default_factory=list)
    install_command: str | None = None
    overridable_env: list[str] = Field(
        default_factory=list, description="Variables members may set for themselves"
    )
    caller_values: list[str] = Field(
        default_factory=list,
        description="The headers (or variables) the caller of a mission's run provides",
    )
    member_env_set: list[str] = Field(
        default_factory=list, description="Of those, the ones the calling member has set"
    )


class MemberEnvVariable(BaseModel):
    name: str
    has_default: bool = Field(..., description="The organization provides a value")
    overridden: bool = Field(..., description="The calling member has set their own value")


class MemberEnvView(BaseModel):
    variables: list[MemberEnvVariable] = Field(default_factory=list)


class MemberEnvUpdate(BaseModel):
    values: dict[str, str] = Field(
        default_factory=dict,
        description="Variable name to the member's value; an empty value removes the override",
    )


class CreateMcpServerRequest(BaseModel):
    id: str | None = None
    name: str
    description: str = ""
    transport: str = "stdio"  # stdio, http, sse, streamable_http, websocket
    endpoint_or_command: str
    guidance: str = Field(
        default="",
        max_length=MAX_GUIDANCE_CHARS,
        description=(
            "Usage guidance for the agent, in markdown. The first line says when to use the "
            "server and is always in the agent's instructions; the rest is given once the "
            "agent uses the server. Empty costs nothing."
        ),
    )
    scope: str = "org"
    team_id: str | None = None
    auth: McpAuthInput = Field(default_factory=McpAuthInput)
    tools: list[McpToolItem] = Field(default_factory=list)
    keep_account: bool = Field(
        default=False,
        description=(
            "Keep the server's signed-in account when this save shares it with more people; "
            "it is disconnected otherwise."
        ),
    )


class SubagentConfigModel(BaseModel):
    id: str
    name: str
    role_title: str
    description: str
    system_prompt: str
    model: str | None = None
    max_turns: int = Field(
        30,
        ge=0,
        le=500,
        description="Steps the subagent may take before it must report (0: until it finishes).",
    )
    whitelisted_tools: list[str] = Field(default_factory=lambda: ["*"])
    disallowed_tools: list[str] = Field(
        default_factory=list, description="Tools the role never gets, even under `*`."
    )
    temperature: float | None = None
    enabled: bool = True
    tier: Literal["fast", "default", "frontier"] = Field(
        "default", description="Model tier when `model` is empty: fast, default or frontier."
    )
    reasoning_effort: str | None = Field(None, description="Reasoning level for the role.")
    max_cost_usd: float = Field(
        DEFAULT_SUBAGENT_COST_USD, ge=0, le=1000, description="Spend cap per run (0: none)."
    )
    max_wall_seconds: int = Field(
        0, ge=0, le=86_400, description="Wall-clock cap per run in seconds (0: none)."
    )
    isolation: Literal["none", "worktree", "sandbox"] = Field(
        "none", description="Where its changes land: the shared tree, a worktree, a sandbox."
    )
    can_ask_user: bool = Field(
        False, description="Whether its approvals and questions reach the person."
    )
    inherit: list[SubagentInherit] = Field(
        default_factory=lambda: cast(list[SubagentInherit], list(DEFAULT_SUBAGENT_INHERIT)),
        description="What it starts with besides its prompt.",
    )
    output_schema: dict[str, Any] | None = Field(
        None, description="JSON Schema of the `data` its report must carry."
    )
    source: Literal["builtin", "org", "repository"] = "org"
    built_in: bool = Field(default=False, description="Shipped with the platform default fleet")
    customized: bool = Field(
        default=False, description="A built-in role customized by the organization"
    )


class GitHubLinkRequest(BaseModel):
    """Payload to link a GitHub OAuth access token to current user."""

    access_token: str
    username: str | None = None
    avatar_url: str | None = None
    scopes: list[str] = Field(default_factory=list)
    auth_type: str = "oauth"


class GitHubPATRequest(BaseModel):
    """Payload to configure a personal access token for GitHub."""

    pat: str


class GitHubTestPATRequest(BaseModel):
    """Payload to test a personal access token against GitHub."""

    pat: str | None = None


class GitHubCredentialStatus(BaseModel):
    """Sanitized GitHub connection and machine injection status."""

    is_linked: bool
    username: str | None = None
    avatar_url: str | None = None
    scopes: list[str] = Field(default_factory=list)
    auth_type: str = "none"  # "oauth", "pat", "none"
    updated_at: int | None = None
    # How the platform reads GitHub for this member (the sandbox never holds a credential):
    # "app", "member" or "public". The field keeps its historical name.
    injection_mode: str = "public"
    commit_name: str = Field(default="", description="The name commits made as the member carry")
    commit_email: str = Field(default="", description="The e-mail commits made as the member carry")
    commit_name_source: str = Field(
        default="default", description="git_panel, github, profile or default"
    )
    commit_email_source: str = Field(
        default="default", description="git_panel, github, github_noreply or default"
    )


class GitSigningImportRequest(BaseModel):
    private_key: str = Field(
        ..., description="Armored GPG private key (gpg --armor --export-secret-keys KEY_ID)"
    )
    passphrase: str = Field(default="", description="The key's passphrase, if it has one")
    commit_email: str | None = Field(
        default=None,
        description="The e-mail commits carry; must be an identity of the key. Optional when "
        "the key has exactly one.",
    )


class GitSigningStatus(BaseModel):
    """A member's signing key as the page may see it: never the private key."""

    available: bool = Field(..., description="This deployment can validate and use GPG keys")
    mode: str = Field(..., description="The organization's commit signing mode")
    configured: bool
    fingerprint: str | None = None
    key_id: str | None = None
    identities: list[str] = Field(default_factory=list)
    commit_email: str | None = None
    algorithm: str | None = None
    expires_at: int | None = None
    has_passphrase: bool = False
    public_key: str | None = Field(
        default=None, description="Upload this to GitHub (Settings > SSH and GPG keys)"
    )


class KnowledgeBaseCreateRequest(BaseModel):
    name: str = Field(..., description="Collection name")
    description: str = Field(default="", description="Collection description")
    scope: str = Field(default="org", description="Owner: 'org', 'team' or 'user'")
    team_id: str | None = Field(default=None, description="Owning team for team objects")
    embedding_model: str = Field(
        default="text-embedding-3-small (1536d)", description="Embedding model identifier"
    )
    hybrid_search: bool = Field(default=True, description="Enable hybrid BM25/vector search")


class KnowledgeBaseUpdateRequest(BaseModel):
    """What an edit changes; a field left out keeps its value. Naming another owner moves it."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=4000)
    scope: str | None = Field(default=None, description="Owner: 'org', 'team' or 'user'")
    team_id: str | None = Field(default=None, description="Owning team for team objects")


class KnowledgeBaseResponse(BaseModel):
    id: str
    name: str
    description: str
    scope: str = "org"
    user_id: str | None = None
    team_id: str | None = None
    embedding_model: str
    hybrid_search: bool
    documents_count: int = 0
    created_at: int
    updated_at: int


class KnowledgeDocumentCreateRequest(BaseModel):
    title: str = Field(..., description="Document title")
    content: str = Field(..., description="Raw text or markdown content")
    source_type: str = Field(default="text", description="Document source type (text, file, url)")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Metadata dictionary")


class KnowledgeDocumentResponse(BaseModel):
    id: str
    kb_id: str
    title: str
    source_type: str
    chunk_count: int
    created_at: int


class KnowledgeQueryRequest(BaseModel):
    query: str = Field(..., description="Natural language search query")
    limit: int = Field(default=5, ge=1, le=20, description="Max result chunks")


class KnowledgeQueryResultItem(BaseModel):
    id: str
    score: float
    title: str
    content: str
    chunk_index: int


class KnowledgeQueryResponse(BaseModel):
    results: list[KnowledgeQueryResultItem]
    query: str


class SkillFileRequest(BaseModel):
    """One file a skill carries: its text, and where it sits relative to the skill's folder."""

    path: str = Field(..., description="Path relative to the skill's folder, e.g. scripts/run.sh")
    content: str = Field(default="", description="UTF-8 text of the file")
    executable: bool = Field(
        default=False, description="Whether the agent finds the file executable in its sandbox"
    )


class SkillFileResponse(BaseModel):
    """A file a skill carries, with its text (only the editor reads it)."""

    path: str
    content: str = ""
    executable: bool = False


class SkippedSkillFileResponse(BaseModel):
    """An entry of an uploaded skill that the skill does not carry."""

    path: str
    reason: str = Field(..., description="Why it was left out, e.g. 'not UTF-8 text'")


class SkillDraftResponse(BaseModel):
    """A skill read from an upload, for the editor to show before it is saved."""

    name: str
    description: str = ""
    body: str
    files: list[SkillFileResponse] = Field(default_factory=list)
    skipped: list[SkippedSkillFileResponse] = Field(
        default_factory=list, description="Entries of the upload the skill does not carry"
    )


class CustomSkillCreateRequest(BaseModel):
    id: str | None = Field(default=None, description="Existing skill ID when updating")
    name: str | None = Field(
        default=None, description="Skill name; the title is used when omitted (one of the two)"
    )
    title: str | None = Field(default=None, description="Display title; the name when omitted")
    description: str = Field(default="", description="Skill purpose summary")
    body: str | None = Field(default=None, description="Prompt instructions and guidelines")
    code: str | None = Field(default=None, description="Legacy code fallback")
    signature: str = Field(default="", description="Function signature")
    scope: str = Field(default="org", description="Owner: 'org', 'team' or 'user'")
    team_id: str | None = Field(default=None, description="Owning team for team objects")
    is_active: bool = Field(default=True, description="Whether skill is active")
    files: list[SkillFileRequest] | None = Field(
        default=None,
        description=(
            "The files the skill carries: absent or null keeps the current ones, [] removes "
            "them, a list replaces them."
        ),
    )

    @model_validator(mode="after")
    def _needs_a_name_or_title(self) -> "CustomSkillCreateRequest":
        if not (self.name or self.title):
            raise ValueError("A skill needs a name or a title.")
        return self


class CustomSkillImportRequest(BaseModel):
    markdown: str = Field(..., description="Contents of a SKILL.md file")
    scope: str = Field(default="user", description="Owner: 'org', 'team' or 'user'")
    team_id: str | None = Field(default=None, description="Owning team for team objects")


class SkillSourceResponse(BaseModel):
    """Where a skill imported from an external source comes from, and how it stands."""

    source_id: str
    name: str = Field(..., description="The source's display name")
    repository: str
    ref: str = Field(..., description="The branch the source follows")
    path: str = Field(..., description="The skill's folder in the repository")
    plugin: str | None = Field(default=None, description="The manifest plugin holding it")
    commit: str = ""
    status: str = Field(
        ...,
        description="'synced', 'missing' (left the repository), 'invalid' or 'restored' (an "
        "earlier version was put back)",
    )
    problem: str = ""
    url: str = Field(..., description="The skill's folder on GitHub")
    files: list[str] = Field(default_factory=list, description="Files carried with the skill")


class CustomSkillResponse(BaseModel):
    id: str
    name: str
    title: str = ""
    description: str = ""
    body: str = ""
    scope: str = "org"
    user_id: str | None = None
    team_id: str | None = None
    runtime: str = "text"
    is_active: bool = True
    signature: str = ""
    code: str = ""
    created_at: int
    updated_at: int
    source: SkillSourceResponse | None = Field(
        default=None, description="The external source it is synchronised with, if any"
    )
    files: list[str] = Field(
        default_factory=list, description="Paths of the files carried with the skill"
    )
    overridden_by: str | None = Field(
        default=None,
        description="Set in the list when the caller's name means another skill: its owner "
        "('user' or 'team')",
    )
    overrides: list[str] = Field(
        default_factory=list,
        description="Set in the list: the owners of the same-named skills this one is used over",
    )


class SkillVersionResponse(BaseModel):
    """What a skill held before a change."""

    id: str
    name: str
    description: str = ""
    body: str = ""
    files: list[str] = Field(default_factory=list, description="Paths of its files")
    commit: str = Field(default="", description="The repository commit it came from, if any")
    cause: str = Field(description="What replaced it: sync, import, edit, proposal or restore")
    created_at: int = Field(description="When it was replaced (epoch seconds)")


class SkillChangeRequest(BaseModel):
    """A change to a skill linked to an external source, proposed as a pull request."""

    description: str = Field(default="", description="New description")
    body: str = Field(..., description="New instructions")
    title: str | None = Field(default=None, description="New name; unchanged when omitted")
    summary: str = Field(default="", description="One line for the pull request's title")


class SkillChangeResponse(BaseModel):
    repository: str
    number: int
    url: str
