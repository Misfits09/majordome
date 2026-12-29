"""Ways into the assistant beyond mentions: its slash command, a message shortcut, the App Home."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from slack_bolt.context.ack.async_ack import AsyncAck
from slack_bolt.context.respond.async_respond import AsyncRespond
from slack_bolt.context.set_status.async_set_status import AsyncSetStatus
from slack_sdk.errors import SlackApiError

from slack_assistant.artifacts import head_of, upload_file
from slack_assistant.block_kit import (
    blocks_refusal,
    build_home_view,
    inert_blocks,
    markdown_to_slack_mrkdwn,
    open_in_majordome_context,
    pull_request_links,
)
from slack_assistant.bot import DEFAULT_COMMAND
from slack_assistant.failures import ABSENT, SlackFailuresMixin, slack_error_code
from slack_assistant.gates import SlackGatesMixin
from slack_assistant.policy import INVITED_CHANNELS
from slack_assistant.text_limits import without_broadcasts
from specifications.interfaces.automation import MAX_CHAT_CHARS, SlackBinding
from specifications.interfaces.session import SessionRecord, SessionSource

logger = logging.getLogger(__name__)


def help_text(command: str) -> str:
    return (
        "*Majordome in Slack*\n"
        f"• `{command} new <task>`: start a new thread working on a task\n"
        f"• `{command} status`: your recent and running threads\n"
        f"• `{command} stop`: stop what you have running in this channel\n"
        f"• `{command} bind <mission id>`: let that mission read this channel and report here\n"
        f"• `{command} unbind <mission id>`: undo it\n"
        f"• `{command} connect`: connect your Slack account to Majordome\n"
        "• Mention me, or message me directly, to talk in a thread. *Ask Majordome* in a message's "
        "⋮ menu works on that message."
    )


SHORTCUT_CALLBACK_ID = "ask_majordome"
MAX_STATUS_ROWS = 8
THREAD_NOT_OPENED = "⚠️ Slack did not let me post here, so I did not start. Please try again."


def channel_type_of(channel_id: str) -> str | None:
    """Slack's channel kind where the id says it (a slash command does not). A private channel
    or a group DM has the same prefixes as others: Slack is asked."""
    return "im" if channel_id.startswith("D") else None


class SlackEntrypointsMixin(SlackFailuresMixin, SlackGatesMixin):
    @property
    def command(self) -> str:
        """This bot's slash command (``/majordome`` for apps set up before bots had their own)."""
        return self.bot.command if self.bot is not None else DEFAULT_COMMAND

    @property
    def bot_name(self) -> str:
        """The name people know this bot by."""
        return self.bot.name if self.bot is not None and self.bot.name else "Majordome"

    async def _web_base_of(self, team_id: str) -> str:
        """The organization's web address (``slack.web_base_url``), the one every thread's
        link uses."""
        policy = await self._load_org_policy(
            await self._workspace_org(team_id or self.team_id or "")
        )
        return self._web_base(policy)

    def _register_entrypoints(self) -> None:
        async def handle_majordome(
            ack: AsyncAck, body: dict[str, Any], respond: AsyncRespond
        ) -> None:
            await ack()
            await self._majordome_command(body, respond)

        # Slack only delivers the commands this app declares, so answering the legacy
        # ``/majordome`` too keeps apps installed from an older manifest working.
        for command in dict.fromkeys((self.command, DEFAULT_COMMAND)):
            self.app.command(command)(handle_majordome)

        @self.app.shortcut(SHORTCUT_CALLBACK_ID)
        async def handle_ask_majordome(
            ack: AsyncAck, shortcut: dict[str, Any], respond: AsyncRespond
        ) -> None:
            await ack()
            await self._ask_about_message(shortcut, respond)

        @self.app.event("app_home_opened")
        async def handle_home(event: dict[str, Any], context: dict[str, Any]) -> None:
            if event.get("tab", "home") == "home":
                await self.publish_home(str(event.get("user", "")), event.get("team"))

    # -- slash command -----------------------------------------------------------------------

    async def _majordome_command(self, body: dict[str, Any], respond: AsyncRespond) -> None:
        verb, _, rest = str(body.get("text", "")).strip().partition(" ")
        verb = verb.lower()
        if verb == "new":
            await self._command_new(body, rest.strip(), respond)
        elif verb == "status":
            await respond(text=await self._status_text(body), response_type="ephemeral")
        elif verb == "stop":
            await respond(text=await self._stop_text(body), response_type="ephemeral")
        elif verb in ("connect", "pair"):
            await respond(text=await self._connect_text(body), response_type="ephemeral")
        elif verb in ("bind", "unbind"):
            text = await self._bind_text(body, rest.strip(), bind=verb == "bind")
            await respond(text=text, response_type="ephemeral")
        else:
            await respond(text=help_text(self.command), response_type="ephemeral")

    async def _command_new(self, body: dict[str, Any], task: str, respond: AsyncRespond) -> None:
        if not task:
            await respond(
                text=f"Tell me what to work on: `{self.command} new <task>`.",
                response_type="ephemeral",
            )
            return
        channel_id = str(body.get("channel_id", ""))
        user_id = str(body.get("user_id", ""))
        # Before the request is shown to the channel.
        if refusal := await self._request_refusal(user_id, str(body.get("team_id", ""))):
            await respond(text=refusal, response_type="ephemeral")
            return
        try:
            posted = await self.app.client.chat_postMessage(
                channel=channel_id,
                text=f"<@{user_id}> asked {self.bot_name}: {without_broadcasts(task)}",
            )
        except Exception as err:
            code = slack_error_code(err)
            logger.warning("Could not open a thread in %s: %s", channel_id, code or err)
            text = self._invite_first() if code in ABSENT else THREAD_NOT_OPENED
            await respond(text=text, response_type="ephemeral")
            return
        thread_ts = str(posted.get("ts", ""))
        await self._run_in_thread(
            channel_id=channel_id,
            thread_ts=thread_ts,
            prompt=task,
            user_id=user_id,
            team_id=str(body.get("team_id", "")) or None,
        )

    async def _run_in_thread(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        prompt: str,
        user_id: str,
        team_id: str | None,
        message_ts: str | None = None,
        files: list[dict[str, Any]] | None = None,
        delivery: str = "",
    ) -> None:
        """Run a request that did not arrive as a thread message, replying in ``thread_ts``."""
        client = self.app.client

        async def say(**kwargs: Any) -> Any:
            return await client.chat_postMessage(channel=channel_id, **kwargs)

        await self.process_incoming_request(
            channel_id=channel_id,
            thread_ts=thread_ts,
            raw_text=prompt,
            say_fn=say,
            status_fn=AsyncSetStatus(client=client, channel_id=channel_id, thread_ts=thread_ts),
            user_id=user_id,
            channel_type=channel_type_of(channel_id),
            team_id=team_id,
            message_ts=message_ts or thread_ts,
            files=files,
            delivery=delivery,
        )

    async def _my_sessions(self, body: dict[str, Any]) -> list[SessionRecord]:
        if self.session_store is None:
            return []
        user_id = str(body.get("user_id", ""))
        org = await self._workspace_org(str(body.get("team_id", "")) or self.team_id or "")
        self._bind_tenant(org)
        return await self.session_store.find_sessions(
            org, SessionSource.SLACK, {"slack_user_id": user_id}, limit=MAX_STATUS_ROWS
        )

    async def _status_text(self, body: dict[str, Any]) -> str:
        sessions = await self._my_sessions(body)
        if not sessions:
            return (
                f"You have no Slack threads with {self.bot_name} yet. "
                f"Try `{self.command} new <task>`."
            )
        base = await self._web_base_of(str(body.get("team_id", "")))
        lines = []
        for record in sessions:
            state = "running" if self._is_running(record) else "idle"
            title = f"<{base}/chat/{record.session_id}|{record.title}>" if base else record.title
            lines.append(f"• {title} — _{state}_")
        return "*Your recent threads*\n" + "\n".join(lines)

    def _is_running(self, record: SessionRecord) -> bool:
        return record.is_processing or record.session_id in self._active_turns

    async def _running_in(self, org_id: str, channel_id: str) -> list[str]:
        """The sessions at work in a channel: those this server started, and those the stored
        sessions name (a turn begun before the bot moved to this server)."""
        known = [
            session_id
            for session_id in self._active_turns
            if self._session_meta.get(session_id, ("", ""))[0] == channel_id
        ]
        if self.session_store is None:
            return known
        records = await self.session_store.find_sessions(
            org_id, SessionSource.SLACK, {"slack_channel_id": channel_id}, is_processing=True
        )
        return list(dict.fromkeys([*known, *(record.session_id for record in records)]))

    async def _stop_text(self, body: dict[str, Any]) -> str:
        channel_id = str(body.get("channel_id", ""))
        user_id = str(body.get("user_id", ""))
        org_id = await self._workspace_org(str(body.get("team_id", "")) or self.team_id or "")
        self._bind_tenant(org_id)
        stopped: list[str] = []
        for session_id in await self._running_in(org_id, channel_id):
            if not await self._may_stop(session_id, user_id):
                continue
            await self._stop_session(session_id, user_id)
            stopped.append(session_id)
        if not stopped:
            return "You have nothing running in this channel."
        count = f"{len(stopped)} running thread{'s' if len(stopped) != 1 else ''}"
        note = await self._left_running_note(*stopped)
        return "\n".join(filter(None, [f":stop_button: Stopped {count}.", note]))

    async def _connect_text(self, body: dict[str, Any]) -> str:
        """Where to connect the caller's Slack account: Majordome, signed in, through Slack's own
        approval, so Slack vouches for who they are."""
        team_id = str(body.get("team_id", "")) or self.team_id or ""
        base = await self._web_base_of(team_id)
        where = f"<{base}/settings/slack|Settings → Slack>" if base else "*Settings → Slack*"
        return (
            "🔗 *Connect your Slack account*\n"
            f"Open {where} in Majordome while signed in and choose *Connect Slack*. Your direct "
            "messages with me then run as you, and your own sessions can read what you can read "
            "in Slack."
        )

    async def _bind_text(self, body: dict[str, Any], mission_id: str, *, bind: bool) -> str:
        """Bind the channel the command runs in to a mission, or unbind it. Running it here is
        the proof the person is in the channel; the API layer holds who may change the mission."""
        channel_id = str(body.get("channel_id", ""))
        verb = "bind" if bind else "unbind"
        if channel_type_of(channel_id) == "im":
            return "Run this in the channel the mission should read, not in a direct message."
        if not mission_id:
            return (
                f"Tell me which mission: `{self.command} {verb} <mission id>`.\n"
                "The id is on the mission's page in Majordome (it looks like `mission_ab12cd34ef`)."
            )
        if bind and not await self._bot_is_member(channel_id):
            return (
                f"I am not in <#{channel_id}>: invite me first (`/invite @{self.bot_name}`), "
                "then run this command again."
            )
        if self.resolve_user_fn is None or self._bind_mission_fn is None:
            return "Binding missions is not enabled for this workspace."
        team_id = str(body.get("team_id", "")) or self.team_id or ""
        org_id = await self._workspace_org(team_id)
        self._bind_tenant(org_id)
        resolved = await self.resolve_user_fn(str(body.get("user_id", "")), None, org_id)
        if not resolved:
            return await self._connect_text(body)
        member_id, member_org = str(resolved[0]), str(resolved[1])
        info = await self._channel_info(channel_id)
        binding = SlackBinding(
            channel=channel_id,
            bot_id=self.bot.id if self.bot is not None else "",
            team_id=team_id,
            name=str(info.get("name") or ""),
            private=bool(info.get("is_private") or info.get("is_mpim")),
        )
        return await self._bind_mission_fn(member_org, member_id, mission_id, binding, bind)

    # -- message shortcut --------------------------------------------------------------------

    async def _ask_about_message(self, shortcut: dict[str, Any], respond: AsyncRespond) -> None:
        message = shortcut.get("message") or {}
        channel_id = str((shortcut.get("channel") or {}).get("id", ""))
        thread_ts = str(message.get("thread_ts") or message.get("ts") or "")
        if not (channel_id and thread_ts):
            return
        # Before any work: its answer could not be posted.
        if not await self._may_answer_in(channel_id):
            await respond(text=self._invite_first(), response_type="ephemeral")
            return
        quoted = str(message.get("text", "")).strip().replace("\n", "\n> ")
        prompt = (
            f"Please look at this Slack message from <@{message.get('user', 'unknown')}> and "
            f"help with whatever it asks or reports:\n> {quoted}"
        )
        await self._run_in_thread(
            channel_id=channel_id,
            thread_ts=thread_ts,
            prompt=prompt,
            user_id=str((shortcut.get("user") or {}).get("id", "")),
            team_id=str((shortcut.get("team") or {}).get("id", "")) or None,
            message_ts=str(message.get("ts") or "") or None,
            files=message.get("files"),
            delivery=str(shortcut.get("trigger_id") or shortcut.get("action_ts") or ""),
        )

    # -- scheduled missions ------------------------------------------------------------------

    async def _mission_channel_allowed(self, allowed: frozenset[str], channel_id: str) -> bool:
        """A mission may report where the organization lets the assistant post: anywhere when it
        names no channel, the listed ones, or any channel the bot was invited to (``*``)."""
        if not allowed or channel_id in allowed:
            return True
        return INVITED_CHANNELS in allowed and await self._bot_is_member(channel_id)

    async def post_mission_report(
        self,
        *,
        org_id: str,
        channel_id: str,
        mission_name: str,
        session_id: str,
        answer: str,
        succeeded: bool,
        pull_requests: Sequence[str] = (),
        files: Sequence[tuple[str, bytes]] = (),
        custom_blocks: Sequence[dict[str, Any]] = (),
    ) -> bool:
        """Post a finished mission run to the channel its owner chose; False if it could not.

        ``pull_requests`` are the ones the run opened: those the message does not link already
        are linked under it, so the reader always reaches them. ``files`` (name, bytes) go in
        the message's thread. ``custom_blocks`` are Block Kit blocks shown instead of
        ``answer``, which is posted when Slack refuses them."""
        if not self._slack_api_ready:
            return False
        policy = await self._load_org_policy(org_id)
        if not policy.readable:
            logger.warning("Mission report to %s refused: no policy could be read", channel_id)
            return False
        if not await self._mission_channel_allowed(policy.outbound_channels, channel_id):
            logger.warning("Mission report to %s refused by the outbound allowlist", channel_id)
            return False
        verdict = ":white_check_mark: finished" if succeeded else ":warning: failed"
        body = markdown_to_slack_mrkdwn(
            head_of(answer.strip() or "(no output)", MAX_CHAT_CHARS),
            broadcasts=policy.broadcast_mentions,
        )
        section = {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{mission_name}* {verdict}\n{body}"[:2900]},
        }
        session_link = self._session_link(policy, session_id)

        def under(blocks: list[dict[str, Any]], shown: str) -> list[dict[str, Any]]:
            unlinked = [url for url in pull_requests if url not in shown]
            context = open_in_majordome_context(session_link, pull_request_links(unlinked))
            return [*blocks, context] if context else blocks

        try:
            posted = None
            if custom_blocks:
                safe = inert_blocks(custom_blocks, broadcasts=policy.broadcast_mentions)
                laid_out = under(safe, str(list(custom_blocks)))
                posted = await self._post_custom(channel_id, f"{mission_name}: {body}", laid_out)
            if posted is None:
                posted = await self.app.client.chat_postMessage(
                    channel=channel_id,
                    text=f"{mission_name} {verdict}",
                    blocks=under([section], answer),
                )
            if len(answer) > policy.long_output_chars and policy.long_output_to_file:
                await upload_file(
                    self.app.client,
                    channel_id=channel_id,
                    thread_ts=str(posted.get("ts", "")),
                    filename="report.md",
                    content=answer,
                    title=f"{mission_name}: full report",
                )
            if files:
                await self.app.client.files_upload_v2(
                    channel=channel_id,
                    thread_ts=str(posted.get("ts", "")),
                    file_uploads=[{"file": data, "filename": n, "title": n} for n, data in files],
                )
        except Exception as err:
            logger.warning("Mission report to %s failed: %s", channel_id, err)
            return False
        return True

    async def _post_custom(self, channel_id: str, text: str, blocks: list[dict[str, Any]]) -> Any:
        """Post blocks an agent wrote; ``None`` when Slack finds them invalid."""
        try:
            return await self.app.client.chat_postMessage(
                channel=channel_id, text=text, blocks=blocks
            )
        except SlackApiError as err:
            refusal = blocks_refusal(err)
            if refusal is None:
                raise
            logger.warning("Slack refused a mission's blocks in %s: %s", channel_id, refusal)
            return None

    async def post_member_alert(self, *, slack_user_id: str, text: str, session_id: str) -> bool:
        """Tell one linked member, in a direct message, about something that needs them (a
        mission that fails); False if it could not be posted. A member's own direct message
        is not an outbound channel the organization's allowlist governs."""
        if not self._slack_api_ready or not slack_user_id:
            return False
        policy = await self._load_org_policy(self.bot.org_id if self.bot is not None else "")
        text = without_broadcasts(text)
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}
        ]
        if context := open_in_majordome_context(self._session_link(policy, session_id)):
            blocks.append(context)
        try:
            await self.app.client.chat_postMessage(channel=slack_user_id, text=text, blocks=blocks)
        except Exception as err:
            logger.warning("Member alert to %s failed: %s", slack_user_id, err)
            return False
        return True

    # -- App Home ----------------------------------------------------------------------------

    async def publish_home(self, user_id: str, team_id: str | None) -> None:
        """Render the home tab for ``user_id``: link state, recent threads, how to start."""
        if not user_id:
            return
        body = {"user_id": user_id, "team_id": team_id or ""}
        linked_as = await self._linked_name(user_id, team_id)
        base = await self._web_base_of(team_id or "")
        rows = [
            (
                record.title,
                "running" if record.session_id in self._active_turns else "idle",
                f"{base}/chat/{record.session_id}" if base else None,
            )
            for record in await self._my_sessions(body)
        ]
        try:
            await self.app.client.views_publish(
                user_id=user_id,
                view=build_home_view(
                    linked_as=linked_as,
                    sessions=rows,
                    web_url=base or None,
                    command=self.command,
                    bot_name=self.bot_name,
                ),
            )
        except Exception as err:
            logger.warning("Could not publish the App Home for %s: %s", user_id, err)

    async def _linked_name(self, user_id: str, team_id: str | None) -> str | None:
        """Who the Slack user is in Majordome, by name (their member id when it is unknown)."""
        if self.resolve_user_fn is None:
            return None
        org = await self._workspace_org(team_id or self.team_id or "")
        resolved = await self.resolve_user_fn(user_id, None, org)
        if not resolved:
            return None
        member_id, member_org = str(resolved[0]), str(resolved[1])
        if self._member_name_fn is not None:
            try:
                name = await self._member_name_fn(member_org, member_id)
            except Exception as err:
                logger.info("No name for member %s: %s", member_id, err)
                name = ""
            if name:
                return name
        return member_id
