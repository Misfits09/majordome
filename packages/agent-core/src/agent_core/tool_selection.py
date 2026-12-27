"""Which tools a turn may use, which of them each request carries, and what the prompt says of the
others."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace

from agent_core.context import ContextManager, ExecutionContext, current_execution_ctx
from agent_core.guidance import in_effect_at_turn_start, render_index, servers_of_tools
from agent_core.standing import skills_at_turn_start
from agent_core.subagent_roles import with_role_enum
from agent_core.subagent_scope import DELEGATION_TOOLS
from agent_core.tool_loading import (
    ALWAYS_LOADED,
    ESSENTIAL_TOOLS,
    catalogue,
    deferred_names,
    loading_for_window,
    with_companions,
)
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.switches import switched_off_tools
from specifications.interfaces.agent import SubagentConfig, SystemPrompt, TurnPolicy
from specifications.interfaces.llm import ToolDefinition

LOADING_TOOLS = ALWAYS_LOADED - {"load_guidance"}


class ToolSelector:
    """The registry's tools as one turn sees them."""

    def __init__(
        self,
        registry: ToolRegistry,
        context_manager: ContextManager,
        roles: Callable[[], Mapping[str, SubagentConfig]],
    ) -> None:
        self._registry = registry
        self._context_manager = context_manager
        self._roles = roles

    def denied_for(
        self, denied_tools: frozenset[str] | None, policy: TurnPolicy | None
    ) -> frozenset[str]:
        """The transport's denied tools, plus the tools the agent's switches leave out."""
        denied = denied_tools or frozenset()
        policy = policy or TurnPolicy()
        if not policy.sandbox_enabled:
            denied |= self._registry.sandbox_tools()
        return denied | switched_off_tools(policy)

    def allowed(self, whitelisted_tools: list[str] | None) -> list[ToolDefinition]:
        """Every tool the turn may use, loaded or not."""
        ctx = current_execution_ctx.get()
        denied = ctx.denied_tools if ctx is not None else frozenset()
        all_tools = [
            with_role_enum(t, self._roles()) if t.name in DELEGATION_TOOLS else t
            for t in self._registry.get_tool_definitions()
            if t.name not in denied
        ]
        if whitelisted_tools is None or "*" in whitelisted_tools:
            return all_tools
        listed = with_companions(whitelisted_tools)
        allowed = [tool for tool in all_tools if tool.name in listed]
        loading = ctx.policy.tool_loading if ctx is not None else None
        needed = {"load_guidance"}  # already out of ``all_tools`` for a turn without guidance
        if loading is not None and deferred_names(
            allowed, loading, self._registry.enabled_for_this_turn
        ):
            # A deferred tool is only usable through the loading tools, whatever the agent's list says.
            needed |= LOADING_TOOLS
        if ctx is not None and ctx.plan_mode:
            needed.add("exit_plan_mode")
        if self._registry.enabled_for_this_turn("deliver"):
            needed.add("deliver")
        # An agent's list never takes away what a platform gate sends it to (ESSENTIAL_TOOLS).
        allowed += [
            t
            for t in all_tools
            if t.name not in listed
            and (t.name in needed & ESSENTIAL_TOOLS or self._registry.granted(t.name))
        ]
        return allowed

    def for_request(self, whitelisted_tools: list[str] | None) -> list[ToolDefinition]:
        """The definitions a request carries: allowed tools, without deferred unloaded ones.

        A loaded tool goes at the end, so the definitions before it stay cached; the system
        prompt and the conversation, which come after the tools, are read again. That is why
        only MCP tools are deferred, unless the window is small (tool_loading.py).
        """
        allowed = self.allowed(whitelisted_tools)
        ctx = current_execution_ctx.get()
        if ctx is None or not ctx.deferred_tools:
            return [t for t in allowed if not self._registry.is_deferred(t.name)]

        allowed_map = {t.name: t for t in allowed}
        base_tools = [t for t in allowed if t.name not in ctx.deferred_tools]
        base_names = {t.name for t in base_tools}
        appended_tools = [
            allowed_map[name]
            for name in getattr(ctx, "loaded_tools_order", [])
            if name in allowed_map and name not in base_names
        ]
        return [*base_tools, *appended_tools]

    def defer(
        self,
        exec_ctx: ExecutionContext,
        whitelisted_tools: list[str] | None,
        system_prompt: str | None,
        system_prompt_parts: SystemPrompt | None,
        model: str,
    ) -> tuple[str | None, SystemPrompt | None]:
        """Decide which allowed tools wait for ``load_tools`` and list them in the prompt.

        The list names every deferred tool, loaded or not, so the prompt does not change as the
        agent loads tools.
        """
        loading = loading_for_window(
            exec_ctx.policy.tool_loading,
            self.allowed(whitelisted_tools),
            model,
            self._context_manager.figures(model, exec_ctx.policy.generation)["context_limit"],
        )
        exec_ctx.policy = replace(exec_ctx.policy, tool_loading=loading)
        allowed = self.allowed(whitelisted_tools)
        deferred = deferred_names(allowed, loading, self._registry.enabled_for_this_turn)
        exec_ctx.deferred_tools = deferred
        exec_ctx.loaded_tools = set(loading.loaded) & deferred
        exec_ctx.loaded_tools_order = [n for n in loading.loaded if n in deferred]
        self._settle_guidance(exec_ctx, allowed)
        self._settle_skills(exec_ctx)
        listed = "".join(
            (
                catalogue(deferred),
                render_index(exec_ctx.guidance_by_server.values()),
            )
        )
        if not listed:
            return system_prompt, system_prompt_parts
        if system_prompt_parts is not None:
            return system_prompt, replace(
                system_prompt_parts, stable=f"{system_prompt_parts.stable}\n{listed}"
            )
        return f"{system_prompt or ''}\n{listed}".strip(), None

    def _settle_guidance(self, exec_ctx: ExecutionContext, allowed: list[ToolDefinition]) -> None:
        """Which MCP servers have guidance, and which of it the turn starts with.

        Guidance for servers the turn cannot use is left out; a turn with none loses the
        ``load_guidance`` tool too, so servers without guidance cost no tokens at all.
        """
        guidance = exec_ctx.policy.mcp_guidance
        reachable = servers_of_tools(t.name for t in allowed)
        exec_ctx.guidance_by_server = {
            g.server: g for g in guidance.servers if g.server in reachable
        }
        if not exec_ctx.guidance_by_server:
            exec_ctx.denied_tools = exec_ctx.denied_tools | {"load_guidance"}
            return
        usable = replace(guidance, servers=tuple(exec_ctx.guidance_by_server.values()))
        loaded = servers_of_tools(
            [t.name for t in allowed if t.name not in exec_ctx.deferred_tools]
            + list(exec_ctx.loaded_tools)
        )
        exec_ctx.guidance_in_effect = in_effect_at_turn_start(usable, loaded)

    @staticmethod
    def _settle_skills(exec_ctx: ExecutionContext) -> None:
        """The skills the turn starts with: those the session put in effect and can still use."""
        chosen = skills_at_turn_start(exec_ctx.policy.skills)
        exec_ctx.skill_texts = dict(chosen)
        exec_ctx.skills_in_effect = {name: exec_ctx.policy.skills.read[name] for name in chosen}
