"""Nobody approves in a thread what the thread did not show them, or did not say it left out."""

from __future__ import annotations

from typing import Any

import pytest
from agent_core.permissions import approval_details, gated_call
from slack_assistant.gate_posts import ApprovalView, approval_view

from specifications.interfaces.session import SessionRecord
from specifications.interfaces.turn_marks import MAX_GATE_TEXT, keep_gate, open_gates

LEFT_OUT = "Not all of it is shown here"


def _shown_after_a_handover(payload: dict[str, Any]) -> ApprovalView:
    """What the replica that takes the bot over shows, from the session's record."""
    record = SessionRecord(
        session_id="s", tenant_org_id="o", tenant_user_id="u", title="t", conversation_history=[]
    )
    keep_gate(record, "g", "approval", payload)
    return approval_view(open_gates(record)["g"]["payload"], attach=True, where="in the session")


@pytest.mark.parametrize("field", ["diff", "command_or_path"])
def test_a_long_change_or_plan_is_whole_after_a_handover_or_said_to_be_cut(field: str) -> None:
    long = "x" * 19_000 + " THE LAST LINE"
    view = _shown_after_a_handover({"action_type": "exit_plan_mode", field: long})
    assert view.files[0].content.endswith("THE LAST LINE")
    assert LEFT_OUT not in view.context

    view = _shown_after_a_handover(
        {"action_type": "exit_plan_mode", field: "x" * MAX_GATE_TEXT * 2}
    )
    assert len(view.files[0].content) <= MAX_GATE_TEXT
    assert LEFT_OUT in view.context


@pytest.mark.parametrize("title", ["{{name}} is not escaped", '{"title": "x"}', "{}"])
def test_a_title_that_looks_like_json_does_not_hide_the_text_to_approve(title: str) -> None:
    call = {"action": "create", "repository": "acme/api", "title": title, "body": "THE BODY"}
    view = approval_view(
        {
            "action_type": "forge_issues",
            "command_or_path": gated_call("forge_issues", call).description,
            "arguments": approval_details("forge_issues", call, "acme/api").arguments,
            "repository": "acme/api",
        },
        attach=True,
        where="in the session",
    )
    assert "THE BODY" in view.description
