"""What a turn does when its steps go round in circles: a word to the agent, then to the person."""

from __future__ import annotations

import json
import uuid
from typing import Any

from agent_core.human_gates import HumanGates
from agent_core.outcomes import exit_code, refused
from agent_core.progress import ABORT_OPTIONS, ABORT_TURN, LoopDetectionResult, ProgressTracker
from agent_core.tools.patch_files import edited_paths
from agent_core.turn_run import OrchestratorState, SessionStates, TurnRun
from specifications.interfaces.agent import InteractiveQuestion
from specifications.interfaces.llm import ChatMessage


def record_toolless_step(run: TurnRun) -> None:
    """Count a step without a tool call that does not end the turn."""
    if detected := run.progress_tracker.record_monologue_step(has_tool_calls=False):
        run.next_notes.append(detected.suggested_nudge)


def _result_of(conversation: list[ChatMessage], call: dict[str, Any]) -> str:
    for message in reversed(conversation):
        if message.role == "tool" and message.tool_call_id == call.get("id"):
            return message.content or ""
    return ""


def _check_call(
    tracker: ProgressTracker, name: str, raw_args: str, output: str
) -> LoopDetectionResult | None:
    try:
        args = json.loads(raw_args) if raw_args.strip() else {}
    except Exception:
        args = {}

    if name == "bash_exec":
        code = exit_code(name, output) or int(refused(name, output))
        return tracker.record_command(str(args.get("command", "")), code)

    if name in ("file_edit", "file_write", "apply_patch"):
        content = str(
            args.get("content")
            or args.get("replacement_block")
            or args.get("patch")
            or args.get("diff")
            or args.get("patch_content")
            or output
        )
        before = str(args["target_block"]) if args.get("target_block") else None
        found = [
            tracker.record_file_edit(path, content, before_content=before)
            for path in edited_paths(name, args)
        ]
        return next((result for result in found if result), None)

    return None


class ProgressPolicy:
    """Watches the tool calls of each step for failure and edit/revert loops."""

    def __init__(self, gates: HumanGates, states: SessionStates) -> None:
        self._gates = gates
        self._states = states

    async def after_calls(self, run: TurnRun, tool_calls: dict[int, dict[str, Any]]) -> None:
        tracker = run.progress_tracker
        tracker.record_monologue_step(has_tool_calls=True)
        signatures: list[tuple[str, str]] = []
        mutations_before = tracker._mutations_count
        for call in tool_calls.values():
            name = str(call.get("name") or "")
            if not name:
                continue
            raw_args = str(call.get("arguments") or "{}")
            signatures.append((name, raw_args))
            detected = _check_call(tracker, name, raw_args, _result_of(run.conversation, call))
            if detected is not None and await self._react_to(run, detected):
                return
        mutated = tracker._mutations_count != mutations_before
        if signatures and (repeated := tracker.record_step_signature(signatures, mutated=mutated)):
            await self._react_to(run, repeated)

    async def _react_to(self, run: TurnRun, detected: LoopDetectionResult) -> bool:
        """Whether what was detected called for a decision."""
        if detected.level == 1:
            run.next_notes.append(detected.suggested_nudge)
        elif detected.level == 2:
            await self.decide(run, detected)
            return True
        return False

    async def decide(self, run: TurnRun, stuck: LoopDetectionResult) -> None:
        """Present an interactive decision card when progress is stuck in a loop."""
        if run.exec_ctx.policy.permission_mode != "ask":
            # Only a session that asked to approve actions is paused for a person: autonomous
            # sessions run for hours unattended, and a question there parks the agent until
            # someone happens to look. They get the warning and change course themselves.
            run.next_notes.append(
                f"[Progress warning: {stuck.reason} Stop repeating what has not worked: diagnose "
                "the cause or take another approach, and if you are blocked say so in your "
                "answer.]"
            )
            return

        options = stuck.options or ["Try a different approach", ABORT_TURN]
        question = InteractiveQuestion(
            question_id=f"q_loop_{uuid.uuid4().hex[:8]}",
            question_text=stuck.question_text
            or "The task appears stuck. How would you like to proceed?",
            options=options,
            is_multi_select=False,
            default_recommended_option=options[0],
        )
        selected_options, custom_text = await self._gates.ask(
            run.session_id, run.event_queue, question, announce_pause=False
        )
        self._states[run.session_id] = OrchestratorState.RUNNING.value
        chosen = (
            selected_options[0] if selected_options else (custom_text or "Try a different approach")
        )
        # The option itself, never words in a free answer ("do not abort, try the other flag").
        if chosen in ABORT_OPTIONS:
            if run.exec_ctx.callbacks.stop is not None:
                run.exec_ctx.callbacks.stop.mark()
            run.next_notes.append(
                "The user requested to abort this turn due to repeated loop detection."
            )
        else:
            run.next_notes.append(
                f"[User Direction: {chosen}. Stop repeating the previous action and change strategy.]"
            )
