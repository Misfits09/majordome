"""Linking a member to the person they are on Microsoft Teams, Mattermost or Discord.

The member, signed in to the cockpit, gets a one-time code and sends it to the bot in a direct
message. The code proves who they are here, the platform proves who sent it, so both halves are
known without an OAuth application per platform. The code travels that way round on purpose: a
link the *bot* gave out could be passed on to someone signed in, whose account would then act for
a stranger. A code is kept hashed, lives ten minutes, works once, and one posted in a channel is
spent without linking anyone.

Nothing the person started as a guest moves to the member: a code proves who sent it, not that
they meant to hand their earlier conversations to whoever made it.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from api.auth.roles import can_write
from api.db.models import ChatConversationModel, ChatLinkCodeModel, ChatLinkModel
from api.services.audit import AuditService
from api.services.memberships import role_in

CODE_TTL_SECONDS = 600
# No letter or digit that reads like another: people copy these by hand.
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_CHARS = 10
# A direct chat without threads continues its session for this long after its last message.
DIRECT_SESSION_SECONDS = 60 * 60


class ChatLinkError(ValueError):
    """The account could not be linked; the message says why, to the person."""


@dataclass(frozen=True)
class ChatLink:
    platform: str
    chat_user_id: str
    chat_user_name: str
    member_id: str
    linked_at: int
    # ``False``: the member's role only reads, so the platform does not publish for them.
    may_publish: bool = True


@dataclass
class _Memory:
    """Without a database (development and tests)."""

    links: dict[tuple[str, str, str], ChatLink]
    codes: dict[tuple[str, str], tuple[str, int]]
    conversations: dict[tuple[str, str, str], tuple[str, int]]


_memory = _Memory({}, {}, {})


def reset_memory() -> None:
    _memory.links.clear()
    _memory.codes.clear()
    _memory.conversations.clear()


def _has_database(db_mgr: Any) -> bool:
    return db_mgr is not None and getattr(db_mgr, "session_factory", None) is not None


def _hash(code: str) -> str:
    kept = "".join(ch for ch in code.upper() if ch.isalnum())
    return hashlib.sha256(kept.encode()).hexdigest()


async def issue_code(db_mgr: Any, org_id: str, member_id: str) -> tuple[str, int]:
    """A new code for the member and when it expires; it replaces one they had."""
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_CHARS))
    expires_at = int(time.time()) + CODE_TTL_SECONDS
    if not _has_database(db_mgr):
        for key in [
            k for k, (who, _) in _memory.codes.items() if (k[0], who) == (org_id, member_id)
        ]:
            del _memory.codes[key]
        _memory.codes[(org_id, _hash(raw))] = (member_id, expires_at)
    else:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(
                delete(ChatLinkCodeModel).where(
                    (ChatLinkCodeModel.member_id == member_id)
                    | (ChatLinkCodeModel.expires_at < int(time.time()))
                )
            )
            session.add(
                ChatLinkCodeModel(
                    org_id=org_id, code_hash=_hash(raw), member_id=member_id, expires_at=expires_at
                )
            )
    return f"{raw[:5]}-{raw[5:]}", expires_at


async def spend_code(db_mgr: Any, org_id: str, code: str) -> str | None:
    """The member ``code`` was made for, taking it: a second caller gets nothing."""
    if not _has_database(db_mgr):
        found = _memory.codes.pop((org_id, _hash(code)), None)
    else:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            # One statement, so two messages with the same code cannot both take it.
            row = (
                await session.execute(
                    delete(ChatLinkCodeModel)
                    .where(
                        ChatLinkCodeModel.org_id == org_id,
                        ChatLinkCodeModel.code_hash == _hash(code),
                    )
                    .returning(ChatLinkCodeModel.member_id, ChatLinkCodeModel.expires_at)
                )
            ).first()
            found = (str(row[0]), int(row[1])) if row is not None else None
    if found is None or found[1] < time.time():
        return None
    return found[0]


async def link_with_code(
    db_mgr: Any, org_id: str, platform: str, chat_user_id: str, chat_user_name: str, code: str
) -> ChatLink:
    """Link the sender of ``code`` to the member it was made for."""
    member_id = await spend_code(db_mgr, org_id, code)
    if member_id is None:
        raise ChatLinkError("That code is not valid any more. Make a new one in Settings > Chat.")
    current = await link_of(db_mgr, org_id, platform, chat_user_id)
    if current is not None and current.member_id != member_id:
        raise ChatLinkError(
            "This chat account is linked to another member. Send `disconnect` first."
        )
    link = ChatLink(platform, chat_user_id, chat_user_name[:255], member_id, int(time.time()))
    await _save(db_mgr, org_id, link)
    await _audit(db_mgr, org_id, member_id, platform, "linked", chat_user_id)
    return link


async def _save(db_mgr: Any, org_id: str, link: ChatLink) -> None:
    """Keep the link, in place of the member's earlier one on that platform."""
    if not _has_database(db_mgr):
        for key, kept in list(_memory.links.items()):
            if key[:2] == (org_id, link.platform) and kept.member_id == link.member_id:
                del _memory.links[key]
        _memory.links[(org_id, link.platform, link.chat_user_id)] = link
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await session.execute(
            delete(ChatLinkModel).where(
                ChatLinkModel.org_id == org_id,
                ChatLinkModel.platform == link.platform,
                ChatLinkModel.member_id == link.member_id,
            )
        )
        session.add(
            ChatLinkModel(
                org_id=org_id,
                platform=link.platform,
                chat_user_id=link.chat_user_id,
                member_id=link.member_id,
                chat_user_name=link.chat_user_name,
                linked_at=link.linked_at,
            )
        )


async def link_of(db_mgr: Any, org_id: str, platform: str, chat_user_id: str) -> ChatLink | None:
    """The member this person is, while they still belong to the organization."""
    if not _has_database(db_mgr):
        return _memory.links.get((org_id, platform, chat_user_id))
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await session.get(ChatLinkModel, (org_id, platform, chat_user_id))
        role = await role_in(session, row.member_id, org_id) if row is not None else None
        if row is None or role is None:
            return None
        return _link(row, can_write([role]))


def _link(row: ChatLinkModel, may_publish: bool = True) -> ChatLink:
    return ChatLink(
        row.platform,
        row.chat_user_id,
        row.chat_user_name,
        row.member_id,
        row.linked_at,
        may_publish,
    )


async def links_of_member(db_mgr: Any, org_id: str, member_id: str) -> list[ChatLink]:
    if not _has_database(db_mgr):
        return [
            link
            for key, link in _memory.links.items()
            if key[0] == org_id and link.member_id == member_id
        ]
    async with db_mgr.session(tenant_org_id=org_id) as session:
        query = select(ChatLinkModel).where(
            ChatLinkModel.org_id == org_id, ChatLinkModel.member_id == member_id
        )
        rows = (await session.execute(query)).scalars().all()
        role = await role_in(session, member_id, org_id) if rows else None
        return [_link(row, can_write([role] if role else [])) for row in rows]


async def unlink(db_mgr: Any, org_id: str, member_id: str, platform: str) -> bool:
    """Forget who the member is on ``platform``; their messages there run as a guest again."""
    links = [k for k in await links_of_member(db_mgr, org_id, member_id) if k.platform == platform]
    if not links:
        return False
    if not _has_database(db_mgr):
        for link in links:
            _memory.links.pop((org_id, platform, link.chat_user_id), None)
    else:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(
                delete(ChatLinkModel).where(
                    ChatLinkModel.org_id == org_id,
                    ChatLinkModel.platform == platform,
                    ChatLinkModel.member_id == member_id,
                )
            )
    await _audit(db_mgr, org_id, member_id, platform, "unlinked", links[0].chat_user_id)
    return True


async def _audit(
    db_mgr: Any, org_id: str, member_id: str, platform: str, what: str, chat_user_id: str
) -> None:
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=member_id,
        result_summary=f"{what} {platform} account",
        metadata={"provider": platform, "chat_user_id": chat_user_id},
    )


async def continuing_session(
    db_mgr: Any,
    org_id: str,
    platform: str,
    conversation_id: str,
    fresh: str,
    *,
    restart: bool,
    busy: Callable[[str], Awaitable[bool]],
    shared: bool,
) -> str:
    """The session a chat without threads continues, else ``fresh``, which it continues from now
    on.

    An answer to a question arrives there as just another message, so it has to find the session
    that asked: one that still runs or waits (``busy``) stays however long the chat was quiet,
    and in a chat others share, nobody starts over beside it.
    """
    now = int(time.time())
    key = (org_id, platform, conversation_id[:255])
    if not _has_database(db_mgr):
        kept = _memory.conversations.get(key)
    else:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            row = await session.get(ChatConversationModel, key)
            kept = (row.session_id, row.last_at) if row is not None else None
    quiet = kept is not None and now - kept[1] > DIRECT_SESSION_SECONDS
    current = kept is not None and not restart and not quiet
    if kept is not None and not current and (shared or not restart) and await busy(kept[0]):
        current = True
    session_id = kept[0] if kept is not None and current else fresh
    if not _has_database(db_mgr):
        _memory.conversations[key] = (session_id, now)
        return session_id
    async with db_mgr.session(tenant_org_id=org_id) as session:
        values = {"session_id": session_id, "last_at": now}
        await session.execute(
            insert(ChatConversationModel)
            .values(org_id=org_id, platform=platform, conversation_id=key[2], **values)
            .on_conflict_do_update(
                index_elements=["org_id", "platform", "conversation_id"], set_=values
            )
        )
    return session_id
