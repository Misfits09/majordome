"""Chat platforms besides Slack (Microsoft Teams, Mattermost, Discord) behind one contract.

A platform adapter turns its events into ``IncomingChatMessage`` values and posts text into a
thread (``ChatPlatformProtocol``); ``chat_bridges.ChatBridge`` does the rest the same way for every
platform: admission, linked accounts, the session of the thread, the shared turn pipeline, and the
turn's progress, questions, approvals and answer rendered as messages. Slack keeps its own richer
integration (``slack_assistant``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

CHAT_PLATFORMS: tuple[str, ...] = ("teams", "mattermost", "discord")
CHAT_LABELS: dict[str, str] = {
    "teams": "Microsoft Teams",
    "mattermost": "Mattermost",
    "discord": "Discord",
}


@dataclass(frozen=True)
class IncomingChatMessage:
    """A message addressed to the bot on a chat platform."""

    platform: str
    # The conversation (channel, chat) and the thread in it the bot replies in.
    conversation_id: str
    thread_id: str
    message_id: str
    user_id: str
    user_name: str
    text: str
    # The platform's tenant (a Teams tenant, a Mattermost team, a Discord server); "" without one.
    tenant_id: str = ""
    # A one-to-one conversation with the bot.
    direct: bool = False


@dataclass(frozen=True)
class ChatMember:
    """The member a person on a chat platform is linked to."""

    member_id: str
    # ``False``: their role only reads, so nothing is published for them.
    may_publish: bool = True


class ChatPlatformProtocol(Protocol):
    name: str
    # The longest message the platform accepts; longer text is split.
    max_message_chars: int
    # Direct chats have threads of their own. Without them a direct chat is one continuing
    # session, or an answer to a question would open a new one.
    threads_in_direct: bool
    # How to answer a question in a shared thread, when typing there is not enough.
    thread_note: str

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        """Whether a person who is not linked may start work from where they wrote (a workspace
        of the organization's own; not a public server anyone can join)."""
        ...

    async def is_public(self, conversation_id: str) -> bool:
        """Whether anyone of the organization can read the conversation in the platform.
        ``False`` whenever that cannot be confirmed."""
        ...

    async def reply(self, conversation_id: str, thread_id: str, text: str) -> str:
        """Post markdown ``text`` in the thread; the new message's id."""
        ...

    async def edit(self, conversation_id: str, message_id: str, text: str) -> None:
        """Replace the text of a message the bot posted."""
        ...

    def address_of(self, conversation_id: str) -> str:
        """What a later process needs, besides the ids, to write in the conversation ("" when
        the ids are enough)."""
        ...

    def restore_address(self, conversation_id: str, address: str) -> None:
        """Take back what ``address_of`` gave, kept with the session meanwhile."""
        ...

    def permalink(self, message: IncomingChatMessage) -> str | None:
        """A link that opens the message's thread in the platform, when it has one."""
        ...
