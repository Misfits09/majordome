"""A chat account is linked by a code that works once, for ten minutes, for one person."""

from __future__ import annotations

import pytest
from api.services import chat_links
from api.services.chat_links import ChatLinkError

ORG = "org-links"


async def _link(user: str, code: str, org: str = ORG) -> chat_links.ChatLink:
    return await chat_links.link_with_code(None, org, "discord", user, user.title(), code)


async def test_a_code_links_its_first_sender_and_nobody_after() -> None:
    code, _ = await chat_links.issue_code(None, ORG, "ada")
    # Typed by hand: case and the dash do not matter.
    link = await _link("u1", code.lower().replace("-", ""))
    assert link.member_id == "ada"
    with pytest.raises(ChatLinkError, match="not valid"):
        await _link("mallory", code)
    assert await chat_links.link_of(None, ORG, "discord", "mallory") is None


async def test_an_old_a_replaced_or_another_organizations_code_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replaced, _ = await chat_links.issue_code(None, ORG, "ada")
    code, expires_at = await chat_links.issue_code(None, ORG, "ada")
    for refused, org in ((replaced, ORG), (code, "org-other")):
        with pytest.raises(ChatLinkError):
            await _link("u1", refused, org)
    monkeypatch.setattr(chat_links.time, "time", lambda: expires_at + 1)
    with pytest.raises(ChatLinkError):
        await _link("u1", code)


async def test_an_account_is_one_member_and_a_member_one_account() -> None:
    first, _ = await chat_links.issue_code(None, ORG, "ada")
    await _link("u1", first)
    theirs, _ = await chat_links.issue_code(None, ORG, "bob")
    with pytest.raises(ChatLinkError, match="another member"):
        await _link("u1", theirs)
    again, _ = await chat_links.issue_code(None, ORG, "ada")
    await _link("u2", again)
    assert [link.chat_user_id for link in await chat_links.links_of_member(None, ORG, "ada")] == [
        "u2"
    ]


async def _idle(session_id: str) -> bool:
    return False


async def test_a_direct_chat_continues_until_it_goes_quiet_or_starts_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(chat_links.time, "time", lambda: now[0])

    async def session(fresh: str, restart: bool = False) -> str:
        return await chat_links.continuing_session(
            None, ORG, "teams", "dm", fresh, restart=restart, busy=_idle, shared=False
        )

    assert await session("a") == "a"
    now[0] += chat_links.DIRECT_SESSION_SECONDS - 1
    assert await session("b") == "a"
    assert await session("c", restart=True) == "c"
    now[0] += chat_links.DIRECT_SESSION_SECONDS + 1
    assert await session("d") == "d"
