"""What of a session's metadata leaves the server.

The platform keeps its own working state there too: the agent's plan and progress files, up to
50,000 characters each, are given back to the agent and shown to nobody.
"""

from typing import Any

# The agent's `.majordome/PLAN.md` and `PROGRESS.md`, as the last turn left them.
WORKING_FILES = frozenset({"plan_md", "progress_md"})

# What a list of sessions shows of each: its state, its agent and model, where it comes from.
LISTED = frozenset(
    {
        "agent_id",
        "awaiting_input",
        "chat_direct",
        "chat_permalink",
        "chat_platform",
        "forked_from",
        "git_repo",
        "github_issue",
        "github_repo",
        "harness_threads",
        "inference_mode",
        "last_turn_status",
        "mission_id",
        "origin_url",
        "permission_mode",
        "reasoning_effort",
        "selected_model",
        "slack_channel_id",
        "slack_is_dm",
        "slack_permalink",
        "slack_private",
        "slack_thread_ts",
        "ticket_key",
        "trigger_source",
    }
)


def shown_metadata(metadata: Any) -> dict[str, Any]:
    known = metadata if isinstance(metadata, dict) else {}
    return {key: value for key, value in known.items() if key not in WORKING_FILES}


def listed_metadata(metadata: Any) -> dict[str, Any]:
    known = metadata if isinstance(metadata, dict) else {}
    return {key: value for key, value in known.items() if key in LISTED}
