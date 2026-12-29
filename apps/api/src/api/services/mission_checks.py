"""A mission's required check: what the ``github_check`` delivery reports, decided by the platform.

The check fails closed. The agent's verdict is reported only when the run handed one to
``deliver`` and every pre-check passed; a run without a verdict, a failed run and a failed (or
missing) pre-check each report ``failure``. The run's item (``mission_runs.item``) keeps the check
run the platform opened when the run started (``CHECK_KEY``) and the pre-checks' results
(``PRE_CHECKS_KEY``): the agent can change neither.
"""

from __future__ import annotations

import os
from typing import Any

from api.auth.origin import public_base_url
from api.services.mission_records import PERSONAL_RUN_KEY, SCHEMA_KEY
from specifications.interfaces.automation import (
    CHECK_CONCLUSIONS,
    MAX_CHECK_SUMMARY_CHARS,
    MAX_CHECK_TITLE_CHARS,
    Mission,
    TriggerEvent,
)

# The run item's keys: {"id", "name", "head_sha"} of the opened check run, and the pre-checks'
# results [{"name", "exit_code", "output"}] (``exit_code`` -1: it could not run or timed out).
CHECK_KEY = "check"
PRE_CHECKS_KEY = "pre_checks"
IN_PROGRESS_TITLE = "Review in progress"
IN_PROGRESS_SUMMARY = "The review of this commit is running. The check stays pending until it ends."


# A gate session's agent may not report a commit's status itself: its verdict is ``deliver``.
CHECKS_REFUSAL = (
    "This session is a mission's review, and its verdict on the commit is reported by the "
    "platform: check runs and commit statuses cannot be written from here. Hand your verdict to "
    "`deliver`; reading checks and every other GitHub call work as usual."
)


PERSONAL_CHECKS_REFUSAL = (
    "This session runs one person's own mission, which may not report a commit's check or "
    "status: check runs and commit statuses cannot be written from here. Reading checks and "
    "every other GitHub call work as usual."
)


def checks_refusal_of(metadata: Any) -> str:
    """Why the session's agent may not write checks or statuses; empty when it may (every
    session but those of a mission with a ``github_check`` delivery, and of a personal mission
    unless the deployment lets those report checks)."""
    if isinstance(metadata, dict) and metadata.get(PERSONAL_RUN_KEY) and not _personal_allowed():
        return PERSONAL_CHECKS_REFUSAL
    schema = metadata.get(SCHEMA_KEY) if isinstance(metadata, dict) else None
    parts = schema.get("properties") if isinstance(schema, dict) else None
    return CHECKS_REFUSAL if isinstance(parts, dict) and "github_check" in parts else ""


def of_another_run(output: Any, run_id: str, schema: dict[str, Any]) -> bool:
    """Whether a verdict names a run other than the session's current one: the review of an
    earlier push (or base) still working when a newer one started."""
    part = output.get("github_check") if isinstance(output, dict) else None
    asked = (schema.get("properties") or {}).get("github_check") or {}
    if not isinstance(part, dict) or "run" not in (asked.get("properties") or {}):
        return False
    return "run" in part and part["run"] != run_id


PERSONAL_CHECKS_ENV = "MAJORDOME_PERSONAL_MISSION_CHECKS"


def may_report_check(mission: Mission) -> bool:
    """Whether the mission may report a check run. One person's own mission may not: a ruleset
    can require a check by its name, and the organization's App would report it on their word.
    ``MAJORDOME_PERSONAL_MISSION_CHECKS=allow`` gives it back to deployments that relied on it."""
    return mission.scope != "user" or _personal_allowed()


def _personal_allowed() -> bool:
    return os.getenv(PERSONAL_CHECKS_ENV, "").strip().lower() == "allow"


def checks_commit(event: TriggerEvent) -> bool:
    """Whether the event names a GitHub pull request's commit a check can be reported on."""
    return event.source == "github_pr" and bool(event.repository and event.head_sha)


def details_url(session_id: str) -> str:
    """The run's session in the cockpit, linked from the check ("Details"), when the public
    address is configured."""
    base = public_base_url()
    return f"{base}/chat/{session_id}" if base and session_id else ""


def _failed_pre_checks(item: dict[str, Any]) -> list[str]:
    results = item.get(PRE_CHECKS_KEY)
    if not isinstance(results, list):
        return ["- The pre-checks did not run: the review cannot pass without them."]
    lines: list[str] = []
    for result in results:
        if not isinstance(result, dict) or result.get("exit_code") == 0:
            continue
        code = result.get("exit_code")
        why = "could not run" if code == -1 else f"exited with code {code}"
        output = str(result.get("output") or "").strip()
        block = f"\n\n```\n{output}\n```" if output else ""
        lines.append(f"- **{result.get('name')}** {why}.{block}")
    return lines


def no_verdict(reason: str) -> dict[str, str]:
    return {
        "conclusion": "failure",
        "title": "The review did not complete",
        "summary": f"{reason} This check fails until a review of this commit completes: push a "
        "new commit, or close and reopen the pull request.",
    }


def verdict(
    part: dict[str, Any] | None, item: dict[str, Any], *, has_pre_checks: bool
) -> tuple[dict[str, str], str]:
    """What the check reports, and why the delivery counts as failed when it does (the run gave
    no verdict). ``part`` is the agent's ``github_check`` result, already checked against its
    schema; ``has_pre_checks``: the mission defines pre-checks, so their results must say pass."""
    error = "" if part is not None else "the run did not call `deliver` with a result for it"
    chosen = (
        {
            "conclusion": str(part.get("conclusion")),
            "title": str(part.get("title") or ""),
            "summary": str(part.get("summary") or ""),
        }
        if part is not None
        else no_verdict("The review ended without a verdict.")
    )
    if chosen["conclusion"] not in CHECK_CONCLUSIONS:
        chosen["conclusion"] = "failure"
    failing = _failed_pre_checks(item) if has_pre_checks else []
    if failing:
        chosen = {
            "conclusion": "failure",
            "title": chosen["title"] if chosen["conclusion"] == "failure" else "Pre-checks failed",
            "summary": "**Pre-checks failed**: the check fails whatever the review concludes.\n\n"
            + "\n".join(failing)
            + "\n\n---\n\n"
            + chosen["summary"],
        }
    chosen["title"] = chosen["title"][:MAX_CHECK_TITLE_CHARS] or "Review"
    chosen["summary"] = chosen["summary"][:MAX_CHECK_SUMMARY_CHARS]
    return chosen, error
