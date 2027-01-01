"""Interactive approvals and questions answered from Slack buttons."""

import asyncio
import json
import logging
from typing import Any

from slack_bolt.context.respond.async_respond import AsyncRespond
from slack_bolt.context.say.async_say import AsyncSay

from slack_assistant.block_kit import (
    OPTION_INDEX_MARK,
    QUESTION_CHECKBOXES_ACTION_ID,
    SESSION_BLOCK_PREFIX,
    build_decision_blocks,
    build_other_answer_modal,
    session_of_block,
)
from slack_assistant.shortcuts import is_stop_request
from slack_assistant.state import SlackAssistantState
from slack_assistant.text_limits import without_broadcasts
from specifications.interfaces.agent import AnswerNotTakenError
from specifications.interfaces.chat import left_running_note
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.session import (
    SessionRecord,
    earlier_requester,
    turn_author,
    who_may_stop,
)
from specifications.interfaces.turn_marks import open_gates

logger = logging.getLogger(__name__)

STOPPED_FOR_GOOD = "⏹️ Stopped: I will not resume this on my own."


class SlackGatesMixin(SlackAssistantState):
    """Interactive approvals and questions answered from Slack buttons."""

    def _gate_context(self, body: dict[str, Any]) -> tuple[str, str, str, str]:
        """(session_id, value, thread_ts, clicking Slack user) of an interactive-component click."""
        actions = body.get("actions", [])
        value = str(actions[0].get("value", "")) if actions else ""
        channel_id = str(body.get("channel", {}).get("id", ""))
        container = body.get("container", {})
        thread_ts = str(container.get("thread_ts", ""))
        clicker = str(body.get("user", {}).get("id", ""))
        # A private request's gates are ephemeral and only its requester sees them, so the
        # clicker names the private session.
        private_for = clicker if container.get("is_ephemeral") else None
        known = self._gate_owners.get(value)
        # Buttons sent by direct message carry their session (no thread names it there). Who
        # may answer is still checked against the session's requester.
        block_id = str(actions[0].get("block_id", "")) if actions else ""
        session_id = (
            known[0]
            if known is not None
            else session_of_block(block_id)
            if block_id.startswith(SESSION_BLOCK_PREFIX)
            else self.get_session_id(channel_id, thread_ts, private_for=private_for)
            if thread_ts
            else ""
        )
        return session_id, value, thread_ts, clicker

    async def _asker_of(self, record: SessionRecord) -> str | None:
        """The Slack user whose request the session's latest turn is, wherever they asked it;
        None when the platform does not know them in Slack."""
        author = turn_author(record)
        if author is None or self._slack_user_fn is None:
            return author
        if known := await self._slack_user_fn(record.tenant_org_id, author):
            return known
        # A member matched by their e-mail address has no Slack account on record: whoever wrote
        # in the thread may be them.
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        for key in ("slack_turn_requester", "slack_user_id"):
            writer = str(metadata.get(key) or "")
            if writer and await self._is_one_of(record, writer, (author,)):
                return writer
        return None

    async def _is_one_of(
        self, record: SessionRecord, slack_user: str, people: tuple[str, ...]
    ) -> bool:
        """Whether ``slack_user`` is one of these members or guests, by the rule that decides who
        they are when they write."""
        if self._slack_user_fn is None:
            return slack_user in people
        for person in people:
            if await self._slack_user_fn(record.tenant_org_id, person) == slack_user:
                return True
        policy = await self._load_org_policy(record.tenant_org_id)
        member = await self._linked_member(slack_user, record.tenant_org_id, policy)
        return member is not None and member[0] in people

    async def _is_theirs(self, session_id: str, slack_user: str, *, to_stop: bool = False) -> bool:
        """Whether the session's latest turn is ``slack_user``'s to answer (or to stop), from the
        stored session (any replica, any time)."""
        if self.session_store is None or not slack_user:
            return False
        try:
            record = await self.session_store.get_session(session_id, include_history=False)
            if record is None:
                return False
            author = turn_author(record)
            if author is None:
                return await self._asked_before_upgrade(session_id, slack_user)
            people = who_may_stop(record) if to_stop else (author,)
            return await self._is_one_of(record, slack_user, people)
        except Exception as err:
            logger.warning("Could not look up the requester of %s: %s", session_id, err)
            return False

    async def _asked_before_upgrade(self, session_id: str, slack_user: str) -> bool:
        """The same, for a session whose latest turn ran before turns kept whose they are."""
        assert self.session_store is not None
        record = await self.session_store.get_session(session_id)
        earlier = earlier_requester(record) if record is not None else None
        if record is None or earlier is None or earlier.chat_user_id != slack_user:
            return False
        member = earlier.then_member
        return member is None or await self._is_one_of(record, slack_user, (member,))

    async def _may_stop(self, session_id: str, user: str) -> bool:
        """Whether the turn that runs, or the request about to start one, is ``user``'s."""
        if await self._is_theirs(session_id, user, to_stop=True):
            return True
        record = await self._session_record(session_id)
        if record is not None and record.is_processing:
            return False
        return self._awaiting_requesters(session_id) == {user}

    async def _may_answer(self, gate_id: str, session_id: str, clicker: str, team_id: str) -> bool:
        """Only the person who started the turn may answer its questions and approvals.

        In a shared channel anyone can click a button, so the click is checked against the
        person the turn is for, who may have asked it from the web app. The in-memory record is
        the fast path; after a restart, or on another replica, what the session keeps of its
        latest turn decides. The orchestrator still refuses a gate that is not actually pending.
        """
        owner = self._gate_owners.get(gate_id)
        if owner is not None:
            return owner[0] == session_id and owner[1] == clicker
        directly = await self._may_answer_directly(gate_id, session_id, clicker, team_id)
        if directly is not None:
            return directly
        return await self._is_theirs(session_id, clicker)

    async def _bind_click_tenant(self, body: dict[str, Any]) -> None:
        """Scope database access to the clicking workspace's organization (no event did it)."""
        team = str(
            (body.get("team") or {}).get("id") or (body.get("user") or {}).get("team_id") or ""
        )
        self._bind_tenant(await self._workspace_org(team or self.team_id or ""))

    async def _resolve_approval(
        self, body: dict[str, Any], respond: AsyncRespond, *, approved: bool
    ) -> None:
        await self._bind_click_tenant(body)
        session_id, action_id, _, clicker = self._gate_context(body)
        if not (
            session_id
            and action_id
            and await self._may_answer(action_id, session_id, clicker, team_of(body))
        ):
            await _tell(respond, "Only the person who asked can answer this approval.")
            return
        try:
            if self._answer_approval_fn is not None:
                team = team_of(body) or self.team_id or ""
                org_id = await self._workspace_org(team)
                member = await self._linked_member(
                    clicker, org_id, await self._load_org_policy(org_id)
                )
                await self._answer_approval_fn(
                    session_id, action_id, approved, clicker, team, member[0] if member else None
                )
            else:
                await self.orchestrator.submit_human_approval(
                    session_id=session_id, action_id=action_id, approved=approved
                )
        except KeyError:
            await _decided(respond, "This approval has already been answered or expired.")
            return
        except PermissionError as err:
            await _tell(respond, str(err))
            return
        self._gate_owners.pop(action_id, None)
        verdict = "✅ *Approved*" if approved else "❌ *Rejected*"
        await _decided(respond, f"{verdict} by <@{clicker}>: {_gate_title(body)}")

    async def _resolve_question(
        self, body: dict[str, Any], respond: AsyncRespond, say: AsyncSay
    ) -> None:
        session_id, value, _, _ = self._gate_context(body)
        question_id, _, option = value.partition(":")
        action = (body.get("actions") or [{}])[0]
        label = str((action.get("text") or {}).get("text") or "")
        await self._answer_from_click(
            body, respond, say, session_id, question_id, [(option, label)] if option else []
        )

    async def _submit_checked_options(
        self, body: dict[str, Any], respond: AsyncRespond, say: AsyncSay
    ) -> None:
        session_id, question_id, _, _ = self._gate_context(body)
        await self._answer_from_click(
            body, respond, say, session_id, question_id, _checked_options(body)
        )

    async def _answer_from_click(
        self,
        body: dict[str, Any],
        respond: AsyncRespond,
        say: AsyncSay,
        session_id: str,
        question_id: str,
        picked: list[tuple[str, str]],
    ) -> None:
        """``picked`` are the chosen options as their message carries them: (value, label)."""
        await self._bind_click_tenant(body)
        clicker = str((body.get("user") or {}).get("id", ""))
        if not picked:
            await _tell(respond, "Pick at least one option, or answer with *Other…*.")
            return
        if not (
            session_id and await self._may_answer(question_id, session_id, clicker, team_of(body))
        ):
            await _tell(respond, "Only the person who asked can answer this question.")
            return
        options = await self._option_texts(session_id, question_id, picked)
        chosen = ", ".join(f"*{option}*" for option in options)
        try:
            if await self._answer_question(session_id, question_id, options, None, body):
                await _decided(respond, f"Selected {chosen} (<@{clicker}>)")
            elif await self._continue_after_restart(
                session_id,
                question_id,
                options,
                None,
                channel_id=str((body.get("channel") or {}).get("id", "")),
                thread_ts=self._gate_context(body)[2],
                user_id=clicker,
                team_id=str((body.get("team") or {}).get("id", "")),
                say=say,
            ):
                await _decided(respond, f"Selected {chosen} — picking the work back up.")
            else:
                await _decided(respond, "This question has already been answered or expired.")
        except AnswerNotTakenError as err:
            await _tell(respond, str(err))  # the card stays, to be answered again

    async def _option_texts(
        self, session_id: str, question_id: str, picked: list[tuple[str, str]]
    ) -> list[str]:
        """The options a click chose, in full: they travel as their index."""
        options = self._question_options.get(question_id)
        if options is None:
            record = await self._session_record(session_id)
            gate = open_gates(record).get(question_id) if record is not None else None
            options = ((gate or {}).get("payload") or {}).get("options") or []
        chosen = []
        for value, label in picked:
            if not value.startswith(OPTION_INDEX_MARK):
                chosen.append(value)  # a message posted by an earlier version
                continue
            index = int(value.removeprefix(OPTION_INDEX_MARK))
            # No record of the question left: what the message shows of the option.
            chosen.append(
                str(options[index]) if index < len(options) else label.removeprefix("⭐ ")
            )
        return chosen

    async def _answer_question(
        self,
        session_id: str,
        question_id: str,
        options: list[str],
        custom_text: str | None,
        body: dict[str, Any],
    ) -> bool:
        """Give the running turn its answer; False when no turn waits on the question."""
        directly = await self._answer_directly(session_id, question_id, options, custom_text, body)
        if directly is not None:
            return directly
        try:
            await self.orchestrator.submit_question_answer(
                session_id=session_id,
                question_id=question_id,
                selected_options=options,
                custom_text=custom_text,
            )
        except KeyError:
            return False
        self._gate_owners.pop(question_id, None)
        if self.event_bus is not None:
            await self.event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.DECISION_SUBMITTED,
                    payload={
                        "question_id": question_id,
                        "selected_options": options,
                        "custom_text": custom_text,
                    },
                )
            )
        if self._clear_stored_question_fn is not None:
            org_id = await self._workspace_org(team_of(body) or self.team_id or "")
            await self._clear_stored_question_fn(session_id, org_id or "default_org")
        return True

    async def _open_other_answer(self, body: dict[str, Any]) -> None:
        """**Other…**: a form for a free answer, which the requester alone may send."""
        session_id, question_id, thread_ts, _ = self._gate_context(body)
        message = body.get("message") or {}
        question_text = next(
            (
                str((block.get("text") or {}).get("text") or "").strip("❓ *")
                for block in message.get("blocks") or []
                if block.get("type") == "section"
            ),
            "Your answer",
        )
        metadata = json.dumps(
            {
                "session_id": session_id,
                "question_id": question_id,
                "channel_id": str((body.get("channel") or {}).get("id", "")),
                "thread_ts": thread_ts,
                "message_ts": str(message.get("ts") or ""),
                "team_id": team_of(body),
            }
        )
        try:
            await self.app.client.views_open(
                trigger_id=str(body.get("trigger_id", "")),
                view=build_other_answer_modal(question_text, metadata),
            )
        except Exception as err:
            logger.warning("Could not open the answer form: %s", err)

    async def _submit_other_answer(self, body: dict[str, Any], view: dict[str, Any]) -> None:
        try:
            meta = json.loads(str(view.get("private_metadata") or "{}"))
        except ValueError:
            return
        answer = str(
            (((view.get("state") or {}).get("values") or {}).get("answer") or {})
            .get("text", {})
            .get("value")
            or ""
        ).strip()
        clicker = str((body.get("user") or {}).get("id", ""))
        session_id, question_id = str(meta.get("session_id", "")), str(meta.get("question_id", ""))
        self._bind_tenant(await self._workspace_org(str(meta.get("team_id") or self.team_id or "")))
        team_id = str(meta.get("team_id") or "")
        if not (
            answer
            and session_id
            and await self._may_answer(question_id, session_id, clicker, team_id)
        ):
            return
        channel, message_ts = str(meta.get("channel_id", "")), str(meta.get("message_ts", ""))
        thread_ts = str(meta.get("thread_ts") or message_ts)
        try:
            if not await self._answer_question(
                session_id,
                question_id,
                [],
                answer,
                {"team": {"id": team_id}, "user": {"id": clicker}},
            ) and not await self._continue_after_restart(
                session_id,
                question_id,
                [],
                answer,
                channel_id=channel,
                thread_ts=thread_ts,
                user_id=clicker,
                team_id=team_id,
                say=self._thread_say(channel),
            ):
                return
        except AnswerNotTakenError as err:
            await self._thread_say(channel)(text=str(err), thread_ts=thread_ts)
            return
        if channel and message_ts:
            try:
                await self.app.client.chat_update(
                    channel=channel,
                    ts=message_ts,
                    text="Answered",
                    blocks=build_decision_blocks(f"Answered by <@{clicker}>: {answer[:500]}"),
                )
            except Exception as err:
                logger.debug("Question message %s not updated: %s", message_ts, err)

    async def _continue_after_restart(
        self,
        session_id: str,
        question_id: str,
        options: list[str],
        text: str | None,
        *,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        team_id: str,
        say: Any,
    ) -> bool:
        """Answer a question whose turn died with the server by continuing the work with it."""
        if self._answer_stored_question_fn is None:
            return False
        try:
            prompt = await self._answer_stored_question_fn(session_id, question_id, options, text)
        except AnswerNotTakenError:
            raise
        except Exception as err:
            logger.warning("Continuing from stored question %s failed: %s", question_id, err)
            return False
        if not prompt:
            return False
        # A private session is not the clicked thread's: its DM thread names it. A continued
        # direct message's is found by ``process_incoming_request``.
        private = await self._private_thread_at(channel_id, thread_ts, team_id)
        request = (
            self._ask_in_private_thread(private, prompt, team_id=team_id or None)
            if private is not None and private.session_id == session_id
            else self.process_incoming_request(
                channel_id=channel_id,
                thread_ts=thread_ts,
                raw_text=prompt,
                say_fn=say,
                user_id=user_id,
                channel_type="im" if channel_id.startswith("D") else None,
                team_id=team_id or None,
            )
        )
        task = asyncio.create_task(request)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return True

    async def _stop_agent_session(self, event: dict[str, Any], body: dict[str, Any]) -> None:
        """Slack's stop button on a working thread (``agent_session_stopped``).

        Only the person who asked stops the turn; the turn then ends saying who stopped it.
        Slack leaves the session "processing" until the app moves it, so with nothing to stop
        (or a stranger's click) the session is set back to what it really is. In a private DM
        thread the button stops the private session that thread runs.
        """
        channel, thread_ts = str(event.get("channel", "")), str(event.get("thread_ts", ""))
        clicker = str(event.get("user", ""))
        team = str(body.get("team_id") or self.team_id or "")
        private = await self._private_thread_at(channel, thread_ts, team)
        key_ts = await self._dm_session_thread(channel, thread_ts, team)
        self._bind_tenant(await self._workspace_org(team))
        running = False
        for session_id in (
            *((private.session_id,) if private is not None else ()),
            self.get_session_id(channel, key_ts, private_for=clicker),
            self.get_session_id(channel, key_ts),
        ):
            waited_on = session_id in self._active_turns
            if await self._stop_theirs(session_id, clicker):
                if not waited_on:
                    await self._set_session_status(channel, thread_ts, "active")
                    if await self._left_running_note(session_id):
                        note = await self._stopped_for_good(session_id)
                        await self._tell_in_thread(channel, clicker, thread_ts, note)
                return
            running = running or await self._is_working(session_id)
        await self._set_session_status(channel, thread_ts, "processing" if running else "active")

    async def _stop_from_message(self, event: dict[str, Any], *, addressed: bool) -> bool:
        """A message that only says stop (``stop``, ``arrête``...): whether it was taken as one.

        It stops its sender's turn in the thread, as Slack's stop button does, and never becomes
        a request, which would be queued behind the very turn it means to stop. Unaddressed (no
        mention, outside a DM) it counts only when its sender has a turn to stop: otherwise the
        word is for the people of the thread.
        """
        user = str(event.get("user") or "")
        channel = str(event.get("channel", ""))
        thread_ts = str(event.get("thread_ts") or event.get("ts") or "")
        if not (user and channel and thread_ts and is_stop_request(str(event.get("text", "")))):
            return False
        org_id = await self._workspace_org(str(event.get("team") or self.team_id or ""))
        self._bind_tenant(org_id)
        for session_id in await self._stoppable_sessions(event, org_id, channel, thread_ts, user):
            waited_on = session_id in self._active_turns
            if await self._stop_theirs(session_id, user):
                if not waited_on:
                    note = await self._stopped_for_good(session_id)
                    await self._tell_in_thread(channel, user, thread_ts, note)
                return True
        if addressed:
            await self._tell_in_thread(
                channel, user, thread_ts, "Nothing of yours is running here."
            )
        return addressed

    async def _is_working(self, session_id: str) -> bool:
        """Whether a turn runs on the session: one a request here waits on, or one the record
        says runs (started before a restart, by the platform, or on another replica)."""
        if session_id in self._active_turns:
            return True
        record = await self._session_record(session_id)
        return record is not None and record.is_processing

    async def _stop_theirs(self, session_id: str, user: str) -> bool:
        """Stop what ``user`` may stop on the session: the turn, however it was started, and
        what would resume it. Whether there was anything."""
        if session_id not in self._active_turns:
            return await self._stop_waiting(session_id, user)
        if not await self._may_stop(session_id, user):
            return False
        await self._stop_session(session_id, user)
        return True

    async def _left_running_note(self, *session_ids: str) -> str:
        if self._left_running_fn is None:
            return ""
        names = [n for sid in session_ids for n in await self._left_running_fn(sid)]
        return without_broadcasts(left_running_note(names))

    async def _stopped_for_good(self, session_id: str) -> str:
        """What is said of a stop that no turn's message will report."""
        return "\n".join(
            filter(None, [STOPPED_FOR_GOOD, await self._left_running_note(session_id)])
        )

    async def _stop_waiting(self, session_id: str, user: str) -> bool:
        """Stop work no Slack request waits on, for the person who asked: a turn the platform
        started (a pull request's event), and what would resume the session (a wait for CI, a
        timer). Whether there was anything."""
        if self._stop_session_fn is None or session_id in self._active_turns:
            return False
        if not await self._is_theirs(session_id, user, to_stop=True):
            return False
        record = await self._session_record(session_id)
        try:
            # First, as the ending turn starts whatever is still queued.
            withdrawn = await self._stop_session_fn(session_id)
            if record is not None and record.is_processing:
                # Named at the turn's end where this replica shows it; left for a turn nobody
                # watches, the name would be given to the next one.
                if session_id in self._watchers:
                    self._stopped_by[session_id] = user
                await self.orchestrator.cancel_turn(session_id)
                return True
            return bool(withdrawn)
        except Exception as err:
            logger.warning("Could not cancel the waits of %s: %s", session_id, err)
            return False

    async def _stoppable_sessions(
        self, event: dict[str, Any], org_id: str, channel: str, thread_ts: str, user: str
    ) -> list[str]:
        """The sessions a stop in this thread may mean: the sender's private one, the shared
        one, and for a top-level direct message every session of that conversation (it
        continues an earlier thread)."""
        key_ts = await self._dm_session_thread(channel, thread_ts, str(event.get("team") or ""))
        found = [
            self.get_session_id(channel, key_ts, private_for=user),
            self.get_session_id(channel, key_ts),
        ]
        if event.get("channel_type") == "im" and not event.get("thread_ts"):
            found += await self._running_in(org_id, channel)
        return found

    async def _stop_session(self, session_id: str, stopped_by: str) -> None:
        """Stop the session's turn and what would start the work again: the messages queued
        behind it and its open waits. Those go first, as the ending turn starts whatever is
        still queued."""
        if self._stop_session_fn is not None:
            try:
                await self._stop_session_fn(session_id)
            except Exception as err:
                logger.warning("Could not clear what follows the turn of %s: %s", session_id, err)
        self._stopped_by[session_id] = stopped_by
        await self.orchestrator.cancel_turn(session_id)

    async def _tell_in_thread(self, channel: str, user: str, thread_ts: str, text: str) -> None:
        """A note only ``user`` sees, under the thread."""
        if not self._slack_api_ready:
            return
        try:
            await self.app.client.chat_postEphemeral(
                channel=channel, user=user, text=text, thread_ts=thread_ts
            )
        except Exception as err:
            logger.debug("Ephemeral note not sent in %s: %s", channel, err)

    async def _set_session_status(self, channel_id: str, thread_ts: str, status: str) -> None:
        """Slack's agent session state of a thread: "processing" shows its working indicator
        and stop button, "active" clears them."""
        if not (self._slack_api_ready and channel_id and thread_ts):
            return
        try:
            await self.app.client.agents_sessions_setStatus(
                channel_id=channel_id, thread_ts=thread_ts, status=status
            )
        except Exception as err:
            logger.debug("Agent session status not set (%s): %s", status, err)


async def _tell(respond: AsyncRespond, text: str) -> None:
    """A note to the clicker alone; the gate stays as it is."""
    await respond(text=text, response_type="ephemeral", replace_original=False)


async def _decided(respond: AsyncRespond, text: str) -> None:
    """The gate message becomes its decision, without buttons (no second click can land)."""
    await respond(text=text, blocks=build_decision_blocks(text), replace_original=True)


def _gate_title(body: dict[str, Any]) -> str:
    """The gate's first line ("Approval Required — git_push (high risk)"), for its decision."""
    for block in (body.get("message") or {}).get("blocks") or []:
        if block.get("type") == "section":
            text = str((block.get("text") or {}).get("text") or "")
            return text.split("\n", 1)[0].strip("⚠️ *")[:200]
    return "the requested action"


def _checked_options(body: dict[str, Any]) -> list[tuple[str, str]]:
    """The options ticked in the message's checkbox groups when **Submit** was clicked."""
    values = ((body.get("state") or {}).get("values") or {}).values()
    return [
        (str(option.get("value")), str((option.get("text") or {}).get("text") or ""))
        for block in values
        for action_id, element in sorted((block or {}).items())
        if action_id.startswith(QUESTION_CHECKBOXES_ACTION_ID)
        for option in element.get("selected_options") or []
    ]


def team_of(body: dict[str, Any]) -> str:
    return str(
        (body.get("team") or {}).get("id")
        or (body.get("user") or {}).get("team_id")
        or body.get("team_id")
        or ""
    )
