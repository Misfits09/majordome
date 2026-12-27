"""Knowledge bases, long-term memory and skills."""

import logging
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from agent_core.context import current_execution_ctx
from agent_core.standing import skill_remainder, skill_result
from agent_core.tools import memory_tools
from specifications.interfaces.agent import SkillInstructions

if TYPE_CHECKING:
    from agent_core.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


def register(registry: "ToolRegistry") -> None:
    @registry._tool(
        description=(
            "Search the knowledge bases (documents the organization uploaded: runbooks, "
            "standards, product notes) by meaning and by exact words. Searches every base "
            "you may read unless kb_id names one, by id or name; the answer names the bases."
        )
    )
    async def kb_search(
        query: Annotated[str, Field(description="Natural language question or search query.")],
        kb_id: Annotated[
            str | None,
            Field(description="Optional specific knowledge base ID to scope search."),
        ] = None,
        limit: Annotated[
            int, Field(description="Max result snippets to retrieve (default: 5).")
        ] = 5,
    ) -> str:
        search = registry._turn_callback("kb_search")
        if search:
            return str(await search(query, kb_id, limit))
        return f"Knowledge search requested for '{query}' (kb_id={kb_id})"

    @registry._tool(
        description=(
            "Persist a durable fact, preference, decision or convention for future "
            "sessions, in a sentence or two (2,000 characters at most). Use it deliberately "
            "for knowledge worth keeping across sessions; when it corrects a memory, pass "
            "that id as replaces. Never store secrets or credentials (they are refused)."
        )
    )
    async def remember(
        content: Annotated[
            str, Field(description="The durable statement to remember, in one clear sentence.")
        ],
        kind: Annotated[
            Literal["fact", "preference", "decision", "convention"],
            Field(description="Category of the memory (default: fact)."),
        ] = "fact",
        scope: Annotated[
            Literal["user", "org", "session"],
            Field(description="Who the memory applies to (default: user)."),
        ] = "user",
        replaces: Annotated[
            str | None,
            Field(description="Id of the memory this one corrects, as recall lists it."),
        ] = None,
    ) -> str:
        return await memory_tools.remember(
            registry._on_memory_remember_callback, content, kind, scope, replaces
        )

    @registry._tool(
        description=(
            "Search durable long-term memories relevant to a query and return the best "
            "matches. Use it before answering questions about past decisions, "
            "conventions or preferences."
        )
    )
    async def recall(
        query: Annotated[
            str, Field(description="Natural-language description of what to remember.")
        ],
        scope: Annotated[
            Literal["user", "org", "session"] | None,
            Field(description="Optional scope to restrict the search to."),
        ] = None,
        limit: Annotated[int, Field(description="Maximum memories to return (default: 5).")] = 5,
    ) -> str:
        return await memory_tools.recall(registry._on_memory_recall_callback, query, scope, limit)

    @registry._tool(
        description=(
            "Delete one of this person's memories, when they ask to forget it or it is wrong "
            "with nothing to put in its place. Takes the id recall lists; organization "
            "memories are removed by a person, not by this tool."
        )
    )
    async def forget(
        memory_id: Annotated[str, Field(description="The memory's id, such as mem_1a2b…")],
    ) -> str:
        return await memory_tools.forget(registry._on_memory_forget_callback, memory_id)

    @registry._tool(
        description=(
            "Load or run a skill from the organization's library (the available names are listed "
            "under [Skills] in your instructions). An instruction skill returns its full "
            "instructions for you to follow; a code skill runs with the given arguments. Call it "
            "before starting work the skill covers."
        )
    )
    async def execute_skill(
        skill_name: Annotated[
            str, Field(description="Name of the skill, exactly as listed under [Skills].")
        ],
        arguments: Annotated[
            dict[str, Any],
            Field(description="A code skill's inputs, or what an instruction skill is for; or {}."),
        ],
    ) -> str:
        run_skill = registry._turn_callback("execute_skill")
        if not run_skill:
            return f"Skill '{skill_name}' execution requested with arguments {arguments}"
        result = await run_skill(skill_name, arguments)
        if not isinstance(result, SkillInstructions):
            return str(result)
        if not result.body.strip():
            return f"Skill '{result.name}' has no content."
        ctx = current_execution_ctx.get()
        if ctx is not None and ctx.skill_texts.get(result.name) == result.body.strip():
            if (rest := skill_remainder(result.name, result.body)) is not None:
                return rest
            return (
                f"The instructions of skill '{result.name}' are already in this conversation, "
                "unchanged; follow them."
            )
        await registry.put_skill_in_effect(result.name, result.body, result.source)
        return skill_result(result.name, result.body)
