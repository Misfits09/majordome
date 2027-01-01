"""Two-Tier FastMCP Tool Registry managing In-Process (Tier 1) and Sandbox (Tier 2) tools."""

import difflib
import json
import logging
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Iterable
from fnmatch import fnmatch
from functools import partial
from typing import Any, ClassVar, cast

from fastmcp import FastMCP
from fastmcp.tools.function_tool import FunctionTool
from sandbox_driver.workspace import (
    WORKSPACE,
    RepositoryNotFoundError,
    list_repositories,
    resolve_project_dir,
    resolve_relative,
    resolve_repository_dir,
    workspace_path,
)

from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.guidance import awaiting_read, put_in_effect
from agent_core.own_tree import command_in_own_tree, in_own_tree
from agent_core.permissions import (
    ACTION_CLASSIFIED_TOOLS,
    READ_TOOLS,
    ApprovalNeed,
    approval_details,
    approval_needed,
    asked_every_time,
    changes_forge,
    covering_rule,
    gated_call,
    is_read_call,
    touches_workspace,
)
from agent_core.standing import put_skill_in_effect
from agent_core.tool_loading import ESSENTIAL_TOOLS, MCP_PREFIX, server_of, with_companions
from agent_core.tools import git_tools, github_generic, memory_tools
from agent_core.tools.builtin import domain_title, register_all
from agent_core.tools.external_files import keeping_files
from agent_core.tools.forge import FORGE_TOOLS
from agent_core.tools.gate_repository import named_repository, repository_of_folder
from agent_core.tools.schema import definition_from_tool
from specifications.interfaces.agent import (
    APPROVAL_GRANTED_PREFIX,
    DEFAULT_PERMISSION_MODE,
    ApprovalCallback,
    ExternalToolProvider,
    FileDiff,
    FolderSetupOutcome,
    GithubAccess,
    GitPolicy,
    ServerGuidance,
)
from specifications.interfaces.git_host import ForgeApiProtocol
from specifications.interfaces.llm import ToolDefinition
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus

logger = logging.getLogger(__name__)

# (query, folder indexed, folder searched, file filter) -> what a semantic index adds.
CodeSearchCallback = Callable[[str, str, str, str | None], Awaitable[str]]

# Tools that run commands in a folder: the organization's setup for that folder runs first.
# ``cd folder`` before the work: the command runs there, however the two are joined.
_ENTERS_FOLDER = re.compile(r"""\s*cd\s+(["']?)([A-Za-z0-9_./@+-]+)\1[ \t]*(?:&&|;|\n)""")

FOLDER_COMMAND_TOOLS = frozenset(
    {"bash_exec", "run_tests", "build", "lint", "typecheck", "package_manager", "process_start"}
)


# Built-in domains (``DOMAIN_TITLES``) whose tools need a sandbox. An agent that runs without
# one loses them, except the file tools below, which then work on the session's own files.
SANDBOX_DOMAINS = frozenset(
    {"Repositories", "Workspace", "Files", "Commands", "Environment", "Background processes", "Git"}
)
SANDBOX_FREE_FILE_TOOLS = frozenset({"file_read", "file_write", "file_edit", "list_dir"})
# Tools of a sandbox domain that work without one: the file tools on the session's files, and the
# repository tools that call the GitHub API instead of the sandbox (reading a repository before
# cloning it is what they are for).
SANDBOX_FREE_TOOLS = SANDBOX_FREE_FILE_TOOLS | frozenset(
    {
        "github_find_repositories",
        "github_read_file",
        "github_issues",
        "github_watch",
        "github_unwatch",
    }
)


class SandboxDisabledError(RuntimeError):
    """A tool needed a sandbox in a turn whose agent runs without one."""


# What a hook's variable may hold: Linux refuses to start a command with one near 128 KiB.
MAX_HOOK_VALUE_BYTES = 100_000
_SURROGATE = re.compile("[\ud800-\udfff]")


def _hook_json(arguments: dict[str, Any]) -> str:
    """The arguments as a hook reads them: characters as they are, so its size is theirs. A lone
    surrogate has no bytes of its own and stays escaped."""
    text = json.dumps(arguments, default=str, ensure_ascii=False)
    return _SURROGATE.sub(lambda found: f"\\u{ord(found[0]):04x}", text)


# Tools that act on nothing outside the conversation: where an agent has no sandbox to run the
# organization's hooks in, a hook matching them does not stop them.
HOOKLESS_WITHOUT_SANDBOX = ESSENTIAL_TOOLS | frozenset(
    {"ask_question", "think", "update_task_checklist"}
)


class ToolRegistry:
    """Two-tier tool registry registering FastMCP tools for LLM agent execution."""

    def __init__(
        self,
        driver: SandboxDriverProtocol | None = None,
        session_id: str | None = None,
    ) -> None:
        self._driver: SandboxDriverProtocol | None = driver
        self._session_id: str | None = session_id
        self._subagent_runner: Any = None
        self._on_diff_callback: Callable[[FileDiff], None] | None = None
        self._on_question_callback: (
            Callable[[str, list[str], bool, str | None], Awaitable[str]] | None
        ) = None
        self._on_rename_callback: Callable[[str, str], Awaitable[None]] | None = None
        self._on_plan_callback: Callable[[list[dict[str, Any]]], None] | None = None
        self._on_subagent_callback: Callable[[str, str, str], Awaitable[str]] | None = None
        self._on_kb_search_callback: Callable[[str, str | None, int], Awaitable[str]] | None = None
        self._on_execute_skill_callback: Callable[[str, dict[str, Any]], Awaitable[str]] | None = (
            None
        )
        self._on_ensure_sandbox_callback: Callable[[str], Awaitable[None]] | None = None
        self._on_approval_callback: Callable[[str, str, str], Awaitable[str]] | None = None
        self._on_code_search_callback: CodeSearchCallback | None = None
        self._on_memory_remember_callback: memory_tools.RememberCallback | None = None
        self._on_memory_forget_callback: Callable[[str], Awaitable[str]] | None = None
        self._on_memory_context_callback: memory_tools.RecallCallback | None = None
        self._on_memory_recall_callback: Callable[[str, str | None, int], Awaitable[str]] | None = (
            None
        )
        self._git_engine: Any = None
        self._dynamic_tools: dict[str, ToolDefinition] = {}
        # Optional toolset tag per dynamic tool. A tagged tool is only visible/callable for
        # a turn that enables that toolset (e.g. "slack"), so transport capabilities cannot
        # leak into sessions that did not opt in.
        self._dynamic_tool_toolsets: dict[str, str] = {}
        self._mcp: FastMCP = FastMCP("majordome-tools")
        self._builtin_tools: dict[str, FunctionTool] = {}
        self._builtin_domains: dict[str, str] = {}
        self._register_tools()

    @property
    def driver(self) -> SandboxDriverProtocol | None:
        """The bound SandboxDriverProtocol, if any."""
        return self._driver

    # Tools that remain permitted while the session is in read-only plan mode: every read, save
    # those that record something or ask for a change to be made.
    PLAN_EXCLUDED_READS: frozenset[str] = frozenset(
        {
            "git_checkpoint",
            "github_unwatch",
            "github_watch",
            "propose_change",
            "forget",
            "remember",
            "request_approval",
            "subagent_cancel",
        }
    )
    PLAN_READ_ONLY_TOOLS: frozenset[str] = READ_TOOLS - PLAN_EXCLUDED_READS

    def _turn_callback(self, name: str) -> Any:
        """The per-turn collaborator ``name`` for the executing turn.

        Turn-scoped callbacks live on the turn's ``ExecutionContext`` (so concurrent
        sessions can never see each other's approvals, questions or sandboxes). The
        ``set_*_callback`` setters remain as a process-wide fallback for single-session
        embeddings and tests.
        """
        ctx = current_execution_ctx.get()
        scoped = getattr(ctx.callbacks, name, None) if ctx is not None else None
        return scoped or getattr(self, f"_on_{name}_callback", None)

    def set_approval_callback(self, cb: ApprovalCallback) -> None:
        """Register an async callback invoked to request human approval."""
        self._on_approval_callback = cb

    def set_code_search_callback(self, cb: CodeSearchCallback) -> None:
        """Register what a semantic index adds to ``code_search``: called with the query, the
        folder indexed, the folder searched and its file filter."""
        self._on_code_search_callback = cb

    def bind_git_engine(self, engine: Any) -> None:
        """Bind a GitEngine used by commit/PR tools for signing and co-authorship."""
        self._git_engine = engine

    def set_kb_search_callback(self, cb: Callable[[str, str | None, int], Awaitable[str]]) -> None:
        """Register an async callback for pgvector knowledge base searches."""
        self._on_kb_search_callback = cb

    def set_execute_skill_callback(
        self, cb: Callable[[str, dict[str, Any]], Awaitable[str]]
    ) -> None:
        """Register an async callback for dynamic custom Python skill execution."""
        self._on_execute_skill_callback = cb

    def set_memory_callbacks(
        self,
        *,
        remember: memory_tools.RememberCallback,
        recall: memory_tools.RecallCallback,
        forget: Callable[[str], Awaitable[str]] | None = None,
        context: memory_tools.RecallCallback | None = None,
    ) -> None:
        """Bind the memory tools; ``context`` is the automatic recall of a turn's start, which
        ``recall`` serves when none is given."""
        self._on_memory_remember_callback = remember
        self._on_memory_recall_callback = recall
        self._on_memory_forget_callback = forget
        self._on_memory_context_callback = context

    async def build_memory_context(self, query: str) -> str:
        """Return recalled memories for the dynamic prompt suffix, or ``""``.

        Prompt injection must never break a turn: any failure (no callback, database
        outage) degrades to "no memories" and is logged, keeping the stable cached prefix
        and the turn itself intact.
        """
        recall = self._on_memory_context_callback or self._on_memory_recall_callback
        if recall is None:
            return ""
        try:
            return await recall(query, None, memory_tools.DEFAULT_RECALL_LIMIT)
        except Exception:
            logger.exception("Recalled-memory injection failed")
            return ""

    async def build_workspace_context(self) -> str:
        """Return a compact <=10-line multi-repo summary for volatile context, or ''."""
        target = self._sandbox_target("workspace_status")
        if not target or self._driver is None:
            return ""
        _, session_id = target
        ctx = current_execution_ctx.get()
        if ctx is not None and (ctx.plan_mode or not ctx.policy.sandbox_enabled):
            return ""
        try:
            paths = await self._workspace_repository_paths(session_id)
            if len(paths) <= 1:
                return ""
            branches = await self._checked_out_branches(session_id, paths[:8])
        except Exception:
            return ""
        lines = [f"Workspace Repositories ({len(paths)}):"]
        for path in paths[:8]:
            lines.append(f"- {posixpath.basename(path)} (branch: {branches.get(path, '?')})")
        if len(paths) > 8:
            lines.append(f"... and {len(paths) - 8} more repositories")
        return "\n".join(lines)

    async def _workspace_repository_paths(self, session_id: str) -> list[str]:
        """The repositories of the workspace: from its manifest, else found on disk."""
        assert self._driver is not None
        for manifest_path in ("/workspace/.majordome/workspace.json", ".majordome/workspace.json"):
            try:
                raw = await self._driver.read_file(session_id, manifest_path)
            except Exception:
                continue
            if raw:
                repos = json.loads(raw).get("repositories", [])
                return [str(r.get("path") or f"/workspace/{r.get('name')}") for r in repos]
        return list(await list_repositories(self._driver, session_id))

    async def _checked_out_branches(self, session_id: str, paths: list[str]) -> dict[str, str]:
        """Each repository's branch as it is now, in one command: the manifest records the
        default branch at clone time, and the agent works on its own branch."""
        assert self._driver is not None
        script = "; ".join(
            f"printf '%s\\t' {shlex.quote(path)}; "
            f"git -C {shlex.quote(path)} rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?'"
            for path in paths
        )
        result = await self._driver.exec_command(
            session_id=session_id, command=script, timeout_seconds=10
        )
        branches: dict[str, str] = {}
        for line in (result.stdout or "").splitlines():
            path, _, branch = line.partition("\t")
            if path and branch:
                branches[path] = branch.strip()
        return branches

    def register_dynamic_tool(
        self,
        definition: ToolDefinition,
        handler: Callable[..., Awaitable[Any]],
        *,
        toolset: str | None = None,
    ) -> None:
        """Register an external or tenant-defined tool schema and handler dynamically.

        ``toolset`` tags the tool as available only when a turn enables that toolset via
        ``ExecutionContext.enabled_toolsets`` (e.g. the ``slack`` toolset). Untagged tools
        remain globally available.
        """
        self._dynamic_tools[definition.name] = definition
        if toolset is not None:
            self._dynamic_tool_toolsets[definition.name] = toolset
        else:
            self._dynamic_tool_toolsets.pop(definition.name, None)
        self._mcp.tool(name=definition.name, description=definition.description)(handler)

    def _enabled_toolsets(self) -> frozenset[str]:
        ctx = current_execution_ctx.get()
        return ctx.enabled_toolsets if ctx is not None else frozenset()

    def _toolset_blocked(self, name: str) -> bool:
        tag = self._dynamic_tool_toolsets.get(name)
        return tag is not None and tag not in self._enabled_toolsets()

    def visible_dynamic_tools(self) -> list[ToolDefinition]:
        """Dynamic tools visible to the current turn (toolset-scoped)."""
        enabled = self._enabled_toolsets()
        return [
            definition
            for name, definition in self._dynamic_tools.items()
            if (tag := self._dynamic_tool_toolsets.get(name)) is None or tag in enabled
        ]

    def bind_subagent_runner(self, runner: Any) -> None:
        """Bind subagent runner for direct contextvars-driven subagent delegation."""
        self._subagent_runner = runner

    def bind_sandbox(self, driver: SandboxDriverProtocol, session_id: str) -> None:
        """Bind or update sandbox driver context for Tier 2 tool dispatches."""
        self._driver = driver
        self._session_id = session_id

    def set_ensure_sandbox_callback(self, cb: Callable[[str], Awaitable[None]]) -> None:
        """Register an async callback invoked on-demand to provision/start sandbox when Tier 2 tools execute."""
        self._on_ensure_sandbox_callback = cb

    async def _processes_changed(self, session_id: str) -> None:
        changed = self._turn_callback("processes_changed")
        if changed:
            await changed(session_id)

    async def _ensure_sandbox(self, session_id: str) -> None:
        ctx = current_execution_ctx.get()
        if ctx is not None and not ctx.policy.sandbox_enabled:
            raise SandboxDisabledError(
                "This agent runs without a sandbox: there is no shell, git or workspace. Use "
                "the tools you have; file_read, file_write, file_edit and list_dir work on the "
                "session's files."
            )
        ensure = self._turn_callback("ensure_sandbox")
        if ensure and session_id:
            await ensure(session_id)

    def set_diff_callback(self, cb: Callable[[FileDiff], None]) -> None:
        """Register a callback invoked whenever file modifications generate a FileDiff."""
        self._on_diff_callback = cb

    def set_question_callback(
        self, cb: Callable[[str, list[str], bool, str | None], Awaitable[str]]
    ) -> None:
        """Register an async callback invoked when an interactive decision gate is triggered."""
        self._on_question_callback = cb

    def set_rename_callback(self, cb: Callable[[str, str], Awaitable[None]]) -> None:
        """Register an async callback invoked when an agent renames the session."""
        self._on_rename_callback = cb

    def set_plan_callback(self, cb: Callable[[list[dict[str, Any]]], None]) -> None:
        """Register a callback invoked when the agent creates or updates the task checklist."""
        self._on_plan_callback = cb

    def set_subagent_callback(self, cb: Callable[[str, str, str], Awaitable[str]]) -> None:
        """Register an async callback invoked when delegating to a specialized subagent."""
        self._on_subagent_callback = cb

    @property
    def mcp(self) -> FastMCP:
        """Return the underlying FastMCP server instance."""
        return self._mcp

    def _tool(self, *, description: str) -> Callable[[Callable[..., Awaitable[str]]], FunctionTool]:
        """Register a built-in tool; its handler signature defines the model-facing schema."""

        def register(handler: Callable[..., Awaitable[str]]) -> FunctionTool:
            tool = FunctionTool.from_function(handler, description=description)
            self._mcp.add_tool(tool)
            self._builtin_tools[tool.name] = tool
            self._builtin_domains[tool.name] = domain_title(handler.__module__)
            return tool

        return register

    def _register_tools(self) -> None:
        register_all(self)

    def forge_of(self, repository_url: str) -> ForgeApiProtocol | None:
        """The forge besides GitHub a repository's URL is on, if any."""
        return self._git_engine.forge_of(repository_url) if self._git_engine is not None else None

    async def _github_access(self, repository: str | None = None) -> GithubAccess:
        """The credential for this turn's read-only GitHub tools (public access without one)."""
        provider = self._turn_callback("github_access")
        if not provider:
            return GithubAccess(token=None)
        try:
            return cast(GithubAccess, await provider(repository))
        except TypeError:
            return cast(GithubAccess, await provider())

    @staticmethod
    def _git_policy() -> GitPolicy:
        """The organization git policy of the executing turn (defaults outside a turn)."""
        ctx = current_execution_ctx.get()
        return ctx.policy.git if ctx is not None else GitPolicy()

    def _sandbox_target(self, tool_name: str) -> tuple[SandboxDriverProtocol, str] | None:
        """Resolve the active (driver, session_id) for a Tier-2 tool, if bound."""
        ctx = current_execution_ctx.get()
        session_id = ctx.session_id if ctx else self._session_id
        if not self._driver or not session_id:
            return None
        return self._driver, session_id

    async def _file_target(self, name: str) -> tuple[SandboxDriverProtocol, str] | None:
        """The sandbox a borrowed tool's files are written to, started for them if need be."""
        ctx = current_execution_ctx.get()
        target = self._sandbox_target(name)
        if target is None or (ctx is not None and not ctx.policy.sandbox_enabled):
            return None
        await self._ensure_sandbox(target[1])
        return target

    def _plan_mode_blocked(self, name: str, arguments: dict[str, Any]) -> bool:
        """Whether a tool call must be rejected because the session is in plan mode."""
        ctx = current_execution_ctx.get()
        if not ctx or not ctx.plan_mode:
            return False
        if name not in ACTION_CLASSIFIED_TOOLS and name in self.PLAN_READ_ONLY_TOOLS:
            return False
        return not (self._external_read(name) or self._action_read(name, arguments))

    def only_reads(self, name: str, arguments: dict[str, Any]) -> bool:
        """Whether the call changes nothing, so it may run beside others (``call_order``)."""
        if name in ACTION_CLASSIFIED_TOOLS:
            return self._action_read(name, arguments)
        return self._external_read(name) or is_read_call(name, arguments)

    def _external_read(self, name: str) -> bool:
        provider = self._external_provider()
        return provider is not None and provider.owns(name) and provider.read_only(name)

    @staticmethod
    def _action_read(name: str, arguments: dict[str, Any]) -> bool:
        return name in ACTION_CLASSIFIED_TOOLS and is_read_call(name, arguments)

    @staticmethod
    def _active_repository() -> str | None:
        ctx = current_execution_ctx.get()
        return (ctx.active_repository or None) if ctx is not None else None

    async def repository_dir(self, session_id: str, path: str | None) -> str:
        """The repository a git tool acts on; raises ``RepositoryNotFoundError`` with the reason."""
        assert self._driver is not None
        return in_own_tree(
            await resolve_repository_dir(self._driver, session_id, path, self._active_repository())
        )

    async def project_dir(self, session_id: str, path: str | None) -> str:
        """The folder a test, lint, build or install command runs in."""
        assert self._driver is not None
        return in_own_tree(
            await resolve_project_dir(self._driver, session_id, path, self._active_repository())
        )

    async def shell_dir(self, session_id: str) -> str:
        """Where a shell command runs when the agent names no folder: the active repository.

        Unlike ``project_dir`` it never fails: a shell is useful anywhere, ``/workspace`` included.
        """
        active = self._active_repository()
        if active is None or self._driver is None:
            return WORKSPACE
        probe = await self._driver.exec_command(
            session_id, f"test -d {shlex.quote(active)}", timeout_seconds=15
        )
        return active if probe.exit_code == 0 else WORKSPACE

    async def resolve_path(self, session_id: str, path: str, *, test: str = "-d") -> str:
        """The absolute folder (or, with ``test="-e"``, file) a tool's ``path`` names."""
        active = self._active_repository()
        if self._driver is None:
            return in_own_tree(workspace_path(path))
        return in_own_tree(
            await resolve_relative(self._driver, session_id, path, active, test=test)
        )

    def workspace_file(self, path: str) -> str:
        """The absolute path a file tool acts on. A relative path is inside the active
        repository, so it means the same file as in ``bash_exec``, which runs there."""
        cleaned = path.strip() or "."
        if cleaned.startswith("/"):
            return in_own_tree(posixpath.normpath(cleaned))
        base = self._active_repository() or WORKSPACE
        return in_own_tree(posixpath.normpath(posixpath.join(base, cleaned)))

    def explain_missing(self, path: str, result: str) -> str:
        """``result``, with a hint when a relative path missed because of the active repository."""
        active = self._active_repository()
        missed = any(sign in result.lower() for sign in ("not found", "no such file"))
        if not active or path.strip().startswith("/") or not missed:
            return result
        return (
            f"{result}\nRelative paths are inside the active repository {active}; give an "
            f"absolute path (for example {posixpath.join(WORKSPACE, path.strip())}) for another "
            "folder."
        )

    @staticmethod
    def choose_active_repository(folder: str) -> None:
        """Make ``folder`` the turn's active repository, replacing any earlier one."""
        ctx = current_execution_ctx.get()
        if ctx is not None:
            ctx.active_repository = folder

    @staticmethod
    def remember_active_repository(folder: str) -> bool:
        """Make ``folder`` the turn's active repository when it has none; True if it did."""
        ctx = current_execution_ctx.get()
        if ctx is None or ctx.active_repository:
            return False
        ctx.active_repository = folder
        return True

    def _touches_sandbox(self, name: str, arguments: dict[str, Any]) -> bool:
        """Whether the call may change the sandbox. Dynamic toolsets (Slack) and external
        (MCP) tools run on the platform or elsewhere, whatever their permission class."""
        provider = self._external_provider()
        if name in self._dynamic_tools or (provider is not None and provider.owns(name)):
            return False
        return touches_workspace(name, arguments)

    async def _checkpoint_before_first_change(self, name: str, arguments: dict[str, Any]) -> None:
        """Snapshot the workspace before a turn first changes it, so any turn can be rewound.

        Best effort and only for git workspaces: a failure here must never stop the work the
        user asked for.
        """
        ctx = current_execution_ctx.get()
        target = self._sandbox_target(name)
        if ctx is None or target is None or not self._touches_sandbox(name, arguments):
            return
        # One snapshot, finished before any of the calls that wait for it changes something.
        owner = ctx.checkpoint_owner or ctx
        async with owner.checkpoint_lock:
            if not owner.checkpointed:
                await self._take_checkpoint(owner, *target, name)

    async def _take_checkpoint(
        self,
        ctx: ExecutionContext,
        driver: SandboxDriverProtocol,
        session_id: str,
        name: str,
    ) -> None:
        try:
            await self._ensure_sandbox(session_id)
        except Exception as err:
            # Nothing can change without a sandbox: the next call takes the snapshot.
            logger.debug("Skipping automatic checkpoint for %s: %s", session_id, err)
            return
        try:
            # Every repository, not only the active one: a turn may change any clone.
            for repository in await list_repositories(driver, session_id):
                if await git_tools.checkpoint_message(
                    driver, session_id, repository, ctx.checkpoint_label, ctx.turn
                ):
                    await git_tools.mark_session_base_from_snapshot(driver, session_id, repository)
            ctx.checkpointed = True
        except Exception as err:
            # The call goes on, so a snapshot taken at the next one holds its change already.
            ctx.checkpoint_label = "late"
            logger.warning("No automatic checkpoint for %s: %s", session_id, err)
            if not ctx.checkpoint_failures:
                git_tools.announce_no_checkpoint("/workspace", str(err))

    async def checkpoint_turn(self) -> None:
        """Snapshot every repository before the turn changes anything (an external harness's
        edits happen outside the registry, so its turn is checkpointed at its start)."""
        await self._checkpoint_before_first_change("file_write", {})

    async def _permission_refusal(self, name: str, arguments: dict[str, Any]) -> str | None:
        """Raise the human gate the session's permission mode requires; the refusal if denied.

        Fails closed: a mode that needs a human but has no approval channel (a headless
        embedding) refuses the call instead of running it unsupervised.
        """
        ctx = current_execution_ctx.get()
        # Before any gate: a person is never asked to approve a call that is refused anyway.
        if name == "github_api" and (reason := github_generic.refusal_of(arguments)):
            return f"Error: {reason}"
        if ctx is not None and not ctx.policy.git.forge_writes and changes_forge(name, arguments):
            return (
                f"Refused: '{name}' changes the forge, and this session may only read it (the "
                "mission does not allow writes, or the person asking has not linked an account). "
                "Do not retry: finish the work locally and say in your answer what should be "
                "published."
            )
        if self.granted(name):
            # The run's caller runs it, and nobody else is there to approve it.
            return None
        mode = ctx.policy.permission_mode if ctx is not None else DEFAULT_PERMISSION_MODE
        always_gated = ctx is not None and asked_every_time(ctx.policy.gated_tools, name, arguments)
        repository = self._active_repository() or ""
        need = approval_needed(mode, name, arguments, repository) or (
            gated_call(name, arguments, repository) if always_gated else None
        )
        if need is None:
            return None
        repository = await self._gate_repository(name, arguments)
        # A tool the transport gates on every call is asked each time: a rule remembered for
        # the session (perhaps by someone else) never answers it.
        if not always_gated and await self._answered_by_rule(need, arguments, repository):
            return None
        approve = self._turn_callback("approval")
        if approve is None:
            return (
                f"Blocked: '{name}' needs human approval in '{mode}' mode, but this session "
                "has no approval channel."
            )
        details = approval_details(name, arguments, repository)
        verdict = str(await approve(need.action_type, need.description, need.risk_level, details))
        return None if verdict.startswith(APPROVAL_GRANTED_PREFIX) else verdict

    async def _answered_by_rule(
        self, need: ApprovalNeed, arguments: dict[str, Any], repository: str
    ) -> bool:
        """Whether an approval the person remembered answers this gate (and was recorded).

        Read at every gate, never cached for the turn: a rule revoked a second ago must not
        apply. A failure to read the rules raises the gate, never skips it.
        """
        ctx = current_execution_ctx.get()
        rules_of = self._turn_callback("approval_rules")
        if ctx is None or rules_of is None:
            return False
        try:
            remembered = await rules_of(ctx.session_id)
        except Exception as err:
            logger.warning("Remembered approvals unavailable for %s: %s", ctx.session_id, err)
            return False
        rule = covering_rule(remembered, need, arguments, repository)
        if rule is None:
            return False
        used = self._turn_callback("approval_rule_used")
        if used is not None:
            await used(rule, need.action_type, need.risk_level)
        return True

    async def _gate_repository(self, name: str, arguments: dict[str, Any]) -> str:
        """``owner/name`` of the repository a gated call acts in, ``""`` when there is none.

        Starts the sandbox only for a call that would start it anyway; remembered per folder
        for the turn, since a folder's ``origin`` does not change under a running turn.
        """
        if (named := named_repository(name, arguments, self.forge_of)) is not None:
            # The repository the call writes to, not the one the sandbox happens to be in.
            return named
        ctx = current_execution_ctx.get()
        target = self._sandbox_target(name)
        path = arguments.get("path") if name.startswith("git_") else None
        if ctx is None or target is None or not (ctx.active_repository or path):
            return ""
        if name.startswith("git_"):
            await self._ensure_sandbox(target[1])
            try:
                # The folder the tool will resolve ``path`` to.
                folder = await self.repository_dir(target[1], path)
            except RepositoryNotFoundError:
                return ""
        else:
            folder = await self._command_folder(
                session_id=target[1],
                arguments=arguments if name in FOLDER_COMMAND_TOOLS else {},
            )
        if folder in ctx.repository_slugs:
            return ctx.repository_slugs[folder]
        driver, session_id = target
        if self._touches_sandbox(name, arguments):
            await self._ensure_sandbox(session_id)
        elif await driver.get_status(session_id) != SandboxStatus.RUNNING:
            return ""
        slug = await repository_of_folder(driver, session_id, folder)
        ctx.repository_slugs[folder] = slug
        return slug

    # Tools that only work on a sandbox image that declares the capability.
    CAPABILITY_TOOLS: ClassVar[dict[str, str]] = {
        "browser_inspect": "browser",
        "browser_session": "browser",
    }

    def enabled_for_this_turn(self, name: str) -> bool:
        """A tool the session or transport switched on for this turn: a toolset's (Slack's own
        tools on a Slack turn), a sandbox capability's (the browser of a browser sandbox) or one
        the run's caller declared. They are sent with every step like the core tools: whoever
        enabled them meant them."""
        ctx = current_execution_ctx.get()
        if ctx is None:
            return False
        if self.granted(name):
            return True
        tag = self._dynamic_tool_toolsets.get(name)
        if tag is not None:
            return tag in ctx.enabled_toolsets
        needed = self.CAPABILITY_TOOLS.get(name)
        return (
            needed is not None
            and ctx.sandbox_capabilities is not None
            and needed in ctx.sandbox_capabilities
        )

    @staticmethod
    def _forge_unavailable(name: str) -> bool:
        """A ``forge_*`` tool in a turn with no credential on any forge besides GitHub: naming
        tools that could only refuse would cost every step of every GitHub-only session."""
        ctx = current_execution_ctx.get()
        return name in FORGE_TOOLS and ctx is not None and ctx.callbacks.forge_access is None

    def _capability_missing(self, name: str) -> str | None:
        """The capability this tool needs but the session's sandbox does not declare."""
        ctx = current_execution_ctx.get()
        needed = self.CAPABILITY_TOOLS.get(name)
        if ctx is None or needed is None or ctx.sandbox_capabilities is None:
            return None
        return None if needed in ctx.sandbox_capabilities else needed

    def _scope_tool_blocked(self, name: str) -> bool:
        """Whether the current execution scope forbids this tool (e.g. Slack allowlist)."""
        ctx = current_execution_ctx.get()
        if ctx is None:
            return False
        if name in ctx.denied_tools:
            return True
        return (
            ctx.allowed_tools is not None
            and name not in with_companions(ctx.allowed_tools)
            and name not in ESSENTIAL_TOOLS
            and not self.granted(name)
        )

    def blocked_for_turn(self, name: str) -> bool:
        """Whether this turn may not use ``name`` (its scope, or a toolset it did not enable)."""
        return self._scope_tool_blocked(name) or self._toolset_blocked(name)

    def _cli_action_blocked(self, name: str) -> bool:
        """Whether the turn's scope forbids an external CLI's own action, under the name
        ``harness.cli_tools`` gives it. Codex edits files through patches alone, stopping a shell
        comes with the shell, and a tool the platform does not know counts as a command."""
        same = {"apply_patch": ("apply_patch", "file_edit"), "process_stop": ("bash_exec",)}
        allowed_by = ("bash_exec",) if name.startswith("cli:") else same.get(name, (name,))
        return all(self._scope_tool_blocked(tool) for tool in allowed_by)

    async def gate_call(self, name: str, arguments: dict[str, Any]) -> str | None:
        """The gates a call passes before it runs, without running it: the turn's tool scope,
        plan mode, the session's permission mode, always-gated tools and remembered approvals.
        ``None`` lets it run; otherwise the refusal to report. Used for the actions of an
        external harness, whose own tools run outside the registry."""
        if self._cli_action_blocked(name):
            return (
                f"Blocked: '{name}' is outside this turn's tool scope (the agent's tool list or "
                "the chat channel's allowlist). Do not try another way; say what you could not do."
            )
        if self._plan_mode_blocked(name, arguments):
            return (
                f"Blocked: '{name}' is not permitted while the session is in plan mode "
                "(read-only). Finish investigating and present the plan instead."
            )
        refusal = await self._permission_refusal(name, arguments)
        if refusal is not None:
            return refusal
        blocked = await self._run_hooks("pre_tool", name, arguments)
        if blocked is not None:
            return f"Blocked by an organization hook: {blocked}"
        return None

    async def after_call(self, name: str, arguments: dict[str, Any], result: str) -> str | None:
        """Run the ``post_tool`` hooks of an action made outside the registry (an external
        harness's own tool); the first failure's report."""
        return await self._run_hooks("post_tool", name, arguments, result=result)

    def _is_known_tool(self, name: str) -> bool:
        provider = self._external_provider()
        return (
            name in self._builtin_tools
            or name in self._dynamic_tools
            or (provider is not None and provider.owns(name))
        )

    def unknown_tool_message(self, name: str) -> str:
        """Tell the model the tool does not exist, what is close, and how to find the right one.

        A bare "Unknown tool" invites the model to retry the same name or guess another one;
        naming the nearest real tools and the discovery tool ends that loop.
        """
        available = sorted(definition.name for definition in self.get_tool_definitions())
        close = difflib.get_close_matches(name, available, n=3, cutoff=0.5)
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        return (
            f"Error: there is no tool named '{name}'.{hint} Do not call it again. "
            "Call `search_tools` (optionally with a keyword) to list the tools you can use, "
            "and only call a name it returns."
        )

    @staticmethod
    def _read_only_refusal(name: str) -> str:
        ctx = current_execution_ctx.get()
        offered = ctx.allowed_tools if ctx else None
        # A sandbox MCP client has no plan to present: it is told only that nothing changes.
        way_out = (
            " Finish investigating, then call `exit_plan_mode` to request human approval "
            "before making any changes."
            if offered is None or "exit_plan_mode" in offered
            else ""
        )
        return (
            f"Blocked: '{name}' is not permitted while the session is in plan mode "
            f"(read-only).{way_out}"
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Execute a tool by name, enforcing the plan-mode and scope-allowlist gates."""
        # First, so a made-up name is never offered to a human for approval as a "command".
        if not self._is_known_tool(name):
            return self.unknown_tool_message(name)
        if self._plan_mode_blocked(name, arguments):
            return self._read_only_refusal(name)
        if missing := self._capability_missing(name):
            return (
                f"Blocked: '{name}' needs a sandbox with the '{missing}' capability, and this "
                "session's sandbox does not have it. Ask the user to choose or create a sandbox "
                f"with '{missing}' enabled (Settings > Organization > Sandboxes)."
            )
        if self._scope_tool_blocked(name):
            # Enforced, not advisory: an unauthenticated Slack caller cannot reach a tool
            # the workspace restricted, even if the model asks for it directly.
            ctx = current_execution_ctx.get()
            if ctx is not None and not ctx.policy.sandbox_enabled and name in self.sandbox_tools():
                return (
                    f"Blocked: '{name}' needs a sandbox, and this agent runs without one. Use "
                    "the tools you have; file_read, file_write, file_edit and list_dir work on "
                    "the session's files."
                )
            if ctx is not None and name in ctx.denied_tools:
                return (
                    f"Blocked: the tool '{name}' is not permitted in this Slack workspace. "
                    "The workspace administrator restricted it for unauthenticated callers; "
                    "ask them to allow it, or use the web cockpit where the full toolset is "
                    "available."
                )
            return (
                f"Blocked: the tool '{name}' is outside this turn's tool scope (the agent's tool "
                "list or the Slack workspace's allowlist). Ask an administrator to allow it, or "
                "use the web cockpit where the full toolset is available."
            )
        if self._toolset_blocked(name):
            return (
                f"Blocked: the tool '{name}' belongs to a toolset that is not enabled for "
                "this session. Enable the toolset on the session or agent before use."
            )
        if unread := self.guidance_unread(name):
            # Before the approval below: a person is never asked to approve a call that is
            # refused anyway. Enforced, not advisory: the instructions are only worth anything
            # to an agent that has them in front of it.
            return (
                f"Blocked: before using '{name}', read the usage guidance of its MCP server "
                f"'{unread.server}': call `load_guidance` with that server name, then repeat "
                "this call."
            )
        refusal = await self._permission_refusal(name, arguments)
        if refusal is not None:
            return refusal
        blocked = await self._run_hooks("pre_tool", name, arguments)
        if blocked is not None:
            return f"Blocked by an organization hook: {blocked}"
        await self._checkpoint_before_first_change(name, arguments)
        # A deferred tool called by name (from the list in the prompt) is simply loaded.
        await self.load([name])
        setup = await self._prepare_folder(name, arguments)
        if setup is not None and not setup.ok:
            return setup.note
        result = self._with_restart_notice(name, await self._dispatch(name, arguments))
        if setup is not None:
            result = f"{setup.note}\n{result}"
        follow_up = await self._run_hooks("post_tool", name, arguments, result=result)
        return f"{result}\n\n[post_tool hook failed] {follow_up}" if follow_up else result

    def _with_restart_notice(self, name: str, result: str) -> str:
        """The result, and what the driver has to say about a sandbox it had to start again."""
        target = self._sandbox_target(name)
        notice = target[0].take_restart_notice(target[1]) if target else None
        return f"{result}\n\n{notice}" if isinstance(notice, str) else result

    async def _prepare_folder(
        self, name: str, arguments: dict[str, Any]
    ) -> FolderSetupOutcome | None:
        """Run the organization's setups for the folder a command is about to run in.

        Once per folder and turn; the setup's own marker keeps it to once per workspace.
        """
        ctx = current_execution_ctx.get()
        prepare = self._turn_callback("prepare_folder")
        if ctx is None or prepare is None or name not in FOLDER_COMMAND_TOOLS:
            return None
        folder = await self._command_folder(ctx.session_id, arguments)
        if not folder or folder in ctx.prepared_folders:
            return None
        outcome = cast("FolderSetupOutcome | None", await prepare(ctx.session_id, folder))
        # Marked only once set up: a call cancelled or failed here leaves it to the next one.
        if outcome is None or not outcome.pending:
            ctx.prepared_folders.add(folder)
        return outcome

    async def _command_folder(self, session_id: str, arguments: dict[str, Any]) -> str:
        """Where a command tool will run: the folder it names, else the active repository."""
        named = (arguments.get(key) for key in ("cwd", "workdir", "path"))
        raw = next((str(value).strip() for value in named if value), "")
        active = self._active_repository()
        if not raw:
            folder = workspace_path(active) if active else WORKSPACE
        else:
            if active and not raw.startswith("/") and self._driver is not None:
                # Which of the two folders it means is read from the workspace.
                await self._ensure_sandbox(session_id)
            folder = await self.resolve_path(session_id, raw)
        # A command may start with ``cd``: it runs there, so that folder's setups apply.
        command = command_in_own_tree(str(arguments.get("command") or ""))
        while entered := _ENTERS_FOLDER.match(command):
            folder = posixpath.normpath(posixpath.join(folder, entered.group(2)))
            command = command[entered.end() :]
        return "" if folder == WORKSPACE else in_own_tree(folder)

    async def _run_hooks(
        self, event: str, name: str, arguments: dict[str, Any], result: str | None = None
    ) -> str | None:
        """Run the organization's matching hooks in the sandbox; the first failure's output.

        The tool name and arguments reach the command through its environment, never spliced
        into the command line, so a model-chosen argument cannot alter what a hook executes.
        A hook judges the whole call or the call fails: it is never given a cut one.
        """
        ctx = current_execution_ctx.get()
        target = self._sandbox_target(name)
        if ctx is None or target is None:
            return None
        hooks = [h for h in ctx.policy.hooks if h.event == event and fnmatch(name, h.match)]
        if not hooks:
            return None
        if not ctx.policy.sandbox_enabled:
            # A hook runs in the sandbox. A call that only loads or notes something in the
            # harness goes on; any other stays refused: the organization's check cannot be made.
            if name in HOOKLESS_WITHOUT_SANDBOX:
                return None
            return (
                f"hook '{hooks[0].command}' (matching '{hooks[0].match}') covers '{name}' and "
                "runs in a sandbox, which this agent does not have. Do not retry; tell the "
                "user an administrator must narrow the hook or give the agent a sandbox."
            )
        driver, session_id = target
        await self._ensure_sandbox(session_id)
        env = {
            "MAJORDOME_HOOK_EVENT": event,
            "MAJORDOME_TOOL_NAME": name,
            "MAJORDOME_TOOL_ARGS": _hook_json(arguments),
        }
        if result is not None:
            clean = result.replace("\0", "")
            env["MAJORDOME_TOOL_RESULT"] = clean.encode(errors="replace").decode()
        size = max(len(value.encode()) for value in env.values())
        if size > MAX_HOOK_VALUE_BYTES:
            what = "arguments" if result is None else "arguments or result"
            return (
                f"hook '{hooks[0].command}' cannot check this call whole: its {what} take "
                f"{size} bytes, over the {MAX_HOOK_VALUE_BYTES} a hook can be given. Split it "
                "into smaller calls."
            )
        for hook in hooks:
            try:
                outcome = await driver.exec_command(
                    session_id, hook.command, timeout_seconds=hook.timeout_seconds, env=env
                )
            except Exception as err:
                return f"hook '{hook.command}' could not run: {err}"
            if outcome.exit_code != 0:
                detail = (outcome.stdout + outcome.stderr).strip()[-1500:]
                return f"hook '{hook.command}' exited {outcome.exit_code}: {detail}"
        return None

    def is_external(self, name: str) -> bool:
        """Whether ``name`` is one of the turn's borrowed tools (its MCP servers)."""
        provider = self._external_provider()
        return provider is not None and provider.owns(name)

    def granted(self, name: str) -> bool:
        """Whether the run's caller declared ``name`` for this run (``ExternalToolProvider``)."""
        provider = self._external_provider()
        return provider is not None and provider.owns(name) and provider.granted(name)

    @staticmethod
    def is_deferred(name: str) -> bool:
        """Whether ``name`` is allowed this turn but not loaded yet."""
        ctx = current_execution_ctx.get()
        return ctx is not None and name in ctx.deferred_tools and name not in ctx.loaded_tools

    @staticmethod
    def guidance_unread(name: str) -> ServerGuidance | None:
        """The usage guidance of ``name``'s MCP server, if it has some not yet in effect."""
        ctx = current_execution_ctx.get()
        if ctx is None or not name.startswith(MCP_PREFIX):
            return None
        return awaiting_read(ctx, server_of(name))

    async def put_guidance_in_effect(self, servers: Iterable[str]) -> list[ServerGuidance]:
        """Put the servers' guidance in effect; the guidance that was not already (each is given
        to the agent once per session, however many of the server's tools it loads)."""
        ctx = current_execution_ctx.get()
        if ctx is None:
            return []
        fresh = [e for server in dict.fromkeys(servers) if (e := put_in_effect(ctx, server))]
        # A subagent keeps its own, shorter-lived record; saving it would replace the session's.
        if fresh and not ctx.guidance_in_result:
            if remember := self._turn_callback("guidance_read"):
                await remember(ctx.session_id, dict(ctx.guidance_in_effect))
        return fresh

    async def put_skill_in_effect(self, name: str, body: str, source: str = "") -> bool:
        """Record an instruction skill as in effect for the session; whether it was not already.

        The text itself is the tool's result, which pruning leaves whole and compaction
        re-attaches; the record lets later turns know what the session loaded. A subagent's own
        record never replaces the session's.
        """
        ctx = current_execution_ctx.get()
        if ctx is None or ctx.guidance_in_result:
            return False
        if not put_skill_in_effect(ctx, name, body, source):
            return False
        if remember := self._turn_callback("skills_read"):
            await remember(ctx.session_id, dict(ctx.skills_in_effect))
        return True

    @staticmethod
    def add_standing_note(text: str, folder: str = "") -> bool:
        """Say in a context note, from the next step on, a repository's instructions, or those of
        its subfolder ``folder``; ``False`` when there is no such note to add them to."""
        ctx = current_execution_ctx.get()
        if ctx is None or ctx.guidance_in_result or not text.strip():
            return False
        if folder:
            ctx.folders_pending[folder] = text.strip()
        else:
            ctx.standing_pending.append(text.strip())
        return True

    async def load(self, names: list[str]) -> list[str]:
        """Load deferred tools for the rest of the session; returns the ones newly loaded."""
        ctx = current_execution_ctx.get()
        if ctx is None:
            return []
        fresh = [n for n in dict.fromkeys(names) if self.is_deferred(n)]
        if not fresh:
            return []
        ctx.loaded_tools.update(fresh)
        sorted_fresh = sorted(fresh, key=lambda n: (server_of(n), n))
        for n in sorted_fresh:
            if n not in ctx.loaded_tools_order:
                ctx.loaded_tools_order.append(n)
        if remember := self._turn_callback("tools_loaded"):
            await remember(ctx.session_id, fresh)
        return fresh

    @staticmethod
    def _normalize_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Translate common model parameter aliases into the tool's declared schema."""
        if name == "grep_search" and ("ignore_case" in arguments or "context" in arguments):
            normalized = dict(arguments)
            if "ignore_case" in normalized:
                ignore = normalized.pop("ignore_case")
                if "case_sensitive" not in normalized:
                    if isinstance(ignore, str):
                        normalized["case_sensitive"] = ignore.strip().lower() in (
                            "false",
                            "0",
                            "no",
                        )
                    else:
                        normalized["case_sensitive"] = not bool(ignore)
            if "context" in normalized:
                ctx_lines = normalized.pop("context")
                if "context_lines" not in normalized and str(ctx_lines).isdigit():
                    normalized["context_lines"] = int(ctx_lines)
            return normalized
        if name == "load_guidance" and "server" not in arguments:
            alias = arguments.get("name") or arguments.get("server_name")
            if alias:
                normalized = {
                    k: v for k, v in arguments.items() if k not in ("name", "server_name")
                }
                normalized["server"] = alias
                return normalized
        if name == "git_commit" and "message" not in arguments and "content" in arguments:
            normalized = dict(arguments)
            normalized["message"] = normalized.pop("content")
            return normalized
        if name == "update_task_checklist" and isinstance(arguments.get("tasks"), list):
            tasks = [
                {**t, "title": t.get("description") or t.get("text") or ""}
                if isinstance(t, dict)
                and not t.get("title")
                and (t.get("description") or t.get("text"))
                else t
                for t in arguments["tasks"]
            ]
            return {**arguments, "tasks": tasks}
        return arguments

    async def _dispatch(self, name: str, arguments: dict[str, Any]) -> str:
        arguments = self._normalize_arguments(name, arguments)
        provider = self._external_provider()
        if provider is not None and provider.owns(name):
            with keeping_files(partial(self._file_target, name)):
                return await provider.call(name, arguments)
        result = await self._mcp.call_tool(name, arguments)
        if hasattr(result, "content") and result.content:
            first = result.content[0]
            if hasattr(first, "text"):
                return str(first.text)
        if hasattr(result, "structured_content") and result.structured_content:
            structured = result.structured_content.get("result")
            if structured is not None:
                return str(structured)
        return str(result)

    def get_tool_definitions(self) -> list[ToolDefinition]:
        """Return ToolDefinitions formatted for ModelRequest consumption.

        The order is stable for a session (built-ins in registration order, then dynamic and
        external tools by server then name): tool schemas are part of the cached request prefix,
        so an MCP server answering its tool list in another order must not invalidate it.
        """
        return [
            *(
                definition_from_tool(tool)
                for name, tool in self._builtin_tools.items()
                if self._capability_missing(name) is None and not self._forge_unavailable(name)
            ),
            *sorted(self.visible_dynamic_tools(), key=lambda definition: definition.name),
            *sorted(
                self._external_definitions(),
                key=lambda definition: (server_of(definition.name), definition.name),
            ),
        ]

    def argument_hint(self, name: str, limit: int = 500) -> str:
        """The tool's parameters on one short line, for a call whose arguments could not be read.

        A model that wrote broken arguments once tends to repeat them (a real one pasted another
        tool's ``names`` list into a ``start`` field); the parser's message alone does not say
        what the arguments should have been.
        """
        definition = next((d for d in self.get_tool_definitions() if d.name == name), None)
        schema = definition.parameters_json_schema if definition is not None else {}
        properties = schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            return ""
        required = set(schema.get("required") or [])
        parts = [
            f"{key} ({spec.get('type', 'any') if isinstance(spec, dict) else 'any'}"
            f"{', required' if key in required else ''})"
            for key, spec in properties.items()
        ]
        line = "Its parameters: " + ", ".join(parts)
        return line if len(line) <= limit else line[: limit - 1] + "…"

    def _external_provider(self) -> ExternalToolProvider | None:
        ctx = current_execution_ctx.get()
        return ctx.callbacks.external_tools if ctx is not None else None

    def _external_definitions(self) -> list[ToolDefinition]:
        provider = self._external_provider()
        return provider.definitions() if provider is not None else []

    def catalog(self) -> list[ToolDefinition]:
        """Every tool the registry can expose, *including* toolset-scoped ones.

        Unlike ``get_tool_definitions`` this is not filtered by the current turn's enabled
        toolsets, so the admin catalog UI can show Slack/MCP tools too.
        """
        visible = self.get_tool_definitions()
        seen = {definition.name for definition in visible}
        extras = [
            definition for definition in self._dynamic_tools.values() if definition.name not in seen
        ]
        return [*visible, *extras]

    def toolset_of(self, name: str) -> str | None:
        """The toolset a dynamic tool belongs to, if any (e.g. ``"slack"``)."""
        return self._dynamic_tool_toolsets.get(name)

    def sandbox_tools(self) -> frozenset[str]:
        """Built-in tools that need a sandbox and have no sandbox-free form."""
        return frozenset(
            name
            for name, domain in self._builtin_domains.items()
            if domain in SANDBOX_DOMAINS and name not in SANDBOX_FREE_TOOLS
        )

    def domain_of(self, name: str) -> str | None:
        """The domain a built-in tool is declared in (e.g. ``"Git"``); ``None`` for any other."""
        return self._builtin_domains.get(name)
