"""What is recorded for a background child that ends without finishing its work."""

from __future__ import annotations

import dataclasses
import time

from specifications.interfaces.agent import SubagentRunRecord

CANCELLED_SUMMARY = "Cancelled before it finished."
NEVER_STARTED_SUMMARY = "Cancelled before it started."


def unfinished_result(record: SubagentRunRecord, status: str, summary: str) -> dict[str, object]:
    """A stored result for a run that has none of its own: whoever waits for it is answered."""
    return {
        "role": record.role,
        "task": record.task,
        "summary": summary,
        "status": status,
        "subagent_id": record.subagent_id,
        "background": True,
    }


def cancelled_run(record: SubagentRunRecord) -> SubagentRunRecord:
    """``record`` asked to stop. The replica running it reads this between its steps, and its own
    last write replaces the result with what the child had found."""
    return dataclasses.replace(
        record,
        status="cancelled",
        result=record.result or unfinished_result(record, "cancelled", CANCELLED_SUMMARY),
        updated_at=int(time.time()),
    )
