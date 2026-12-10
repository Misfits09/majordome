"""Ways into the assistant beyond mentions: its slash command, a message shortcut, the App Home."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from slack_bolt.context.ack.async_ack import AsyncAck
from slack_bolt.context.respond.async_respond import AsyncRespond
from slack_bolt.context.set_status.async_set_status import AsyncSetStatus

from slack_assistant.artifacts import head_of, upload_file
from slack_assistant.block_kit import (
    build_home_view,
    markdown_to_slack_mrkdwn,
    open_in_majordome_context,
    pull_request_links,
)
from slack_assistant.bot import DEFAULT_COMMAND
from slack_assistant.gates import SlackGatesMixin
from slack_assistant.policy import INVITED_CHANNELS
from specifications.interfaces.automation import MAX_CHAT_CHARS
from specifications.interfaces.session import SessionRecord, SessionSource

logger = logging.getLogger(__name__)


def help_text(command: str) -> str:
    return (
        "*Majordome in Slack*\n"
        f"• `{command} new <task>`: start a new thread working on a task\n"
        f"• `{command} status`: your recent and running threads\n"
        f"• `{command} stop`: stop what you have running in this channel\n"
        f"• `{command} grant <agent id>`: let that agent read this channel (read-only)\n"
        f"• `{command} pair`: link your Slack account to Majordome\n"
        "• Mention me, or message me directly, to talk in a thread. *Ask Majordome* in a message's "
        "⋮ menu works on that message."
    )


SHORTCUT_CALLBACK_ID = "ask_majordome"
MAX_STATUS_ROWS = 8


def channel_type_of(channel_id: str) -> str:
    """Slack's channel kind from its id prefix (a slash command does not say)."""
    if channel_id.startswith("D"):
        return "im"
    if channel_id.startswith("G"):
        return "group"
    return "channel"


class SlackEntrypointsMixin(SlackGatesMixin):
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
        async def handle_ask_majordome(ack: AsyncAck, shortcut: dict[str, Any]) -> None:
            await ack()
            await self._ask_about_message(shortcut)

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
        elif verb == "pair":
            await respond(text=await self._pair_text(body), response_type="ephemeral")
        elif verb == "grant":
            await respond(
                text=await self._grant_text(body, rest.strip()), response_type="ephemeral"
            )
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
        posted = await self.app.client.chat_postMessage(
            channel=channel_id, text=f"<@{user_id}> asked {self.bot_name}: {task}"
        )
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
        )

    async def _my_sessions(self, body: dict[str, Any]) -> list[SessionRecord]:
        if self.session_store is None:
            return []
        user_id = str(body.get("user_id", ""))
        org = await self._workspace_org(str(body.get("team_id", "")) or self.team_id or "")
        self._bind_tenant(org)
        records = await self.session_store.list_sessions(org, None, limit=200)
        mine = [
            r
            for r in records
            if r.source == SessionSource.SLACK
            and isinstance(r.metadata, dict)
            and r.metadata.get("slack_user_id") == user_id
        ]
        return mine[:MAX_STATUS_ROWS]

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
            state = "running" if record.session_id in self._active_turns else "idle"
            title = f"<{base}/chat/{record.session_id}|{record.title}>" if base else record.title
            lines.append(f"• {title} — _{state}_")
        return "*Your recent threads*\n" + "\n".join(lines)

    async def _stop_text(self, body: dict[str, Any]) -> str:
        channel_id = str(body.get("channel_id", ""))
        user_id = str(body.get("user_id", ""))
        self._bind_tenant(
            await self._workspace_org(str(body.get("team_id", "")) or self.team_id or "")
        )
        stopped = 0
        for session_id in list(self._active_turns):
            if self._session_meta.get(session_id, ("", ""))[0] != channel_id:
                continue
            if await self._durable_requester(session_id) != user_id:
                continue
            await self._stop_session(session_id, user_id)
            stopped += 1
        if not stopped:
            return "You have nothing running in this channel."
        return f":stop_button: Stopped {stopped} running thread{'s' if stopped != 1 else ''}."

    async def _pair_text(self, body: dict[str, Any]) -> str:
        """Start linking the caller to a Majordome account. The link is confirmed with this
        one-time code from the member's signed-in session, so typing someone's e-mail address
        claims nothing; the reply is ephemeral, as the code is a secret."""
        if self._begin_pairing_fn is None:
            return "Account linking is not enabled for this workspace."
        team_id = str(body.get("team_id", "")) or self.team_id or ""
        code = await self._begin_pairing_fn(str(body.get("user_id", "")), team_id)
        if code is None:
            return "Account linking is not enabled for this workspace."
        base = await self._web_base_of(team_id)
        if base:
            return (
                "🔗 *Link your Majordome account*\n"
                f"<{base}/link-slack?code={code}|Open this link> while signed in to Majordome "
                f"and confirm (valid 10 minutes, single use). Or enter the code `{code}` in "
                "*Settings → Slack & Chat Ops*."
            )
        return (
            "🔗 *Link your Majordome account*\n"
            "Open *Settings → Slack & Chat Ops* in Majordome while signed in and enter the "
            f"code `{code}` (valid for 10 minutes, single use)."
        )

    async def _grant_text(self, body: dict[str, Any], agent_id: str) -> str:
        """Grant the channel the command runs in to an agent: what the agent may read outside a
        Slack thread, and that it may read only. The API layer holds the authority rules."""
        channel_id = str(body.get("channel_id", ""))
        if channel_type_of(channel_id) != "channel":
            return (
                "A grant is made in a channel: run this command in the channel the agent should "
                "read, not in a direct message."
            )
        if not agent_id:
            return (
                f"Tell me which agent: `{self.command} grant <agent id>`.\n"
                "The id is on the agent's page in Settings > Agents (it looks like "
                "`agent-abc123`)."
            )
        if not await self._bot_is_member(channel_id):
            return (
                f"I am not in <#{channel_id}>: invite me first (`/invite @{self.bot_name}`), "
                "then run this command again."
            )
        if self.resolve_user_fn is None or self._grant_slack_channel_fn is None:
            return "Grants are not enabled for this workspace."
        team_id = str(body.get("team_id", "")) or self.team_id or ""
        org_id = await self._workspace_org(team_id)
        self._bind_tenant(org_id)
        resolved = await self.resolve_user_fn(str(body.get("user_id", "")), None, org_id)
        if not resolved:
            return (
                "Link your Majordome account first: "
                f"`{self.command} pair`, then run this command again."
            )
        member_id, member_org = str(resolved[0]), str(resolved[1])
        return await self._grant_slack_channel_fn(member_org, member_id, channel_id, agent_id)

    # -- message shortcut --------------------------------------------------------------------

    async def _ask_about_message(self, shortcut: dict[str, Any]) -> None:
        message = shortcut.get("message") or {}
        channel_id = str((shortcut.get("channel") or {}).get("id", ""))
        thread_ts = str(message.get("thread_ts") or message.get("ts") or "")
        if not (channel_id and thread_ts):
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
    ) -> bool:
        """Post a finished mission run to the channel its owner chose; False if it could not.

        ``pull_requests`` are the ones the run opened: those the message does not link already
        are linked under it, so the reader always reaches them."""
        if not self._slack_api_ready:
            return False
        policy = await self._load_org_policy(org_id)
        if not await self._mission_channel_allowed(policy.outbound_channels, channel_id):
            logger.warning("Mission report to %s refused by the outbound allowlist", channel_id)
            return False
        verdict = ":white_check_mark: finished" if succeeded else ":warning: failed"
        body = markdown_to_slack_mrkdwn(head_of(answer.strip() or "(no output)", MAX_CHAT_CHARS))
        blocks: list[dict[str, Any]] = [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*{mission_name}* {verdict}\n{body}"[:2900]},
            }
        ]
        unlinked = [url for url in pull_requests if url not in answer]
        if context := open_in_majordome_context(
            self._session_link(policy, session_id), pull_request_links(unlinked)
        ):
            blocks.append(context)
        try:
            posted = await self.app.client.chat_postMessage(
                channel=channel_id, text=f"{mission_name} {verdict}", blocks=blocks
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
        except Exception as err:
            logger.warning("Mission report to %s failed: %s", channel_id, err)
            return False
        return True

    async def post_member_alert(self, *, slack_user_id: str, text: str, session_id: str) -> bool:
        """Tell one linked member, in a direct message, about something that needs them (a
        mission that fails); False if it could not be posted. A member's own direct message
        is not an outbound channel the organization's allowlist governs."""
        if not self._slack_api_ready or not slack_user_id:
            return False
        policy = await self._load_org_policy(self.bot.org_id if self.bot is not None else "")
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
